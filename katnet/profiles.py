"""
Perfiles públicos de Katphi Net (buscador de usuarios por nick).

Solo aparece en el buscador quien lo activa en Ajustes (``discoverable``,
desactivado por defecto). Mientras está activo, el nodo publica cada pocos
minutos en el tema ``knet/users/1`` un perfil firmado con la clave de
usuario: ID, nick y una frase opcional. Si deja de publicarse, el perfil
caduca; al desactivarlo se publica una retirada.

El ID de usuario (la clave pública) es fijo; el nick se puede cambiar
cuando se quiera. Como dos personas pueden elegir el mismo nick, en la
interfaz se muestra junto a un sufijo del ID (``nick · #ABCD``).
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import hashlib
import json
import logging
import os
import struct
import time
from typing import Callable, Dict, List, Optional

from . import pubsub as ps
from .host import Connection, Host
from .identity import KeyPair, b32, b64, unb64, verify
from .wire import canonical

logger = logging.getLogger(__name__)

TOPIC = "knet/users/1"
POW_BITS = 16
ANNOUNCE_INTERVAL = 300
EXPIRY = 1800
MIN_INTERVAL = 10
MAX_SKEW_MS = 10 * 60 * 1000
MAX_PROFILES = 5000


def tag_of(user_id: str) -> str:
    """Sufijo corto del ID para distinguir nicks repetidos."""
    return (user_id or "")[:4].upper()


def _pow_hash(body: bytes, nonce: int) -> int:
    return int.from_bytes(hashlib.sha256(b"knet-pow\0" + body + struct.pack(">Q", nonce)).digest()[:8], "big")


def _pow_ok(v: int) -> bool:
    return v >> (64 - POW_BITS) == 0


def _pow_body(p: dict) -> bytes:
    return canonical({k: v for k, v in p.items() if k not in ("pow", "sig")})


def build_profile(user_key: KeyPair, fields: dict, seq: int) -> dict:
    p = dict(fields)
    p.update({"v": 1, "ns": "profile", "user": b64(user_key.public),
              "ts": int(time.time() * 1000), "seq": seq})
    nonce = int.from_bytes(os.urandom(4), "big")
    body = _pow_body(p)
    while not _pow_ok(_pow_hash(body, nonce)):
        nonce += 1
    p["pow"] = nonce
    p["sig"] = b64(user_key.sign(b"knet-profile\0" + canonical({k: v for k, v in p.items() if k != "sig"})))
    return p


def validate_profile(p, check_time: bool = True) -> Optional[str]:
    if not isinstance(p, dict) or p.get("v") != 1 or p.get("ns") != "profile":
        return "formato"
    try:
        user = unb64(p["user"])
        sig = unb64(p["sig"])
    except Exception:
        return "campos"
    if len(user) != 32:
        return "clave"
    if not p.get("gone"):
        if not isinstance(p.get("nick"), str) or not 0 < len(p["nick"].strip()) <= 32:
            return "nick"
        if not isinstance(p.get("bio", ""), str) or len(p.get("bio", "")) > 160:
            return "bio"
    if not isinstance(p.get("seq"), int) or not isinstance(p.get("ts"), int):
        return "seq/ts"
    if check_time and abs(time.time() * 1000 - p["ts"]) > MAX_SKEW_MS:
        return "hora"
    if not isinstance(p.get("pow"), int) or not _pow_ok(_pow_hash(_pow_body(p), p["pow"])):
        return "prueba de trabajo"
    if not verify(user, sig, b"knet-profile\0" + canonical({k: v for k, v in p.items() if k != "sig"})):
        return "firma"
    return None


class ProfileDirectory:
    def __init__(self, host: Host, pubsub: ps.PubSub,
                 is_blocked: Callable[[str], bool] = lambda uid: False):
        self.host = host
        self.pubsub = pubsub
        self.is_blocked = is_blocked
        self.profiles: Dict[str, dict] = {}      # user b64 -> {"p", "seen"}
        self.listeners: List[Callable[[], None]] = []
        self._synced: set = set()
        self._task: Optional[asyncio.Task] = None
        pubsub.set_validator(TOPIC, self._validate)
        host.set_handler("prof.sync", self._on_sync)
        host.on_connected.append(self._on_connected)

    def start(self) -> None:
        if self._task is None:
            self.pubsub.subscribe(TOPIC, self._on_message)
            self._task = self.host.spawn(self._expiry_loop())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None
        self.pubsub.unsubscribe(TOPIC)

    @staticmethod
    def _parse(data: bytes) -> Optional[dict]:
        try:
            p = json.loads(data.decode("utf-8"))
        except Exception:
            return None
        return p if isinstance(p, dict) else None

    def _validate(self, msg: ps.Message) -> str:
        p = self._parse(msg.data)
        if p is None or validate_profile(p) is not None or unb64(p["user"]) != msg.author:
            return ps.REJECT
        cur = self.profiles.get(p["user"])
        if cur:
            if p["seq"] <= cur["p"]["seq"]:
                return ps.IGNORE
            if not p.get("gone") and p["ts"] - cur["p"]["ts"] < MIN_INTERVAL * 1000:
                return ps.IGNORE
        return ps.ACCEPT

    def _on_message(self, msg: ps.Message) -> None:
        p = self._parse(msg.data)
        if p:
            self.accept(p)

    def accept(self, p: dict) -> bool:
        cur = self.profiles.get(p["user"])
        if cur and cur["p"]["seq"] >= p["seq"]:
            return False
        if p.get("gone"):
            if self.profiles.pop(p["user"], None) is not None:
                self._notify()
                return True
            return False
        if cur is None and len(self.profiles) >= MAX_PROFILES:
            return False
        self.profiles[p["user"]] = {"p": json.loads(json.dumps(p)), "seen": time.time()}
        self._notify()
        return True

    def _notify(self) -> None:
        for cb in list(self.listeners):
            try:
                cb()
            except Exception:
                logger.exception(tr("Error notificando el directorio de perfiles"))

    def _on_connected(self, conn: Connection) -> None:
        if len(self._synced) < 4 and conn.peer_id not in self._synced:
            self._synced.add(conn.peer_id)
            self.host.spawn(self.sync_from(conn))

    async def sync_from(self, conn: Connection) -> int:
        try:
            _h, body = await conn.request({"t": "prof.sync"}, timeout=10)
            items = json.loads(body.decode("utf-8")) if body else []
        except Exception:
            return 0
        n = 0
        for p in items[:MAX_PROFILES] if isinstance(items, list) else []:
            if validate_profile(p) is None and not p.get("gone") \
                    and time.time() * 1000 - p["ts"] < EXPIRY * 1000 and self.accept(p):
                n += 1
        return n

    async def _on_sync(self, conn: Connection, header: dict, payload: bytes):
        items = [e["p"] for e in self.profiles.values()][:MAX_PROFILES]
        return {"n": len(items)}, json.dumps(items).encode()

    async def _expiry_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            now = time.time()
            gone = [k for k, e in self.profiles.items() if now - e["seen"] > EXPIRY]
            for k in gone:
                del self.profiles[k]
            if gone:
                self._notify()

    def search(self, query: str = "", exclude: str = "") -> List[dict]:
        q = (query or "").strip().lower().lstrip("#")
        out = []
        for user, e in self.profiles.items():
            if user == exclude:
                continue
            p = e["p"]
            uid = b32(unb64(user))
            if self.is_blocked(uid):
                continue
            nick = p.get("nick", "")[:32]
            if q and q not in nick.lower() and not uid.lower().startswith(q):
                continue
            out.append({"user_id": uid, "nick": nick, "tag": tag_of(uid),
                        "bio": p.get("bio", "")[:160] if isinstance(p.get("bio"), str) else ""})
        out.sort(key=lambda u: (u["nick"].lower(), u["user_id"]))
        return out

    async def publish(self, user_key: KeyPair, fields: dict, seq: int) -> dict:
        loop = asyncio.get_running_loop()
        p = await loop.run_in_executor(None, build_profile, user_key, fields, seq)
        self.accept(p)
        self.pubsub.publish(TOPIC, json.dumps(p).encode(), user_key)
        return p
