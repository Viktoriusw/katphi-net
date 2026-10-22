"""
Intercambio de archivos entre usuarios de Katphi Net.

Enviar
    Al adjuntar un archivo (de la bóveda o del disco) se crea una oferta que
    viaja dentro del mensaje cifrado: id de transferencia, nombre, tamaño,
    SHA-256 del archivo, raíz de las huellas de los bloques (``hroot``) y un
    token secreto. Quien tiene el token puede pedir bloques al remitente.

Recibir
    El receptor acepta (o se descarga solo si es pequeño), comprueba que
    cabe en su bóveda, pide la lista de huellas de bloque (verificada contra
    ``hroot``, que viene firmado en el mensaje) y descarga los bloques en
    paralelo, verificando cada uno. Se guarda cifrado directamente en la
    bóveda. Se puede pausar y reanudar, también tras reiniciar.

Todo viaja por las conexiones cifradas de la red (por Tor en modo Tor).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import secrets
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .host import Connection, Host, RequestError
from .identity import b64, unb64
from .ratelimit import RateMeter
from .vault import CHUNK, IncomingFile, QuotaExceeded, Vault, VaultError, chunk_count

logger = logging.getLogger(__name__)

PARALLEL = 4
AUTO_DOWNLOAD_DEFAULT = 5 * 1024 * 1024


def hroot_of(hashes: bytes) -> str:
    return hashlib.sha256(b"katphi-net chunks\0" + hashes).hexdigest()


def _hash_path(path: Path):
    whole = hashlib.sha256()
    chunks = []
    with open(path, "rb") as fh:
        while True:
            data = fh.read(CHUNK)
            if not data:
                break
            whole.update(data)
            chunks.append(hashlib.sha256(data).digest())
    if not chunks:
        chunks.append(hashlib.sha256(b"").digest())
    return whole.hexdigest(), b"".join(chunks)


class Transfer:
    def __init__(self, record: dict):
        self.r = record
        self.rx = RateMeter(3)
        self.task: Optional[asyncio.Task] = None
        self.incoming: Optional[IncomingFile] = None
        self.hashes: Optional[bytes] = None

    @property
    def xfer(self) -> str:
        return self.r["xfer"]

    def view(self) -> dict:
        r = self.r
        total = r["offer"]["chunks"]
        done = len(r.get("done", []))
        return {"xfer": r["xfer"], "name": r["offer"]["name"], "size": r["offer"]["size"],
                "state": r["state"], "progress": done / total if total else 0,
                "speed": round(self.rx.rate), "conv": r.get("conv"), "msg": r.get("msg"),
                "error": r.get("error", ""), "vault_id": r.get("vault_id"), "direction": "in",
                "from": r.get("from_nick", "")}


class FileService:
    def __init__(self, host: Host, vault: Vault, messenger):
        self.host = host
        self.vault = vault
        self.messenger = messenger
        messenger.files = self
        self.shares: Dict[str, dict] = {}         # xfer -> {kind, fid|path, token, hashes(b64)}
        self.transfers: Dict[str, Transfer] = {}
        self.uploads: Dict[str, dict] = {}       # xfer -> {name, sent, rate}
        self.auto_download = AUTO_DOWNLOAD_DEFAULT
        self.listeners: List[Callable[[str, object], None]] = []
        self.active = False
        host.set_handler("file.chunk", self._on_chunk)
        host.set_handler("file.hashes", self._on_hashes)
        messenger.listeners.append(self._on_messenger_event)

    def emit(self, event: str, data) -> None:
        for cb in list(self.listeners):
            try:
                cb(event, data)
            except Exception:
                logger.exception("Error en un oyente de archivos")

    @property
    def store(self):
        return self.vault.store

    # ── Ciclo de vida ────────────────────────────────────────────────────

    def start(self) -> None:
        if self.active or not self.vault.unlocked:
            return
        self.active = True
        self.shares = self.store.get("shares", {})
        for rec in self.store.get("transfers", []):
            t = Transfer(rec)
            self.transfers[t.xfer] = t
            if rec["state"] in ("downloading", "queued"):
                rec["state"] = "queued"
                self._spawn(t)
        self.emit("transfers", self.list_transfers())

    def stop(self) -> None:
        if not self.active:
            return
        for t in self.transfers.values():
            if t.task:
                t.task.cancel()
        self._save_transfers()
        self.active = False
        self.transfers.clear()
        self.shares.clear()

    def _save_transfers(self) -> None:
        if self.vault.unlocked:
            self.store.put("transfers", [t.r for t in self.transfers.values()
                                         if t.r["state"] not in ("cancelled",)][-300:])

    def _save_shares(self) -> None:
        self.store.put("shares", self.shares)

    # ── Compartir ────────────────────────────────────────────────────────

    async def offer_from_vault(self, fid: str) -> dict:
        f = self.vault.get(fid)

        def hashes():
            out = []
            whole = hashlib.sha256()
            for data in self.vault.iter_chunks(fid):
                whole.update(data)
                out.append(hashlib.sha256(data).digest())
            return whole.hexdigest(), b"".join(out)
        sha, hs = await asyncio.get_running_loop().run_in_executor(None, hashes)
        return self._register_share({"kind": "vault", "fid": fid}, f.name, f.size, sha, hs, f.mime)

    async def offer_from_path(self, path: str) -> dict:
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(path)
        sha, hs = await asyncio.get_running_loop().run_in_executor(None, _hash_path, p)
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        st = p.stat()
        return self._register_share({"kind": "path", "path": str(p), "mtime": st.st_mtime},
                                    p.name, st.st_size, sha, hs, mime)

    def _register_share(self, src: dict, name: str, size: int, sha: str, hashes: bytes,
                        mime: str) -> dict:
        xfer = secrets.token_hex(12)
        token = b64(secrets.token_bytes(24))
        self.shares[xfer] = dict(src, token=token, hashes=b64(hashes), size=size, name=name,
                                 created=time.time())
        self._save_shares()
        return {"xfer": xfer, "name": name[:200], "size": size, "sha256": sha,
                "hroot": hroot_of(hashes), "chunks": chunk_count(size), "token": token,
                "mime": mime, "sources": [self.messenger.me]}

    def _share(self, h: dict) -> dict:
        share = self.shares.get(str(h.get("xfer", "")))
        if share is None or not secrets.compare_digest(share["token"], str(h.get("token", ""))):
            raise RequestError("no autorizado")
        return share

    async def _on_hashes(self, conn: Connection, h: dict, payload: bytes):
        share = self._share(h)
        return {"n": len(unb64(share["hashes"])) // 32}, unb64(share["hashes"])

    async def _on_chunk(self, conn: Connection, h: dict, payload: bytes):
        if not self.active:
            raise RequestError("no disponible")
        share = self._share(h)
        i = int(h.get("i", -1))
        n = chunk_count(share["size"])
        if not 0 <= i < n:
            raise RequestError("bloque fuera de rango")
        loop = asyncio.get_running_loop()
        if share["kind"] == "vault":
            data = await loop.run_in_executor(None, self.vault.read_chunk, share["fid"], i)
        else:
            def read():
                p = Path(share["path"])
                if abs(p.stat().st_mtime - share["mtime"]) > 1:
                    raise RequestError("el archivo ha cambiado en el disco")
                with open(p, "rb") as fh:
                    fh.seek(i * CHUNK)
                    return fh.read(CHUNK)
            data = await loop.run_in_executor(None, read)
        up = self.uploads.setdefault(h["xfer"], {"name": share["name"], "sent": 0, "rate": RateMeter(3)})
        up["sent"] += len(data)
        up["rate"].add(len(data))
        return {"i": i}, data

    # ── Descargar ────────────────────────────────────────────────────────

    def _on_messenger_event(self, event: str, data) -> None:
        if event != "msg" or not self.active:
            return
        msg = data["msg"]
        f = msg.get("file")
        if not f or msg.get("out") or not f.get("xfer"):
            return
        if 0 < int(f.get("size", 0)) <= self.auto_download:
            conv = self.messenger._conv(data["conv"])
            if conv and not conv.get("request"):
                self.download(data["conv"], msg["id"], auto=True)

    def download(self, conv_id: str, msg_id: str, folder: Optional[str] = None,
                 auto: bool = False) -> dict:
        msg = self.store.get_msg(msg_id)
        if not msg or not msg.get("file"):
            raise ValueError("ese mensaje no tiene archivo")
        offer = msg["file"]
        xfer = offer["xfer"]
        existing = self.transfers.get(xfer)
        if existing and existing.r["state"] in ("queued", "downloading", "done"):
            return existing.view()
        conv = self.messenger._conv(conv_id) or {}
        title = self.messenger._conv_view(conv).get("title", "") if conv else ""
        rec = {"xfer": xfer, "offer": offer, "conv": conv_id, "msg": msg_id, "state": "queued",
               "done": [], "folder": folder or ("/Recibidos/" + (title or "otros").replace("/", "_")),
               "from": offer.get("sources", [""])[0], "from_nick": msg.get("nick", ""),
               "fid": None, "created": time.time(), "auto": auto}
        t = Transfer(rec)
        self.transfers[xfer] = t
        self._spawn(t)
        self._save_transfers()
        self.emit("transfer", t.view())
        return t.view()

    def pause(self, xfer: str) -> None:
        t = self.transfers.get(xfer)
        if t and t.r["state"] in ("queued", "downloading"):
            t.r["state"] = "paused"
            if t.task:
                t.task.cancel()
            self._save_transfers()
            self.emit("transfer", t.view())

    def resume(self, xfer: str) -> None:
        t = self.transfers.get(xfer)
        if t and t.r["state"] in ("paused", "error"):
            t.r["state"] = "queued"
            t.r.pop("error", None)
            self._spawn(t)
            self.emit("transfer", t.view())

    def cancel(self, xfer: str) -> None:
        t = self.transfers.get(xfer)
        if t is None:
            return
        if t.task:
            t.task.cancel()
        if t.r["state"] != "done":
            if t.incoming is not None:
                t.incoming.abort()
            elif t.r.get("fid"):
                try:
                    self.vault.begin_incoming(t.r["offer"]["size"], "x", "/", "", fid=t.r["fid"]).abort()
                except Exception:
                    pass
        t.r["state"] = "cancelled"
        del self.transfers[xfer]
        self._save_transfers()
        self.emit("transfers", self.list_transfers())

    def list_transfers(self) -> List[dict]:
        out = [t.view() for t in self.transfers.values()]
        for xfer, up in self.uploads.items():
            out.append({"xfer": xfer, "name": up["name"], "direction": "out", "state": "serving",
                        "sent": up["sent"], "speed": round(up["rate"].rate)})
        return out

    def _spawn(self, t: Transfer) -> None:
        t.task = self.host.spawn(self._run(t))

    async def _run(self, t: Transfer) -> None:
        r = t.r
        offer = r["offer"]
        try:
            r["state"] = "downloading"
            self.emit("transfer", t.view())
            t.incoming = self.vault.begin_incoming(offer["size"], offer["name"], r["folder"],
                                                   offer.get("sha256", ""),
                                                   source={"user": self.messenger.uid(r["from"]) if r["from"] else "",
                                                           "nick": r.get("from_nick", ""),
                                                           "conv": r.get("conv")},
                                                   fid=r.get("fid"))
            r["fid"] = t.incoming.fid
            t.incoming.done = set(r.get("done", []))
            self._save_transfers()
            conn = await self._connect_source(offer)
            if t.hashes is None:
                hdr, hashes = await conn.request({"t": "file.hashes", "xfer": offer["xfer"],
                                                  "token": offer["token"]},
                                                 timeout=60 * self.host.timeout_scale)
                if hroot_of(hashes) != offer.get("hroot") or len(hashes) != 32 * offer["chunks"]:
                    raise VaultError("la lista de bloques no coincide con la oferta")
                t.hashes = hashes
            pending = [i for i in range(offer["chunks"]) if i not in t.incoming.done]
            queue: asyncio.Queue = asyncio.Queue()
            for i in pending:
                queue.put_nowait(i)
            last_save = [time.monotonic()]

            async def worker():
                nonlocal conn
                while not queue.empty():
                    i = queue.get_nowait()
                    for attempt in range(4):
                        try:
                            if conn.closed:
                                conn = await self._connect_source(offer)
                            _, data = await conn.request(
                                {"t": "file.chunk", "xfer": offer["xfer"], "token": offer["token"], "i": i},
                                timeout=90 * self.host.timeout_scale)
                            if hashlib.sha256(data).digest() != t.hashes[i * 32:(i + 1) * 32]:
                                raise VaultError(f"bloque {i} dañado")
                            await asyncio.get_running_loop().run_in_executor(
                                None, t.incoming.write_chunk, i, data)
                            break
                        except (RequestError, ConnectionError, asyncio.TimeoutError, VaultError) as e:
                            if attempt == 3:
                                raise
                            logger.debug("Reintento del bloque %s: %s", i, e)
                            await asyncio.sleep(2 * (attempt + 1))
                    t.rx.add(len(data))
                    r["done"] = sorted(t.incoming.done)
                    if time.monotonic() - last_save[0] > 2:
                        last_save[0] = time.monotonic()
                        self._save_transfers()
                        self.emit("transfer", t.view())

            await asyncio.gather(*(worker() for _ in range(min(PARALLEL, max(1, len(pending))))))
            vf = await asyncio.get_running_loop().run_in_executor(None, t.incoming.finalize)
            r["state"] = "done"
            r["vault_id"] = vf.fid
            t.incoming = None
            self._mark_message(r, vf.fid)
            # Lo descargado también se puede servir a otros miembros del grupo
            self.shares[offer["xfer"]] = {"kind": "vault", "fid": vf.fid, "token": offer["token"],
                                          "hashes": b64(t.hashes), "size": offer["size"],
                                          "name": offer["name"], "created": time.time()}
            self._save_shares()
        except asyncio.CancelledError:
            if r["state"] == "downloading":
                r["state"] = "paused"
            self._save_transfers()
            raise
        except QuotaExceeded as e:
            r["state"] = "error"
            r["error"] = str(e)
        except Exception as e:
            r["state"] = "error"
            r["error"] = str(e) or type(e).__name__
            logger.info("Descarga de %s fallida: %s", offer.get("name"), r["error"])
        finally:
            if r["state"] != "done" and t.incoming is not None:
                r["done"] = sorted(t.incoming.done)
            self._save_transfers()
            self.emit("transfer", t.view())

    async def _connect_source(self, offer: dict) -> Connection:
        errors = []
        for pub in offer.get("sources", []):
            if pub == self.messenger.me:
                continue
            try:
                return await self.messenger.connect_user(pub)
            except Exception as e:
                errors.append(str(e))
        raise ConnectionError("ninguna fuente disponible: el remitente no está conectado")

    def _mark_message(self, r: dict, fid: str) -> None:
        msg = self.store.get_msg(r["msg"])
        if msg and msg.get("file"):
            msg["file"]["vault_id"] = fid
            self.messenger._update_message(r["conv"], msg)
