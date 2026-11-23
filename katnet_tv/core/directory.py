"""
Directorio de salas.

Cada emisor publica cada 30 s en el tema ``ktv/rooms/1`` un anuncio firmado
con la clave de la sala: título, categoría, espectadores, calidades y cómo
llegar a su nodo. Si deja de llegar el latido (~100 s), la sala desaparece
de la lista. El mismo anuncio se guarda en la DHT para poder entrar a una
sala por su ID.

Contra spam/Sybil, cada anuncio incluye una prueba de trabajo (POW_BITS bits
a cero en SHA-256): crear miles de salas falsas cuesta CPU. Los anuncios no
válidos, demasiado frecuentes o de salas bloqueadas no se reenvían.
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
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from katnet import pubsub as ps
from katnet.host import Connection, Host
from katnet.identity import KeyPair, b32, b64, dht_key, unb64, verify
from katnet.wire import canonical

logger = logging.getLogger(__name__)

TOPIC = "ktv/rooms/1"
POW_BITS = 16
ANNOUNCE_INTERVAL = 30
EXPIRY = 100
MIN_INTERVAL = 5
MAX_SKEW_MS = 10 * 60 * 1000
CATEGORIES = ("gaming", "music", "talk", "creative", "irl", "education", "tech",
              "sports", "news", "other")


def room_record_key(room: bytes) -> bytes:
    return dht_key(b"room:" + room)


def _pow_hash(body: bytes, nonce: int) -> int:
    h = hashlib.sha256(b"ktv-pow\0" + body + struct.pack(">Q", nonce)).digest()
    return int.from_bytes(h[:8], "big")


def _leading_zeros_ok(value: int, bits: int) -> bool:
    return value >> (64 - bits) == 0


def solve_pow(body: bytes, bits: int = POW_BITS) -> int:
    nonce = int.from_bytes(os.urandom(4), "big")
    while not _leading_zeros_ok(_pow_hash(body, nonce), bits):
        nonce += 1
    return nonce


def _body_for_pow(ann: dict) -> bytes:
    return canonical({k: v for k, v in ann.items() if k not in ("pow", "sig")})


def build_announcement(room_key: KeyPair, fields: dict, seq: int) -> dict:
    """Anuncio firmado y con prueba de trabajo (bloqueante: ~50–200 ms)."""
    ann = dict(fields)
    ann.update({"v": 1, "ns": "room", "room": b64(room_key.public),
                "ts": int(time.time() * 1000), "seq": seq})
    ann["pow"] = solve_pow(_body_for_pow(ann))
    ann["sig"] = b64(room_key.sign(canonical({k: v for k, v in ann.items() if k != "sig"})))
    return ann


def _clean_str(v, n: int) -> str:
    return str(v)[:n] if isinstance(v, str) else ""


def validate_announcement(ann, check_time: bool = True) -> Optional[str]:
    """Devuelve None si es válido o el motivo del rechazo."""
    if not isinstance(ann, dict) or ann.get("v") != 1 or ann.get("ns") != "room":
        return "formato"
    try:
        room = unb64(ann["room"])
        sig = unb64(ann["sig"])
        unb64(ann["node"])
    except Exception:
        return "campos"
    if len(room) != 32:
        return "clave"
    if not isinstance(ann.get("title"), str) or not 0 < len(ann["title"]) <= 120:
        return "título"
    if not isinstance(ann.get("seq"), int) or not isinstance(ann.get("ts"), int):
        return "seq/ts"
    if check_time and abs(time.time() * 1000 - ann["ts"]) > MAX_SKEW_MS:
        return "hora"
    if not isinstance(ann.get("pow"), int) or \
            not _leading_zeros_ok(_pow_hash(_body_for_pow(ann), ann["pow"]), POW_BITS):
        return "prueba de trabajo"
    if not verify(room, sig, canonical({k: v for k, v in ann.items() if k != "sig"})):
        return "firma"
    return None


@dataclass
class RoomInfo:
    ann: dict
    seen: float

    @property
    def room(self) -> bytes:
        return unb64(self.ann["room"])

    @property
    def room_id(self) -> str:
        return b32(self.room)

    @property
    def live(self) -> bool:
        return bool(self.ann.get("live", True))

    def to_dict(self) -> dict:
        a = self.ann
        return {
            "room_id": self.room_id,
            "title": _clean_str(a.get("title"), 120),
            "category": a.get("cat") if a.get("cat") in CATEGORIES else "other",
            "lang": _clean_str(a.get("lang"), 8),
            "nsfw": bool(a.get("nsfw")),
            "tags": [_clean_str(t, 24) for t in a.get("tags", [])[:8] if isinstance(t, str)],
            "viewers": int(a.get("viewers", 0)) if isinstance(a.get("viewers"), int) else 0,
            "streamer": _clean_str(a.get("nick"), 32),
            "renditions": [r for r in a.get("rends", [])[:4] if isinstance(r, dict)],
            "started": a.get("started", 0),
            "node": a.get("node"),
            "addrs": [x for x in a.get("addrs", [])[:6] if isinstance(x, str)],
            "live": self.live,
        }


class Directory:
    def __init__(self, host: Host, pubsub: ps.PubSub, dht,
                 is_blocked: Callable[[dict], bool] = lambda d: False):
        self.host = host
        self.pubsub = pubsub
        self.dht = dht
        self.is_blocked = is_blocked
        self.rooms: Dict[str, RoomInfo] = {}
        self.listeners: List[Callable[[], None]] = []
        self._synced: set = set()
        self._task: Optional[asyncio.Task] = None
        pubsub.set_validator(TOPIC, self._validate)
        host.set_handler("dir.sync", self._on_sync)
        host.on_connected.append(self._on_connected)
        dht.validators["room"] = self._validate_record

    def start(self) -> None:
        self.pubsub.subscribe(TOPIC, self._on_message)
        self._task = self.host.spawn(self._expiry_loop())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
        self.pubsub.unsubscribe(TOPIC)

    # ── Validación ───────────────────────────────────────────────────────

    def _parse(self, data: bytes) -> Optional[dict]:
        try:
            ann = json.loads(data.decode("utf-8"))
        except Exception:
            return None
        return ann if isinstance(ann, dict) else None

    def _validate(self, msg: ps.Message) -> str:
        ann = self._parse(msg.data)
        if ann is None or validate_announcement(ann) is not None:
            return ps.REJECT
        if unb64(ann["room"]) != msg.author:
            return ps.REJECT
        current = self.rooms.get(ann["room"])
        if current:
            if ann["seq"] <= current.ann.get("seq", 0):
                return ps.IGNORE
            if ann.get("live", True) and ann["ts"] - current.ann.get("ts", 0) < MIN_INTERVAL * 1000:
                return ps.IGNORE
        if self.is_blocked(ann):
            return ps.IGNORE
        return ps.ACCEPT

    def _validate_record(self, key: bytes, record: dict) -> bool:
        if validate_announcement(record, check_time=False) is not None:
            return False
        return room_record_key(unb64(record["room"])) == key

    # ── Recepción ────────────────────────────────────────────────────────

    def _on_message(self, msg: ps.Message) -> None:
        ann = self._parse(msg.data)
        if ann:
            self._accept(ann)

    def _accept(self, ann: dict) -> bool:
        key = ann["room"]
        current = self.rooms.get(key)
        if current and current.ann.get("seq", 0) >= ann["seq"]:
            return False
        if not ann.get("live", True):
            if self.rooms.pop(key, None) is not None:
                self._notify()
            return True
        # Copia propia: el anuncio está firmado y nadie debe poder alterarlo
        # después (quien lo creó sigue actualizando sus datos)
        ann = json.loads(json.dumps(ann))
        self.rooms[key] = RoomInfo(ann, time.time())
        try:
            node = unb64(ann["node"])
            self.host.peerstore.add_addrs(node, [a for a in ann.get("addrs", []) if isinstance(a, str)])
        except Exception:
            pass
        self._notify()
        return True

    def _notify(self) -> None:
        for cb in list(self.listeners):
            try:
                cb()
            except Exception:
                logger.exception(tr("Error notificando el directorio"))

    def _on_connected(self, conn: Connection) -> None:
        # Al entrar en la red se pide la lista a los primeros vecinos para no
        # esperar 30 s al siguiente latido de cada sala
        if len(self._synced) < 4 and conn.peer_id not in self._synced:
            self._synced.add(conn.peer_id)
            self.host.spawn(self.sync_from(conn))

    async def sync_from(self, conn: Connection) -> int:
        try:
            h, body = await conn.request({"t": "dir.sync"}, timeout=10)
            items = json.loads(body.decode("utf-8")) if body else []
        except Exception:
            return 0
        n = 0
        for ann in items[:1000] if isinstance(items, list) else []:
            if validate_announcement(ann) is None and not self.is_blocked(ann):
                if time.time() * 1000 - ann["ts"] < EXPIRY * 1000 and self._accept(ann):
                    n += 1
        return n

    async def _on_sync(self, conn: Connection, header: dict, payload: bytes):
        items = [r.ann for r in self.rooms.values()][:1000]
        return {"n": len(items)}, json.dumps(items).encode()

    async def _expiry_loop(self) -> None:
        while True:
            await asyncio.sleep(10)
            now = time.time()
            gone = [k for k, r in self.rooms.items() if now - r.seen > EXPIRY]
            for k in gone:
                del self.rooms[k]
            if gone:
                self._notify()

    # ── Consulta ─────────────────────────────────────────────────────────

    def list(self) -> List[dict]:
        out = [r.to_dict() for r in self.rooms.values() if not self.is_blocked(r.ann)]
        out.sort(key=lambda r: -r["viewers"])
        return out

    def get(self, room: bytes) -> Optional[RoomInfo]:
        return self.rooms.get(b64(room))

    async def lookup(self, room: bytes) -> Optional[dict]:
        info = self.get(room)
        if info:
            return info.ann
        rec = await self.dht.get(room_record_key(room))
        if rec and rec.get("live", True):
            self._accept(rec)
        return rec

    # ── Publicación ──────────────────────────────────────────────────────

    async def publish(self, room_key: KeyPair, fields: dict, seq: int,
                      to_dht: bool = False) -> dict:
        loop = asyncio.get_running_loop()
        ann = await loop.run_in_executor(None, build_announcement, room_key, fields, seq)
        self._accept(ann)
        self.pubsub.publish(TOPIC, json.dumps(ann).encode(), room_key)
        if to_dht:
            self.host.spawn(self._put_dht(room_key.public, ann))
        return ann

    async def _put_dht(self, room: bytes, ann: dict) -> None:
        try:
            await self.dht.put(room_record_key(room), ann)
        except Exception as e:
            logger.debug(tr("No se pudo guardar la sala en la DHT: %s"), e)
