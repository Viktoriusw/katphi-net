"""
Filtros locales de contenido.

Sin moderación central, cada usuario decide qué no quiere ver ni reenviar:

- Bloqueos propios: salas, usuarios del chat y palabras en el título.
- Ocultar salas para adultos (marcadas como NSFW por el emisor).
- Listas comunitarias suscribibles (URL https o fichero local) en JSON:

      {"name": "...", "rooms": [ids], "users": [ids], "keywords": [...],
       "signer": "<clave pública>", "sig": "<firma>"}

  Si al suscribirse se fija la clave del firmante (``url#clave``), la lista
  solo se acepta con una firma válida de esa clave sobre el JSON canónico
  sin el campo ``sig``.

Las salas bloqueadas tampoco se reenvían a otros nodos.

En la red Tor las listas se descargan SOLO por Tor (https o .onion, sin seguir
redirecciones y sin decir que es Katphi), y no se intenta hasta que Tor esté
listo: su servidor no ve la IP del usuario.
"""
from __future__ import annotations

from katnet._tr import tr
import http.client
import json
import logging
import secrets
import socket
import ssl
import struct
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from katnet.identity import b64, parse_key, unb64, verify
from katnet.wire import canonical

logger = logging.getLogger(__name__)

REFRESH = 6 * 3600
RETRY_AFTER = 600
MAX_LIST_BYTES = 4 * 1024 * 1024
TOR_TIMEOUT = 60


def _norm(id_text: str) -> Optional[str]:
    """IDs en base32 o base64 → base64 (como van en los mensajes)."""
    try:
        return b64(parse_key(id_text))
    except Exception:
        return None


class _TorNotReady(Exception):
    pass


def _socks_socket(socks: Tuple[str, int], host: str, port: int) -> socket.socket:
    """Conexión a ``host:port`` por el SOCKS5 de Tor, que resuelve el nombre, en
    un circuito propio (usuario SOCKS aleatorio). Bloqueante."""
    sock = socket.create_connection(socks, timeout=TOR_TIMEOUT)

    def read(n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError(tr("Tor cerró la conexión"))
            data += chunk
        return data
    try:
        user = secrets.token_hex(8).encode()
        sock.sendall(b"\x05\x01\x02")
        if read(2) != b"\x05\x02":
            raise ConnectionError(tr("el proxy SOCKS de Tor rechazó la conexión"))
        sock.sendall(bytes([1, len(user)]) + user + b"\x03ktv")
        if read(2)[1] != 0:
            raise ConnectionError(tr("autenticación SOCKS rechazada"))
        name = host.encode("idna")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + struct.pack(">H", port))
        head = read(4)
        if head[1] != 0:
            raise ConnectionError(tr("Tor no pudo conectar (error SOCKS {value})", value=head[1]))
        read({1: 4 + 2, 4: 16 + 2}.get(head[3], read(1)[0] + 2 if head[3] == 3 else 0))
        return sock
    except BaseException:
        sock.close()
        raise


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:
        import certifi      # el .exe empaquetado puede no ver los certificados del sistema
        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx


