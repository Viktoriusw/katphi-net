"""
Buzones en la DHT para quien no está conectado.

Un mensaje para un usuario desconectado se guarda (cifrado: es un sobre
KM1/KG1) en los nodos más cercanos a ``SHA-256("mbox:" ‖ clave del usuario)``.
Al conectarse, el usuario los recoge y pide borrarlos firmando con su clave
(solo el dueño del buzón puede vaciarlo). Los grupos usan
``SHA-256("gbox:" ‖ etiqueta de la época)`` y sus mensajes caducan solos.

Quien guarda un buzón solo ve sobres opacos de tamaño rellenado.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import collections
import logging
import struct
import time
from typing import Dict, List, Tuple

from .host import Connection, Host
from .identity import KeyPair, b64, dht_key, unb64, verify
from .kademlia import DHT
from .envelope import MAX_ENVELOPE, envelope_id

logger = logging.getLogger(__name__)

TTL = 7 * 24 * 3600
MAX_PER_BOX = 500
MAX_BOXES = 5000
REPLICAS = 5


def user_box(user_pub: bytes) -> bytes:
    return dht_key(b"mbox:" + user_pub)


def group_box(tag: str) -> bytes:
    return dht_key(b"gbox:" + tag.encode())


def _pack(items: List[bytes]) -> bytes:
    return b"".join(struct.pack(">I", len(x)) + x for x in items)


def _unpack(data: bytes) -> List[bytes]:
    out, pos = [], 0
    while pos + 4 <= len(data) and len(out) < MAX_PER_BOX * 2:
        (n,) = struct.unpack_from(">I", data, pos)
        pos += 4
        if n > MAX_ENVELOPE or pos + n > len(data):
            break
        out.append(data[pos:pos + n])
        pos += n
    return out


def _del_bytes(key: bytes, ids: List[str], ts: int) -> bytes:
    return b"katphi-net mbox-del\0" + key + ",".join(ids).encode() + struct.pack(">Q", ts)


class MailboxService:
    def __init__(self, host: Host, dht: DHT):
        self.host = host
        self.dht = dht
        self.boxes: Dict[bytes, "collections.OrderedDict[str, Tuple[bytes, float]]"] = {}
        host.set_handler("mbox.put", self._on_put)
        host.set_handler("mbox.get", self._on_get)
        host.set_handler("mbox.del", self._on_del)

    # ── Almacén local ────────────────────────────────────────────────────

    def _store(self, key: bytes, env: bytes) -> bool:
        if len(env) > MAX_ENVELOPE:
            return False
        box = self.boxes.get(key)
        if box is None:
            if len(self.boxes) >= MAX_BOXES:
                self._expire()
                if len(self.boxes) >= MAX_BOXES:
                    return False
            box = self.boxes[key] = collections.OrderedDict()
        eid = envelope_id(env)
        if eid not in box:
            box[eid] = (env, time.time() + TTL)
            while len(box) > MAX_PER_BOX:
                box.popitem(last=False)
        return True

    def _expire(self) -> None:
        now = time.time()
        for key in list(self.boxes):
            box = self.boxes[key]
            for eid in [e for e, (_, exp) in box.items() if exp < now]:
                del box[eid]
            if not box:
                del self.boxes[key]

    def _items(self, key: bytes) -> List[bytes]:
        self._expire()
        return [env for env, _ in self.boxes.get(key, {}).values()]

    # ── Manejadores ──────────────────────────────────────────────────────

    def _key(self, h: dict) -> bytes:
        key = unb64(h.get("key", ""))
        if len(key) != 32:
            raise ValueError(tr("clave no válida"))
        return key

    async def _on_put(self, conn: Connection, h: dict, payload: bytes):
        return {"ok": self._store(self._key(h), payload)}

    async def _on_get(self, conn: Connection, h: dict, payload: bytes):
        items = self._items(self._key(h))
        return {"n": len(items)}, _pack(items)

    async def _on_del(self, conn: Connection, h: dict, payload: bytes):
        key = self._key(h)
        pub = unb64(h.get("pub", ""))
        ids = [str(i) for i in h.get("ids", [])][:MAX_PER_BOX]
        ts = int(h.get("ts", 0))
        if user_box(pub) != key or abs(time.time() - ts) > 600:
            return {"ok": False}
        if not verify(pub, unb64(h.get("sig", "")), _del_bytes(key, ids, ts)):
            return {"ok": False}
        box = self.boxes.get(key, {})
        for eid in ids:
            box.pop(eid, None)
        return {"ok": True}

    # ── Cliente ──────────────────────────────────────────────────────────

    async def _closest(self, key: bytes) -> List[bytes]:
        try:
            peers = await self.dht.find_node(key)
        except Exception:
            peers = []
        if not peers:
            peers = self.dht.table.closest(key, REPLICAS)
        return peers[:REPLICAS]

    async def _call(self, pid: bytes, header: dict, payload: bytes = b""):
        t = 15 * self.host.timeout_scale
        conn = await self.host.connect(pid, timeout=t)
        return await conn.request(header, payload, timeout=t)

    async def put(self, key: bytes, env: bytes) -> int:
        """Guarda el sobre en los nodos más cercanos. Devuelve cuántos lo aceptaron."""
        peers = await self._closest(key)
        header = {"t": "mbox.put", "key": b64(key)}

        async def one(pid):
            try:
                h, _ = await self._call(pid, header, env)
                return bool(h.get("ok"))
            except Exception:
                return False
        results = await asyncio.gather(*(one(p) for p in peers))
        return sum(results)

    async def fetch(self, key: bytes) -> List[bytes]:
        peers = await self._closest(key)
        found: Dict[str, bytes] = {}

        async def one(pid):
            try:
                _, body = await self._call(pid, {"t": "mbox.get", "key": b64(key)})
            except Exception:
                return
            for env in _unpack(body):
                found[envelope_id(env)] = env
        await asyncio.gather(*(one(p) for p in peers))
        for env in self._items(key):
            found[envelope_id(env)] = env
        return list(found.values())

    async def delete(self, owner: KeyPair, ids: List[str]) -> None:
        if not ids:
            return
        key = user_box(owner.public)
        ts = int(time.time())
        header = {"t": "mbox.del", "key": b64(key), "pub": b64(owner.public), "ids": ids,
                  "ts": ts, "sig": b64(owner.sign(_del_bytes(key, ids, ts)))}
        box = self.boxes.get(key, {})
        for eid in ids:
            box.pop(eid, None)
        peers = await self._closest(key)
        await asyncio.gather(*(self._call(p, header) for p in peers), return_exceptions=True)
