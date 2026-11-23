"""
Servidor HTTP local (127.0.0.1) que entrega el directo al reproductor.

    /<token>/live/<sala>/<calidad>.mp4    flujo fMP4 progresivo (init + trozos)
    /<token>/watch/<sala>/<calidad>       reproductor HTML con MSE
    /<token>/info/<sala>/<calidad>.json   códecs y estado

El flujo empieza en el inicio de segmento más reciente y sigue en directo.
Si falta un trozo cuando ya existen otros posteriores, salta al siguiente
inicio de segmento (un corte breve en lugar de congelarse). Si el lector se
queda muy atrás, salta al directo.

El token aleatorio de la ruta y la comprobación de la cabecera Host impiden
que una web cualquiera abierta en el navegador lea el flujo por localhost.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import json
import logging
import secrets
import time
import urllib.parse
from typing import Optional

from katnet.identity import parse_key
from .media.validate import MediaRejected, validate_init, validate_piece
from .stream.swarm import Cursor, Swarm

logger = logging.getLogger(__name__)

MAX_BEHIND_MS = 20_000
START_TIMEOUT = 45.0
STALL_TIMEOUT = 90.0

PLAYER_HTML = """<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><title>Katphi TV</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
html,body{margin:0;height:100%;background:#000;color:#ddd;font:14px system-ui,sans-serif}
video{width:100%;height:100%;object-fit:contain;background:#000}
#msg{position:absolute;inset:auto 0 0 0;padding:10px 14px;background:rgba(0,0,0,.6);display:none}
</style></head><body>
<video id="v" autoplay controls playsinline></video><div id="msg"></div>
<script>
const base = location.pathname.replace('/watch/', '/');
const infoUrl = base.replace(/\\/([^\\/]+)$/, '/$1.json').replace('/{tok}/', '/{tok}/info/');
const streamUrl = base.replace(/\\/([^\\/]+)$/, '/$1.mp4').replace('/{tok}/', '/{tok}/live/');
const v = document.getElementById('v'), msg = document.getElementById('msg');
function say(t){ msg.textContent = t; msg.style.display = t ? 'block' : 'none'; }
async function start(){
  say('{t_connecting}');
  let info;
  for (let i = 0; i < 60; i++) {
    try { info = await (await fetch(infoUrl)).json(); if (info.codecs) break; } catch(e) {}
    await new Promise(r => setTimeout(r, 1000));
  }
  if (!info || !info.codecs) { say('{t_offline}'); return; }
  const mime = 'video/mp4; codecs="' + info.codecs + '"';
  if (!window.MediaSource || !MediaSource.isTypeSupported(mime)) {
    say('Este motor no reproduce ' + info.codecs + '. Usa el reproductor nativo de Katphi TV.');
    return;
  }
  const ms = new MediaSource();
  v.src = URL.createObjectURL(ms);
  await new Promise(r => ms.addEventListener('sourceopen', r, {once: true}));
  const sb = ms.addSourceBuffer(mime);
  try { ms.duration = Infinity; } catch (e) {}
  const queue = [];
  const pump = () => {
    if (sb.updating || !queue.length) return;
    try { sb.appendBuffer(queue.shift()); }
    catch (e) {
      if (e.name === 'QuotaExceededError' && sb.buffered.length) {
        sb.remove(sb.buffered.start(0), Math.max(sb.buffered.start(0) + 1, v.currentTime - 10));
      }
    }
  };
  sb.addEventListener('updateend', pump);
  setInterval(() => {
    if (!sb.buffered.length || sb.updating) return;
    const end = sb.buffered.end(sb.buffered.length - 1);
    if (end - v.currentTime > 8) v.currentTime = end - 2;
    if (v.currentTime - sb.buffered.start(0) > 40) sb.remove(sb.buffered.start(0), v.currentTime - 20);
  }, 2000);
  const resp = await fetch(streamUrl);
  const reader = resp.body.getReader();
  say('');
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    queue.push(value); pump();
  }
  say('{t_reconnecting}');
  setTimeout(() => location.reload(), 1500);
}
start();
</script></body></html>"""


class HttpServer:
    def __init__(self, node, host: str = "127.0.0.1", port: int = 0):
        self.node = node
        self.host = host
        self.port = port
        self.token = secrets.token_urlsafe(16)
        self._server = None
        self.clients = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._on_client, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server:
            self._server.close()

    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/{self.token}"

    def live_url(self, room_id: str, rendition: str) -> str:
        return f"{self.base_url()}/live/{room_id}/{rendition}.mp4"

    def watch_url(self, room_id: str, rendition: str) -> str:
        return f"{self.base_url()}/watch/{room_id}/{rendition}"

    # ── HTTP mínimo ──────────────────────────────────────────────────────

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        except Exception:
            writer.close()
            return
        try:
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            host = headers.get("host", "").rsplit(":", 1)[0].strip("[]")
            if host not in ("127.0.0.1", "localhost", "::1"):
                return await self._send(writer, 403, b"forbidden")
            if method not in ("GET", "HEAD"):
                return await self._send(writer, 405, b"method not allowed")
            path = urllib.parse.urlparse(target).path
            parts = [urllib.parse.unquote(p) for p in path.split("/") if p]
            if len(parts) < 4 or not secrets.compare_digest(parts[0], self.token):
                return await self._send(writer, 404, b"not found")
            kind, room_id, last = parts[1], parts[2], parts[3]
            try:
                room = parse_key(room_id)
            except ValueError:
                return await self._send(writer, 404, b"room not found")
            if kind == "watch":
                html = self._player_html().encode("utf-8")
                return await self._send(writer, 200, html, "text/html; charset=utf-8")
            if kind == "info" and last.endswith(".json"):
                return await self._info(writer, room, last[:-5])
            if kind == "live" and last.endswith(".mp4"):
                if method == "HEAD":
                    return await self._send(writer, 200, b"", "video/mp4")
                return await self._live(writer, room, last[:-4])
            return await self._send(writer, 404, b"not found")
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:
            logger.exception(tr("Error en el servidor HTTP local"))
        finally:
            try:
                writer.close()
            except Exception:
                pass

    def _player_html(self) -> str:
        """Página del reproductor con los textos en el idioma del navegador."""
        try:
            from i18n import get_language
            lang = get_language()
        except ImportError:
            lang = "es"
        html = PLAYER_HTML.replace("{tok}", self.token).replace("{lang}", lang)
        for key, text in (("{t_connecting}", tr("Conectando con la sala…")),
                          ("{t_offline}", tr("La sala no emite ahora mismo.")),
                          ("{t_reconnecting}", tr("Reconectando…"))):
            html = html.replace(key, text.replace("\\", "").replace("'", "\\'"))
        return html

    async def _send(self, writer, status: int, body: bytes, ctype: str = "text/plain") -> None:
        reason = {200: "OK", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
                  503: "Service Unavailable", 504: "Gateway Timeout"}.get(status, "OK")
        writer.write((f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\n"
                      f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
                      f"Connection: close\r\n\r\n").encode("latin-1") + body)
        await writer.drain()

    async def _info(self, writer, room: bytes, rendition: str) -> None:
        swarm = await self.node.ensure_watching(room, rendition)
        init = await swarm.wait_init(None, 5) if swarm else None
        body = json.dumps({"codecs": init.codecs if init else "", "iv": init.iv if init else None,
                           "edge": swarm.edge if swarm else -1}).encode()
        await self._send(writer, 200, body, "application/json")

    # ── Flujo en directo ─────────────────────────────────────────────────

    async def _live(self, writer, room: bytes, rendition: str) -> None:
        swarm: Optional[Swarm] = await self.node.ensure_watching(room, rendition)
        if swarm is None:
            return await self._send(writer, 404, b"room not found")
        cursor = Cursor(swarm)
        self.clients += 1
        try:
            first = await self._find_start(swarm, cursor)
            if first is None:
                return await self._send(writer, 504, b"no stream yet")
            init = await swarm.wait_init(first.info.iv, 20)
            if init is None:
                return await self._send(writer, 504, b"no init")
            # Última barrera: al reproductor nunca llega nada que no sea el
            # MP4 que escribe Katphi, venga de donde venga
            try:
                validate_init(init.data, init.codecs)
                validate_piece(first.data)
            except MediaRejected as e:
                self.node.reject_room(room, str(e))
                return await self._send(writer, 403, b"rejected")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\n"
                         b"Cache-Control: no-store\r\nConnection: close\r\n\r\n")
            writer.write(init.data)
            await writer.drain()
            await self._pump(writer, swarm, cursor, first, init.iv)
        finally:
            self.clients -= 1
            cursor.close()
            if swarm.target_start is not None and not swarm.cursors:
                swarm.target_start = None

    async def _find_start(self, swarm: Swarm, cursor: Cursor):
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline and not swarm.closed:
            start = swarm.choose_start()
            if start is None:
                await asyncio.sleep(0.25)
                continue
            swarm.target_start = start
            cursor.pn = start
            piece = await swarm.wait_piece(start, 6)
            if piece is not None:
                return piece
        return None

    async def _pump(self, writer, swarm: Swarm, cursor: Cursor, piece, iv: int) -> None:
        pn = piece.pn
        while not swarm.closed:
            if piece.info.iv != iv:
                return          # códec/resolución nueva: el reproductor reconecta
            try:
                validate_piece(piece.data)
            except MediaRejected as e:
                self.node.reject_room(swarm.room, str(e))
                return
            writer.write(piece.data)
            await asyncio.wait_for(writer.drain(), 30)
            pn += 1
            behind_ms = (swarm.edge - pn) * swarm.avg_piece_ms
            if behind_ms > MAX_BEHIND_MS:
                start = swarm.choose_start()
                if start is not None and start > pn:
                    logger.info(tr("Reproductor retrasado %.0f s: salto al directo"), behind_ms / 1000)
                    pn = start
            cursor.pn = pn
            piece = await self._next(swarm, cursor, pn)
            if piece is None:
                return
            pn = piece.pn

    async def _next(self, swarm: Swarm, cursor: Cursor, pn: int):
        waited = 0.0
        skip_after = max(3.0, swarm.avg_piece_ms / 1000 * 4)
        while not swarm.closed:
            piece = await swarm.wait_piece(pn, 1.0)
            if piece is not None:
                return piece
            waited += 1.0
            if waited > STALL_TIMEOUT:
                return None
            if swarm.edge > pn and waited >= skip_after:
                nxt = swarm.next_start_after(pn)
                if nxt is not None and nxt <= swarm.edge:
                    logger.info(tr("Trozo %s no llegó a tiempo; salto a %s"), pn, nxt)
                    pn = nxt
                    cursor.pn = pn
                    waited = 0.0
        return None