def _download_over_tor(socks: Tuple[str, int], url: str) -> bytes:
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    onion = host.endswith(".onion")
    if parts.scheme != "https" and not (parts.scheme == "http" and onion):
        raise ValueError(tr("en la red Tor las listas tienen que ser https o .onion"))
    port = parts.port or (443 if parts.scheme == "https" else 80)
    sock = _socks_socket(socks, host, port)
    conn = http.client.HTTPConnection(host, port, timeout=TOR_TIMEOUT)
    try:
        conn.sock = _tls_context().wrap_socket(sock, server_hostname=host) \
            if parts.scheme == "https" else sock
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        conn.request("GET", path, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
        resp = conn.getresponse()
        # Sin redirecciones: es la forma más simple de no acabar en otro sitio
        if resp.status != 200:
            raise ValueError(tr("respuesta HTTP {status}", status=resp.status))
        return resp.read(MAX_LIST_BYTES + 1)
    finally:
        conn.close()
        sock.close()


class Blocklist:
    def __init__(self, settings, tor_socks: Optional[Callable[[], Optional[Tuple[str, int]]]] = None):
        self.settings = settings
        # None = red "clear" (descarga directa); si no, devuelve el SOCKS de Tor o
        # None mientras Tor no esté listo
        self.tor_socks = tor_socks
        self.lists: Dict[str, dict] = {}       # fuente -> {"rooms", "users", "keywords", "name", "ts"}
        self.rejected: Set[str] = set()        # salas maliciosas detectadas en esta sesión
        self._next_try: Dict[str, float] = {}

    # ── Comprobaciones ───────────────────────────────────────────────────

    def _all(self, key: str) -> Set[str]:
        out = set()
        for lst in self.lists.values():
            out.update(lst.get(key, ()))
        return out

    def room_blocked(self, ann: dict) -> bool:
        """No mostrar en la lista: bloqueada o NSFW con el filtro activo."""
        return self._hard_blocked(ann) or bool(self.settings.hide_nsfw and ann.get("nsfw"))

    def _hard_blocked(self, ann: dict) -> bool:
        room = ann.get("room", "")
        if room in self.rejected or room in self.settings.blocked_rooms or room in self._all("rooms"):
            return True
        title = str(ann.get("title", "")).lower()
        words = [w.lower() for w in self.settings.blocked_keywords] + list(self._all("keywords"))
        return any(w and w in title for w in words)

    def should_relay(self, ann: dict) -> bool:
        return not self._hard_blocked(ann)

    def user_blocked(self, user_b64: str) -> bool:
        return user_b64 in self.settings.blocked_users or user_b64 in self._all("users")

    # ── Edición ──────────────────────────────────────────────────────────

    def reject_room(self, room_b64: str) -> None:
        self.rejected.add(room_b64)

    def block_room(self, room_id: str) -> None:
        key = _norm(room_id)
        if key and key not in self.settings.blocked_rooms:
            self.settings.blocked_rooms.append(key)
            self.settings.save()

    def unblock_room(self, room_id: str) -> None:
        key = _norm(room_id)
        if key in self.settings.blocked_rooms:
            self.settings.blocked_rooms.remove(key)
            self.settings.save()

    def block_user(self, user: str) -> None:
        key = _norm(user) or user
        if key not in self.settings.blocked_users:
            self.settings.blocked_users.append(key)
            self.settings.save()

    # ── Listas suscritas ─────────────────────────────────────────────────

    @staticmethod
    def parse_list(raw: bytes, signer: Optional[bytes]) -> dict:
        if len(raw) > MAX_LIST_BYTES:
            raise ValueError(tr("lista demasiado grande"))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError(tr("formato no válido"))
        if signer is not None:
            try:
                sig = unb64(data.get("sig", ""))
            except Exception:
                raise ValueError(tr("lista sin firma")) from None
            body = canonical({k: v for k, v in data.items() if k != "sig"})
            if not verify(signer, sig, body):
                raise ValueError(tr("firma de la lista no válida"))
        out = {"name": str(data.get("name", ""))[:80], "ts": time.time(),
               "rooms": {r for r in (_norm(x) for x in data.get("rooms", []) if isinstance(x, str)) if r},
               "users": {u for u in (_norm(x) for x in data.get("users", []) if isinstance(x, str)) if u},
               "keywords": {str(k).lower()[:60] for k in data.get("keywords", []) if isinstance(k, str) and k}}
        return out

    def _fetch(self, source: str) -> bytes:
        if not source.startswith(("https://", "http://")):
            return Path(source).expanduser().read_bytes()
        if self.tor_socks is not None:
            socks = self.tor_socks()
            if socks is None:
                raise _TorNotReady()
            return _download_over_tor(socks, source)
        req = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read(MAX_LIST_BYTES + 1)

    def pending(self) -> bool:
        """Hay listas por descargar y ya se puede intentar."""
        if self.tor_socks is not None and self.tor_socks() is None:
            return False
        now = time.time()
        return any(e not in self.lists and now >= self._next_try.get(e, 0)
                   for e in self.settings.blocklists)

    def refresh(self, force: bool = False) -> List[str]:
        """Descarga las listas suscritas (bloqueante). Devuelve errores."""
        errors = []
        now = time.time()
        for entry in list(self.settings.blocklists):
            source, _, signer_text = entry.partition("#")
            current = self.lists.get(entry)
            if current and not force and now - current["ts"] < REFRESH:
                continue
            if not force and now < self._next_try.get(entry, 0):
                continue
            try:
                signer = parse_key(signer_text) if signer_text else None
                self.lists[entry] = self.parse_list(self._fetch(source), signer)
                self._next_try.pop(entry, None)
            except _TorNotReady:
                continue            # sin Tor no se intenta; pending() avisa cuando esté listo
            except Exception as e:
                self._next_try[entry] = now + RETRY_AFTER
                errors.append(f"{source}: {e}")
                logger.warning(tr("Lista de bloqueo %s: %s"), source, e)
        for entry in [e for e in self.lists if e not in self.settings.blocklists]:
            del self.lists[entry]
        return errors

    def summary(self) -> List[dict]:
        return [{"source": k.partition("#")[0], "signed": bool(k.partition("#")[2]),
                 "name": v.get("name", ""), "rooms": len(v["rooms"]), "users": len(v["users"]),
                 "keywords": len(v["keywords"])} for k, v in self.lists.items()]
