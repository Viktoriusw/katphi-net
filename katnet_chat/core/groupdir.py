"""
Directorio de grupos públicos de Katphi Chat.

Un grupo público aparece en el buscador y cualquiera puede unirse. Sus
administradores conectados publican cada minuto en el tema
``kchat/groups/1`` un anuncio firmado con su clave de usuario: nombre,
descripción, tipo (grupo o canal), número de miembros y quién atiende las
peticiones para entrar. Si ningún administrador está conectado durante
unos minutos, el grupo desaparece de la lista (nadie podría aceptar a los
que quieren entrar).

Como en el directorio de salas de TV, cada anuncio lleva una prueba de
trabajo contra el spam, y al entrar en la red se pide la lista a los
primeros vecinos.

Los mensajes de un grupo público siguen cifrados entre sus miembros, pero
como cualquiera puede unirse, no son confidenciales.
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

from katnet import pubsub as ps
from katnet.host import Connection, Host
from katnet.identity import KeyPair, b32, b64, short_id, unb32, unb64, verify
from katnet.wire import canonical

logger = logging.getLogger(__name__)

TOPIC = "kchat/groups/1"
POW_BITS = 16
ANNOUNCE_INTERVAL = 60
EXPIRY = 300
MIN_INTERVAL = 20
MAX_SKEW_MS = 10 * 60 * 1000
MAX_GROUPS = 2000


def _pow_hash(body: bytes, nonce: int) -> int:
    h = hashlib.sha256(b"kchat-pow\0" + body + struct.pack(">Q", nonce)).digest()
    return int.from_bytes(h[:8], "big")


def _pow_ok(value: int, bits: int = POW_BITS) -> bool:
    return value >> (64 - bits) == 0


def _body_for_pow(ann: dict) -> bytes:
    return canonical({k: v for k, v in ann.items() if k not in ("pow", "sig")})


def solve_pow(body: bytes, bits: int = POW_BITS) -> int:
    nonce = int.from_bytes(os.urandom(4), "big")
    while not _pow_ok(_pow_hash(body, nonce), bits):
        nonce += 1
    return nonce


def build_announcement(user_key: KeyPair, fields: dict, seq: int) -> dict:
    """Anuncio firmado con la clave del administrador (bloqueante: ~50–200 ms)."""
    ann = dict(fields)
    ann.update({"v": 1, "ns": "group", "by": b64(user_key.public),
                "ts": int(time.time() * 1000), "seq": seq})
    ann["pow"] = solve_pow(_body_for_pow(ann))
    ann["sig"] = b64(user_key.sign(b"kchat-group-ann\0" + canonical(
        {k: v for k, v in ann.items() if k != "sig"})))
    return ann


def validate_announcement(ann, check_time: bool = True) -> Optional[str]:
    """None si es válido; si no, el motivo."""
    if not isinstance(ann, dict) or ann.get("v") != 1 or ann.get("ns") != "group":
        return "formato"
    try:
        by = unb64(ann["by"])
        sig = unb64(ann["sig"])
        if len(unb32(ann["gid"])) != 16:
            return "gid"
    except Exception:
        return "campos"
    if len(by) != 32:
        return "clave"
    if not ann.get("gone"):
        if not isinstance(ann.get("name"), str) or not 0 < len(ann["name"]) <= 80:
            return "nombre"
        if not isinstance(ann.get("about", ""), str) or len(ann.get("about", "")) > 300:
            return "descripción"
        if ann.get("kind") not in ("group", "channel"):
            return "tipo"
    if not isinstance(ann.get("seq"), int) or not isinstance(ann.get("ts"), int):
        return "seq/ts"
    if check_time and abs(time.time() * 1000 - ann["ts"]) > MAX_SKEW_MS:
        return "hora"
    if not isinstance(ann.get("pow"), int) or not _pow_ok(_pow_hash(_body_for_pow(ann), ann["pow"])):
        return "prueba de trabajo"
    if not verify(by, sig, b"kchat-group-ann\0" + canonical({k: v for k, v in ann.items() if k != "sig"})):
        return "firma"
    return None


def _s(v, n: int) -> str:
    return v[:n] if isinstance(v, str) else ""


class GroupDirectory:
    """Grupos públicos que este nodo ha visto anunciados en la red."""

    def __init__(self, host: Host, pubsub: ps.PubSub,
                 is_blocked: Callable[[dict], bool] = lambda a: False):
        self.host = host
        self.pubsub = pubsub
        self.is_blocked = is_blocked
        # (gid, anunciante) -> {"ann", "seen"}: cada administrador anuncia por su cuenta
        self.entries: Dict[tuple, dict] = {}
        self.listeners: List[Callable[[], None]] = []
        self._synced: set = set()
        self._task: Optional[asyncio.Task] = None
        pubsub.set_validator(TOPIC, self._validate)
        host.set_handler("gdir.sync", self._on_sync)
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

    # ── Validación y recepción ───────────────────────────────────────────

    @staticmethod
    def _parse(data: bytes) -> Optional[dict]:
        try:
            ann = json.loads(data.decode("utf-8"))
        except Exception:
            return None
        return ann if isinstance(ann, dict) else None

    def _validate(self, msg: ps.Message) -> str:
        ann = self._parse(msg.data)
        if ann is None or validate_announcement(ann) is not None:
            return ps.REJECT
        if unb64(ann["by"]) != msg.author:
            return ps.REJECT
        cur = self.entries.get((ann["gid"], ann["by"]))
        if cur:
            if ann["seq"] <= cur["ann"]["seq"]:
                return ps.IGNORE
            if not ann.get("gone") and ann["ts"] - cur["ann"]["ts"] < MIN_INTERVAL * 1000:
                return ps.IGNORE
        if self.is_blocked(ann):
            return ps.IGNORE
        return ps.ACCEPT

    def _on_message(self, msg: ps.Message) -> None:
        ann = self._parse(msg.data)
        if ann:
            self.accept(ann)

    def accept(self, ann: dict) -> bool:
        key = (ann["gid"], ann["by"])
        cur = self.entries.get(key)
        if cur and cur["ann"]["seq"] >= ann["seq"]:
            return False
        if ann.get("gone"):
            # El grupo deja de ser público (o se ha borrado): fuera de la lista
            removed = [k for k in self.entries if k[0] == ann["gid"]] if key in self.entries else []
            for k in removed:
                self.entries.pop(k, None)
            if removed:
                self._notify()
            return bool(removed)
        if key not in self.entries and len(self.entries) >= MAX_GROUPS:
            return False
        self.entries[key] = {"ann": json.loads(json.dumps(ann)), "seen": time.time()}
        self._notify()
        return True

    def _notify(self) -> None:
        for cb in list(self.listeners):
            try:
                cb()
            except Exception:
                logger.exception(tr("Error notificando el directorio de grupos"))

    def _on_connected(self, conn: Connection) -> None:
        if len(self._synced) < 4 and conn.peer_id not in self._synced:
            self._synced.add(conn.peer_id)
            self.host.spawn(self.sync_from(conn))

    async def sync_from(self, conn: Connection) -> int:
        try:
            _h, body = await conn.request({"t": "gdir.sync"}, timeout=10)
            items = json.loads(body.decode("utf-8")) if body else []
        except Exception:
            return 0
        n = 0
        for ann in items[:MAX_GROUPS] if isinstance(items, list) else []:
            if validate_announcement(ann) is None and not ann.get("gone") and not self.is_blocked(ann) \
                    and time.time() * 1000 - ann["ts"] < EXPIRY * 1000 and self.accept(ann):
                n += 1
        return n

    async def _on_sync(self, conn: Connection, header: dict, payload: bytes):
        items = [e["ann"] for e in self.entries.values()][:MAX_GROUPS]
        return {"n": len(items)}, json.dumps(items).encode()

    async def _expiry_loop(self) -> None:
        while True:
            await asyncio.sleep(15)
            now = time.time()
            gone = [k for k, e in self.entries.items() if now - e["seen"] > EXPIRY]
            for k in gone:
                del self.entries[k]
            if gone:
                self._notify()

    # ── Consulta ─────────────────────────────────────────────────────────

    def get(self, gid: str) -> Optional[dict]:
        """El anuncio más reciente del grupo (de cualquiera de sus administradores)."""
        best = None
        for (g, _by), e in self.entries.items():
            if g == gid and (best is None or e["ann"]["ts"] > best["ts"]):
                best = e["ann"]
        return best

    def list(self, query: str = "") -> List[dict]:
        q = (query or "").strip().lower()
        out: Dict[str, dict] = {}
        for (gid, _by), e in self.entries.items():
            a = e["ann"]
            if self.is_blocked(a):
                continue
            if q and q not in _s(a.get("name"), 80).lower() and q not in _s(a.get("about"), 300).lower():
                continue
            if gid in out and out[gid]["_ts"] >= a["ts"]:
                continue
            out[gid] = {"gid": gid, "name": _s(a.get("name"), 80), "about": _s(a.get("about"), 300),
                        "kind": a.get("kind", "group"),
                        "members": a["members"] if isinstance(a.get("members"), int) else 0,
                        "admin": b32(unb64(a["by"])), "admin_nick": _s(a.get("nick"), 32),
                        "_ts": a["ts"]}
        items = sorted(out.values(), key=lambda g: (-g["members"], g["name"].lower()))
        for g in items:
            g.pop("_ts", None)
        return items

    # ── Publicación ──────────────────────────────────────────────────────

    async def publish(self, user_key: KeyPair, fields: dict, seq: int) -> dict:
        loop = asyncio.get_running_loop()
        ann = await loop.run_in_executor(None, build_announcement, user_key, fields, seq)
        self.accept(ann)
        self.pubsub.publish(TOPIC, json.dumps(ann).encode(), user_key)
        logger.debug(tr("Grupo público %s anunciado"), short_id(unb32(ann["gid"])))
        return ann
