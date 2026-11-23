"""
Pubsub al estilo GossipSub.

Por cada tema (``ktv/rooms/1``, ``ktv/chat/<sala>``...) cada nodo mantiene
una malla de D≈6 vecinos suscritos. Un mensaje se reenvía a la malla; además,
en cada latido (1 s) se envían IHAVE con los ids recientes a algunos vecinos
fuera de la malla, que piden con IWANT lo que no tengan. Así llega a todos
con pocos duplicados aunque la malla se rompa.

Cada mensaje va firmado por su autor (la clave de la sala para los anuncios,
la del usuario para el chat). Antes de reenviar se comprueba la firma y el
validador del tema: un mensaje inválido no se propaga y penaliza a quien lo
envió; con demasiados, el nodo queda bloqueado un rato.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import collections
import hashlib
import logging
import random
import secrets
import struct
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Set

from .host import Connection, Host
from .identity import KeyPair, b64, unb64, verify

logger = logging.getLogger(__name__)

D, D_LO, D_HI, D_LAZY = 6, 4, 12, 6
HEARTBEAT = 1.0
SEEN_TTL = 15 * 60
MAX_AGE_MS = 10 * 60 * 1000
MCACHE_HISTORY = 6
MCACHE_GOSSIP = 3
MAX_DATA = 64 * 1024
PENALTY_BAN = 20

ACCEPT, IGNORE, REJECT = "accept", "ignore", "reject"


@dataclass
class Message:
    topic: str
    author: bytes
    seq: int
    ts: int
    data: bytes
    sig: bytes
    received_from: Optional[bytes] = None

    @property
    def mid(self) -> bytes:
        return message_id(self.author, self.seq)

    def signed_bytes(self) -> bytes:
        return signed_bytes(self.topic, self.author, self.seq, self.ts, self.data)

    def header(self) -> dict:
        return {"t": "ps.msg", "topic": self.topic, "from": b64(self.author),
                "seq": self.seq, "ts": self.ts, "sig": b64(self.sig)}


def message_id(author: bytes, seq: int) -> bytes:
    return hashlib.sha256(author + struct.pack(">Q", seq)).digest()[:20]


def signed_bytes(topic: str, author: bytes, seq: int, ts: int, data: bytes) -> bytes:
    return (b"ktv-ps\0" + topic.encode("utf-8") + b"\0" + author
            + struct.pack(">QQ", seq, ts) + hashlib.sha256(data).digest())


Validator = Callable[[Message], str]
Handler = Callable[[Message], None]


class PubSub:
    def __init__(self, host: Host):
        self.host = host
        self.subs: Dict[str, List[Handler]] = {}
        self.peer_topics: Dict[bytes, Set[str]] = {}
        self.mesh: Dict[str, Set[bytes]] = {}
        self.fanout: Dict[str, Set[bytes]] = {}
        self.validators: Dict[str, Validator] = {}
        self.seen: "collections.OrderedDict[bytes, float]" = collections.OrderedDict()
        self.mcache: Dict[bytes, Message] = {}
        self.history: collections.deque = collections.deque([[] for _ in range(MCACHE_HISTORY)],
                                                            maxlen=MCACHE_HISTORY)
        self.penalty: Dict[bytes, float] = {}
        self._task: Optional[asyncio.Task] = None
        host.set_handler("ps.sub", self._on_sub)
        host.set_handler("ps.msg", self._on_msg)
        host.set_handler("ps.graft", self._on_graft)
        host.set_handler("ps.prune", self._on_prune)
        host.set_handler("ps.ihave", self._on_ihave)
        host.set_handler("ps.iwant", self._on_iwant)
        host.on_connected.append(self._on_connected)
        host.on_disconnected.append(self._on_disconnected)

    def start(self) -> None:
        self._task = self.host.spawn(self._heartbeat_loop())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()

    # ── Suscripciones ────────────────────────────────────────────────────

    def set_validator(self, topic_prefix: str, fn: Validator) -> None:
        self.validators[topic_prefix] = fn

    def subscribe(self, topic: str, handler: Handler) -> None:
        first = topic not in self.subs
        self.subs.setdefault(topic, []).append(handler)
        if first:
            self.mesh[topic] = set(self.fanout.pop(topic, set()))
            self._broadcast({"t": "ps.sub", "sub": [topic]})
            for pid in self._topic_peers(topic):
                if len(self.mesh[topic]) >= D:
                    break
                if pid not in self.mesh[topic]:
                    self._graft(topic, pid)

    def unsubscribe(self, topic: str, handler: Optional[Handler] = None) -> None:
        handlers = self.subs.get(topic)
        if handlers is None:
            return
        if handler in handlers:
            handlers.remove(handler)
        if handler is None or not handlers:
            del self.subs[topic]
            for pid in self.mesh.pop(topic, set()):
                conn = self.host.get(pid)
                if conn:
                    conn.send({"t": "ps.prune", "topic": topic})
            self._broadcast({"t": "ps.sub", "unsub": [topic]})

    def topic_peers(self, topic: str) -> List[bytes]:
        return self._topic_peers(topic)

    def _topic_peers(self, topic: str) -> List[bytes]:
        return [pid for pid, topics in self.peer_topics.items()
                if topic in topics and self.host.get(pid)]

    def _broadcast(self, header: dict) -> None:
        for conn in list(self.host.connections.values()):
            conn.send(header)

    def _on_connected(self, conn: Connection) -> None:
        if self.subs:
            conn.send({"t": "ps.sub", "sub": list(self.subs)})

    def _on_disconnected(self, conn: Connection) -> None:
        self.peer_topics.pop(conn.peer_id, None)
        for peers in list(self.mesh.values()) + list(self.fanout.values()):
            peers.discard(conn.peer_id)

    async def _on_sub(self, conn: Connection, header: dict, payload: bytes) -> None:
        topics = self.peer_topics.setdefault(conn.peer_id, set())
        for t in header.get("sub", [])[:200]:
            if isinstance(t, str) and len(t) < 200:
                topics.add(t)
                if t in self.subs and len(self.mesh[t]) < D_LO:
                    self._graft(t, conn.peer_id)
        for t in header.get("unsub", [])[:200]:
            topics.discard(t)
            if t in self.mesh:
                self.mesh[t].discard(conn.peer_id)

    # ── Malla ────────────────────────────────────────────────────────────

    def _graft(self, topic: str, pid: bytes) -> None:
        conn = self.host.get(pid)
        if conn:
            self.mesh.setdefault(topic, set()).add(pid)
            conn.send({"t": "ps.graft", "topic": topic})

    async def _on_graft(self, conn: Connection, header: dict, payload: bytes) -> None:
        topic = header.get("topic")
        if topic in self.subs and len(self.mesh[topic]) < D_HI:
            self.mesh[topic].add(conn.peer_id)
            self.peer_topics.setdefault(conn.peer_id, set()).add(topic)
        else:
            conn.send({"t": "ps.prune", "topic": topic, "px": self._px(topic, conn.peer_id)})

    def _px(self, topic: str, exclude: bytes) -> List[dict]:
        out = []
        for pid in random.sample(self._topic_peers(topic), min(6, len(self._topic_peers(topic)))):
            addrs = self.host.peerstore.addrs(pid)
            if pid != exclude and addrs:
                out.append({"id": b64(pid), "a": addrs[:4]})
        return out

    async def _on_prune(self, conn: Connection, header: dict, payload: bytes) -> None:
        topic = header.get("topic")
        if topic in self.mesh:
            self.mesh[topic].discard(conn.peer_id)
        # Intercambio de vecinos: se guardan para conectar si hacen falta
        for obj in header.get("px", [])[:6]:
            try:
                pid = unb64(obj["id"])
                self.host.peerstore.add_addrs(pid, [a for a in obj.get("a", []) if isinstance(a, str)])
            except Exception:
                continue

    # ── Mensajes ─────────────────────────────────────────────────────────

    def publish(self, topic: str, data: bytes, keypair: KeyPair) -> Message:
        if len(data) > MAX_DATA:
            raise ValueError(tr("mensaje demasiado grande"))
        # Aleatoria: un contador por nodo delataría que dos claves distintas
        # publican desde el mismo equipo (y a qué hora arrancó)
        seq = secrets.randbits(63)
        ts = int(time.time() * 1000)
        sig = keypair.sign(signed_bytes(topic, keypair.public, seq, ts, data))
        msg = Message(topic, keypair.public, seq, ts, data, sig)
        self._mark_seen(msg)
        if topic in self.subs:
            peers = set(self.mesh.get(topic, set()))
        else:
            peers = self.fanout.setdefault(topic, set())
            if len(peers) < D:
                cands = [p for p in self._topic_peers(topic) if p not in peers]
                peers.update(random.sample(cands, min(D - len(peers), len(cands))))
            peers = set(peers)
        # Publicación por inundación: el autor envía a todos los suscritos que conoce
        peers.update(self._topic_peers(topic)[:D_HI])
        self._send_to(peers, msg)
        self._deliver(msg)
        return msg

    def _send_to(self, peers, msg: Message, exclude: Optional[Set[bytes]] = None) -> None:
        header = msg.header()
        for pid in peers:
            if exclude and pid in exclude:
                continue
            conn = self.host.get(pid)
            if conn:
                conn.send(header, msg.data)

    def _mark_seen(self, msg: Message) -> None:
        mid = msg.mid
        self.seen[mid] = time.time() + SEEN_TTL
        self.mcache[mid] = msg
        self.history[-1].append(mid)

    def _deliver(self, msg: Message) -> None:
        for handler in list(self.subs.get(msg.topic, [])):
            try:
                handler(msg)
            except Exception:
                logger.exception(tr("Error en el manejador del tema %s"), msg.topic)

    def _validator_for(self, topic: str) -> Optional[Validator]:
        best = None
        for prefix, fn in self.validators.items():
            if topic.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
                best = (prefix, fn)
        return best[1] if best else None

    def _penalize(self, pid: bytes, amount: float = 1.0) -> None:
        score = self.penalty.get(pid, 0.0) + amount
        self.penalty[pid] = score
        if score >= PENALTY_BAN:
            logger.info(tr("Nodo %s bloqueado por enviar mensajes no válidos"), b64(pid)[:8])
            self.host.peerstore.ban(pid, 600)
            self.penalty.pop(pid, None)
            conn = self.host.get(pid)
            if conn:
                conn.close(tr("mensajes no válidos"))

    async def _on_msg(self, conn: Connection, header: dict, payload: bytes) -> None:
        try:
            msg = Message(str(header["topic"]), unb64(header["from"]), int(header["seq"]),
                          int(header["ts"]), payload, unb64(header["sig"]), conn.peer_id)
        except Exception:
            self._penalize(conn.peer_id)
            return
        self.handle_message(msg)

    def handle_message(self, msg: Message) -> None:
        mid = msg.mid
        if mid in self.seen:
            return
        if msg.topic not in self.subs:
            return
        if len(msg.data) > MAX_DATA or abs(time.time() * 1000 - msg.ts) > MAX_AGE_MS:
            self.seen[mid] = time.time() + SEEN_TTL
            return
        if not verify(msg.author, msg.sig, msg.signed_bytes()):
            if msg.received_from:
                self._penalize(msg.received_from, 2)
            return
        validator = self._validator_for(msg.topic)
        result = validator(msg) if validator else ACCEPT
        if result == REJECT:
            self.seen[mid] = time.time() + SEEN_TTL
            if msg.received_from:
                self._penalize(msg.received_from)
            return
        if result == IGNORE:
            self.seen[mid] = time.time() + SEEN_TTL
            return
        self._mark_seen(msg)
        exclude = {msg.received_from} if msg.received_from else set()
        self._send_to(self.mesh.get(msg.topic, set()), msg, exclude)
        self._deliver(msg)

    async def _on_ihave(self, conn: Connection, header: dict, payload: bytes) -> None:
        if header.get("topic") not in self.subs:
            return
        want = []
        for s in header.get("ids", [])[:500]:
            try:
                mid = unb64(s)
            except Exception:
                continue
            if mid not in self.seen:
                want.append(s)
        if want:
            conn.send({"t": "ps.iwant", "ids": want[:200]})

    async def _on_iwant(self, conn: Connection, header: dict, payload: bytes) -> None:
        for s in header.get("ids", [])[:200]:
            try:
                msg = self.mcache.get(unb64(s))
            except Exception:
                continue
            if msg:
                conn.send(msg.header(), msg.data)

    # ── Latido ───────────────────────────────────────────────────────────

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT)
            try:
                self.heartbeat()
            except Exception:
                logger.exception(tr("Error en el latido de pubsub"))

    def heartbeat(self) -> None:
        for topic in list(self.subs):
            mesh = self.mesh.setdefault(topic, set())
            mesh.intersection_update(p for p in mesh if self.host.get(p))
            peers = self._topic_peers(topic)
            if len(mesh) < D_LO:
                cands = [p for p in peers if p not in mesh]
                for pid in random.sample(cands, min(D - len(mesh), len(cands))):
                    self._graft(topic, pid)
            elif len(mesh) > D_HI:
                for pid in random.sample(sorted(mesh), len(mesh) - D):
                    mesh.discard(pid)
                    conn = self.host.get(pid)
                    if conn:
                        conn.send({"t": "ps.prune", "topic": topic, "px": self._px(topic, pid)})
            # Gossip: IHAVE a vecinos fuera de la malla
            ids = [b64(mid) for window in list(self.history)[-MCACHE_GOSSIP:] for mid in window
                   if mid in self.mcache and self.mcache[mid].topic == topic]
            if ids:
                others = [p for p in peers if p not in mesh]
                for pid in random.sample(others, min(D_LAZY, len(others))):
                    conn = self.host.get(pid)
                    if conn:
                        conn.send({"t": "ps.ihave", "topic": topic, "ids": ids[-500:]})
        # Rotar la caché de mensajes
        expired = self.history[0] if len(self.history) == MCACHE_HISTORY else []
        for mid in expired:
            self.mcache.pop(mid, None)
        self.history.append([])
        now = time.time()
        while self.seen:
            mid, exp = next(iter(self.seen.items()))
            if exp > now:
                break
            self.seen.popitem(last=False)
        for pid in list(self.penalty):
            self.penalty[pid] *= 0.98
            if self.penalty[pid] < 0.1:
                del self.penalty[pid]
