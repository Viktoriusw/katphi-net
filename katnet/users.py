"""
Usuarios de Katphi Net: localizador, entrega de sobres y buzón personal.

Es la parte común que usan Katphi Chat y Katphi Files.

Identidad
    Tu ID de usuario es tu clave pública Ed25519 permanente (``user.key``), en
    base32: es lo que compartes para que te encuentren. De la misma semilla
    sale tu clave X25519 de cifrado.

Localizador
    El nodo cambia de dirección onion en cada sesión, así que se publica en la
    DHT un registro firmado con la dirección actual bajo
    ``SHA-256("user:" ‖ clave)``. Quien te quiere escribir lo consulta.

Entrega
    Directa si el destinatario está conectado (``msg.deliver``, con acuse); si
    no, a su buzón de la DHT (mailbox.py). Todo va en sobres cifrados de
    extremo a extremo (envelope.py).

Despacho
    Cada módulo registra los tipos de mensaje que entiende (``body["k"]``).
    Un sobre que nadie reclama (por ejemplo, un mensaje de chat con la bóveda
    cerrada) no se acusa: se queda en el buzón hasta que alguien lo atienda.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import collections
import logging
import secrets
import time
from typing import Callable, Dict, List, Optional, Tuple

from .envelope import (EnvelopeError, envelope_group_tag, envelope_id, open_sealed, seal,
                       x25519_from_seed, x_pub)
from .host import Connection, Host
from .identity import KeyPair, b32, b64, dht_key, parse_key, short_id, unb64, verify
from .kademlia import DHT
from .mailbox import MailboxService, user_box
from .wire import canonical

logger = logging.getLogger(__name__)

LOCATOR_INTERVAL = 600
MAILBOX_POLL = 45
ONLINE_WINDOW = 900

# fn(remitente_b64, cuerpo, id_del_sobre) -> True si lo ha atendido
DMHandler = Callable[[str, dict, str], bool]
# fn(sobre) -> True si lo ha atendido (sobres de grupo, KG1)
GroupHandler = Callable[[bytes], bool]


def locator_key(user_pub: bytes) -> bytes:
    return dht_key(b"user:" + user_pub)


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id() -> str:
    return secrets.token_hex(12)


def validate_locator(key: bytes, rec: dict) -> bool:
    try:
        pub = unb64(rec["user"])
        if locator_key(pub) != key or len(unb64(rec["x"])) != 32:
            return False
        body = canonical({k: v for k, v in rec.items() if k != "sig"})
        return verify(pub, unb64(rec["sig"]), body)
    except Exception:
        return False


def uid(pub_b64: str) -> str:
    """Clave en base64 (interna) → ID de usuario en base32 (el que se muestra)."""
    return b32(unb64(pub_b64))


def pub_b64(user_id: str) -> str:
    return b64(parse_key(user_id))


class Users:
    def __init__(self, host: Host, dht: DHT, mailbox: MailboxService, user_key: KeyPair):
        self.host = host
        self.dht = dht
        self.mailbox = mailbox
        self.key = user_key
        self.x_priv = x25519_from_seed(user_key.seed())
        self.x = x_pub(self.x_priv)
        self.me = b64(user_key.public)
        self.nick = "anon-" + short_id(user_key.public)[:4]
        self.locators: Dict[str, Tuple[dict, float]] = {}
        self.dm_handlers: Dict[str, DMHandler] = {}
        self.group_handlers: List[GroupHandler] = []
        self.x_hints: List[Callable[[str], Optional[str]]] = []   # claves X conocidas (contactos)
        self.active = False
        self._published = False
        self._seen: "collections.OrderedDict[str, None]" = collections.OrderedDict()
        self._task: Optional[asyncio.Task] = None
        dht.validators["user"] = validate_locator
        host.set_handler("msg.deliver", self._on_deliver)

    uid = staticmethod(uid)
    pub_b64 = staticmethod(pub_b64)

    # ── Ciclo de vida ────────────────────────────────────────────────────

    def start(self) -> None:
        """Lo arranca el primer módulo que necesita usuarios (chat o archivos)."""
        if self.active:
            return
        self.active = True
        self._task = self.host.spawn(self._loop())

    def stop(self) -> None:
        self.active = False
        if self._task:
            self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        tick = 0
        while self.active:
            try:
                # Hasta tener dirección (Tor tarda) se reintenta cada 15 s
                if not self._published or tick % (LOCATOR_INTERVAL // 15) == 0:
                    if await self.publish_locator():
                        self._published = True
                if tick % (MAILBOX_POLL // 15) == 0:
                    await self.check_mailbox()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(tr("Error en el bucle de usuarios"))
            tick += 1
            await asyncio.sleep(15)

    # ── Localizador ──────────────────────────────────────────────────────

    def locator_record(self) -> dict:
        rec = {"ns": "user", "user": self.me, "x": b64(self.x), "nick": self.nick[:32],
               "node": b64(self.host.peer_id), "addrs": self.host.listen_addrs(),
               "ts": now_ms(), "seq": now_ms()}
        rec["sig"] = b64(self.key.sign(canonical(rec)))
        return rec

    async def publish_locator(self) -> int:
        if not self.host.listen_addrs():
            return 0
        rec = self.locator_record()
        self.locators[self.me] = (rec, time.time())
        try:
            return await self.dht.put(locator_key(self.key.public), rec)
        except Exception as e:
            logger.debug(tr("No se pudo publicar el localizador: %s"), e)
            return 0

    def republish(self) -> None:
        if self.active:
            self.host.spawn(self.publish_locator())

    async def lookup(self, pub: str, fresh: bool = False) -> Optional[dict]:
        cached = self.locators.get(pub)
        if cached and not fresh and time.time() - cached[1] < 120:
            return cached[0]
        try:
            rec = await self.dht.get(locator_key(unb64(pub)))
        except Exception:
            rec = None
        if rec:
            self.locators[pub] = (rec, time.time())
        return rec

    def online(self, pub: str) -> bool:
        rec = self.locators.get(pub)
        return bool(rec) and time.time() - rec[1] < ONLINE_WINDOW

    def known_nick(self, pub: str) -> str:
        rec = self.locators.get(pub)
        return str(rec[0].get("nick", ""))[:32] if rec else ""

    async def connect_user(self, pub: str) -> Connection:
        for fresh in (False, True):
            rec = await self.lookup(pub, fresh=fresh)
            if not rec:
                continue
            try:
                return await self.host.connect(unb64(rec["node"]), rec.get("addrs", []))
            except Exception:
                continue
        raise ConnectionError(tr("el usuario no está conectado"))

    # ── Envío ────────────────────────────────────────────────────────────

    async def peer_x(self, pub: str) -> Optional[bytes]:
        for hint in self.x_hints:
            try:
                x = hint(pub)
            except Exception:
                x = None
            if x:
                return unb64(x)
        rec = await self.lookup(pub, fresh=True)
        x = rec.get("x") if rec else None
        return unb64(x) if x else None

    async def deliver(self, pub: str, env: bytes) -> Optional[str]:
        """Entrega un sobre ya sellado: "direct", "mailbox" o None si no se pudo."""
        try:
            conn = await self.connect_user(pub)
            h, _ = await conn.request({"t": "msg.deliver"}, env, timeout=20 * self.host.timeout_scale)
            if h.get("ok"):
                return "direct"
        except Exception as e:
            logger.debug(tr("Entrega directa a %s fallida: %s"), pub[:8], e)
        try:
            if await self.mailbox.put(user_box(unb64(pub)), env) > 0:
                return "mailbox"
        except Exception as e:
            logger.debug(tr("Buzón de %s no disponible: %s"), pub[:8], e)
        return None

    async def send(self, pub: str, body: dict) -> Optional[str]:
        """Sella ``body`` para ``pub`` y lo entrega. None si no hay forma ahora."""
        x = await self.peer_x(pub)
        if x is None:
            return None
        return await self.deliver(pub, seal(x, self.key, body))

    # ── Recepción ────────────────────────────────────────────────────────

    async def _on_deliver(self, conn: Connection, h: dict, payload: bytes):
        return {"ok": self.receive(payload)}

    def receive(self, env: bytes) -> bool:
        eid = envelope_id(env)
        if eid in self._seen:
            return True
        try:
            if envelope_group_tag(env) is not None:
                ok = any(h(env) for h in list(self.group_handlers))
            else:
                sender, body = open_sealed(env, self.x_priv)
                handler = self.dm_handlers.get(str(body.get("k", "")))
                ok = bool(handler and handler(b64(sender), body, eid))
        except EnvelopeError as e:
            logger.debug(tr("Sobre descartado: %s"), e)
            return False
        except Exception:
            logger.exception(tr("Error procesando un sobre"))
            return False
        if ok:
            self._seen[eid] = None
            while len(self._seen) > 4000:
                self._seen.popitem(last=False)
        return ok

    async def check_mailbox(self) -> int:
        try:
            envs = await self.mailbox.fetch(user_box(self.key.public))
        except Exception:
            envs = []
        done = [envelope_id(env) for env in envs if self.receive(env)]
        if done:
            self.host.spawn(self.mailbox.delete(self.key, done))
        return len(done)
