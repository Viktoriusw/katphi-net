"""
Malla P2P de distribución de vídeo (una por sala y calidad).

Diseño híbrido push-pull (al estilo CoolStreaming/PPLive):

- Cada nodo mantiene 4–8 vecinos y les anuncia qué trozos tiene (mapa de
  búfer completo al unirse y cada pocos segundos, y un ``have`` por cada
  trozo nuevo). Los vecinos piden (``sw.req``) lo que les falta, primero lo
  que antes se va a reproducir.
- Cada nodo elige además un "padre de push" más cerca del emisor (menor
  ``dist``), que le envía cada trozo nuevo nada más tenerlo, sin esperar a
  que se lo pida: así la cadena emisor → super-peers → resto añade poca
  latencia por salto. El pull cubre lo que el push no entrega.
- ``dist`` = saltos hasta el emisor. Los super-peers (alcanzables, mucha
  subida, tiempo conectados) tienen prioridad en las plazas del emisor y
  forman el "tronco"; si el emisor está lleno, un super-peer desplaza a un
  nodo normal, que se redirige a otros vecinos.
- Tit-for-tat: cuando la subida está saturada, se atiende primero a los
  hijos de push, a quien más nos ha enviado y a un vecino al azar
  (desbloqueo optimista, para que los recién llegados arranquen). Al resto
  se le contesta "busy" y lo pide a otro vecino.
- Cada trozo se verifica con la clave de la sala antes de guardarlo o
  reenviarlo; quien envía un trozo falso queda bloqueado.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import collections
import logging
import random
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

from katnet.host import Connection, Host, RequestError
from katnet.identity import KeyPair, b64, dht_key, short_id, unb64
from katnet.kademlia import DHT, decode_peer, encode_peer
from katnet.ratelimit import RateMeter
from ..media.validate import MediaRejected, init_video_height, validate_init, validate_piece
from .piece import InitRecord, Piece, swarm_id

logger = logging.getLogger(__name__)

MIN_NBRS, TARGET_NBRS, MAX_NBRS, SUPER_MAX_NBRS = 4, 6, 8, 14
SOURCE_MAX_NBRS = 16
RETAIN_MS = 45_000
FETCH_WINDOW = 40               # trozos por delante del cursor
MAX_INFLIGHT = 4
MAX_TOTAL_INFLIGHT = 24
REQ_TIMEOUT = 6.0
PUSH_GRACE = 0.6
NO_DIST = 255
SEED_LOOKBACK = 6               # sin reproductor: trozos por detrás del borde


def is_super(caps: dict) -> bool:
    return bool(caps.get("sp"))


class Neighbour:
    __slots__ = ("peer_id", "have", "starts", "dist", "caps", "inflight", "rx", "tx",
                 "push_parent", "push_child", "joined", "busy_until", "fails", "edge",
                 "push_free", "n")

    def __init__(self, peer_id: bytes):
        self.peer_id = peer_id
        self.have: Set[int] = set()
        self.starts: Set[int] = set()
        self.dist = NO_DIST
        self.caps: dict = {}
        self.inflight = 0
        self.rx = RateMeter(5)
        self.tx = RateMeter(5)
        self.push_parent = False     # nos envía push
        self.push_child = False      # le enviamos push
        self.joined = time.monotonic()
        self.busy_until = 0.0
        self.fails = 0
        self.edge = -1
        self.push_free = 0
        self.n = 0


class Swarm:
    def __init__(self, service: "SwarmService", room: bytes, rendition: str,
                 source_key: Optional[KeyPair] = None):
        self.service = service
        self.host: Host = service.host
        self.room = room
        self.rendition = rendition
        self.sid = swarm_id(room, rendition)
        self.sidh = self.sid.hex()
        self.tag = "swarm:" + self.sidh[:8]
        self.source_key = source_key
        self.is_source = source_key is not None
        self.store: Dict[int, Piece] = {}
        self.inits: Dict[int, InitRecord] = {}
        self.latest_iv: Optional[int] = None
        self.nbrs: Dict[bytes, Neighbour] = {}
        self.requests: Dict[int, bytes] = {}
        self.have_time: Dict[int, float] = {}
        self.known_starts: Set[int] = set()
        self.edge = -1
        self.dist = 0 if self.is_source else NO_DIST
        self.cursors: Set["Cursor"] = set()
        self.target_start: Optional[int] = None
        self.candidates: Dict[bytes, float] = {}   # peer -> no antes de (monotonic)
        self.source_hint: Optional[Tuple[bytes, List[str]]] = None
        self._waiters: Dict[int, List[asyncio.Future]] = {}
        self._init_waiters: List[asyncio.Future] = []
        self._kick_handle: Optional[asyncio.Handle] = None
        self._tasks: List[asyncio.Task] = []
        self._providing = False
        self._optimistic: Optional[bytes] = None
        self._last_dht_lookup = 0.0
        self.avg_piece_ms = 500.0
        self._recent: collections.deque = collections.deque(maxlen=24)   # (bytes, ms)
        self.stats = {"ok": 0, "bad": 0, "dup": 0, "pushed": 0, "served": 0}
        self.started = time.monotonic()
        self.closed = False
        self.rejected: Optional[str] = None     # el emisor firmó algo que no es vídeo

    # ── Ciclo de vida ────────────────────────────────────────────────────

    def start(self) -> None:
        self._tasks.append(self.host.spawn(self._maintain_loop()))
        self._tasks.append(self.host.spawn(self._schedule_loop()))
        if self.is_source:
            self.host.spawn(self._provide())

    def stop(self) -> None:
        if self.closed:
            return
        self.closed = True
        for t in self._tasks:
            t.cancel()
        for nbr in list(self.nbrs.values()):
            conn = self.host.get(nbr.peer_id)
            if conn:
                conn.send({"t": "sw.leave", "s": self.sidh})
            self._remove(nbr.peer_id)
        if self._providing:
            self.service.dht.stop_providing(dht_key(self.sid))
        for futs in self._waiters.values():
            for f in futs:
                if not f.done():
                    f.set_result(None)
        for f in self._init_waiters:
            if not f.done():
                f.set_result(None)

    # ── Información para la UI ───────────────────────────────────────────

    def info(self) -> dict:
        ahead = None
        cursors = [c.pn for c in self.cursors if c.pn is not None]
        if cursors:
            ahead = max(0, self.edge - min(cursors) + 1)
        parent = next((n for n in self.nbrs.values() if n.push_parent), None)
        return {
            "rendition": self.rendition, "source": self.is_source, "dist": self.dist,
            "neighbours": len(self.nbrs), "edge": self.edge, "buffer_pieces": ahead,
            "push_parent": short_id(parent.peer_id) if parent else None,
            "push_children": sum(1 for n in self.nbrs.values() if n.push_child),
            "super_peer": self.service.is_super_peer(self.bitrate_kbps()),
            "bitrate_kbps": round(self.bitrate_kbps()),
            "rx_kbps": round(sum(n.rx.rate for n in self.nbrs.values()) * 8 / 1000),
            "tx_kbps": round(sum(n.tx.rate for n in self.nbrs.values()) * 8 / 1000),
            **self.stats,
        }

    def bitrate_kbps(self) -> float:
        """Bitrate del vídeo según los últimos trozos (tamaño / duración)."""
        if len(self._recent) < 2:
            return 0.0
        size = sum(b for b, _ in self._recent)
        dur = sum(d for _, d in self._recent)
        return size * 8 / dur if dur > 0 else 0.0

    # ── Capacidad ────────────────────────────────────────────────────────

    def push_slots(self) -> int:
        up = self.service.upload_kbps
        br = self.bitrate_kbps() or 3000
        if up <= 0:
            return 8 if self.is_source else 4
        slots = int(up * 0.7 / br)
        if self.is_source:
            return max(1, min(8, slots))
        return max(0, min(6, slots))

    def max_nbrs(self) -> int:
        if self.is_source:
            return max(3, min(SOURCE_MAX_NBRS, self.push_slots() * 2))
        return SUPER_MAX_NBRS if self.service.is_super_peer(self.bitrate_kbps()) else MAX_NBRS

    def push_free(self) -> int:
        return max(0, self.push_slots() - sum(1 for n in self.nbrs.values() if n.push_child))

    def my_caps(self) -> dict:
        return {"sp": self.service.is_super_peer(self.bitrate_kbps()),
                "up": self.service.upload_kbps,
                "reach": bool(self.host.reachable)}

    # ── Mapas de búfer ───────────────────────────────────────────────────

    def map_obj(self) -> dict:
        if not self.store:
            return {"base": 0, "bits": "", "st": [], "edge": self.edge}
        base = min(self.store)
        top = max(self.store)
        bits = bytearray((top - base) // 8 + 1)
        for pn in self.store:
            i = pn - base
            bits[i >> 3] |= 0x80 >> (i & 7)
        starts = sorted(pn for pn, p in self.store.items() if p.info.segment_start)[-20:]
        return {"base": base, "bits": b64(bytes(bits)), "st": starts, "edge": self.edge}

    def _apply_map(self, nbr: Neighbour, m: dict) -> None:
        try:
            base = int(m.get("base", 0))
            bits = unb64(m.get("bits", "")) if m.get("bits") else b""
        except Exception:
            return
        have = set()
        for i in range(min(len(bits) * 8, 4096)):
            if bits[i >> 3] & (0x80 >> (i & 7)):
                have.add(base + i)
        nbr.have = have
        starts = {int(x) for x in m.get("st", [])[:40] if isinstance(x, int)}
        nbr.starts = starts
        self.known_starts |= starts
        edge = max(have) if have else int(m.get("edge", -1))
        nbr.edge = max(nbr.edge, edge)
        now = time.monotonic()
        for pn in have:
            self.have_time.setdefault(pn, now)
        self._update_edge(nbr.edge)
        self.kick()

    def _update_edge(self, pn: int) -> None:
        if pn > self.edge:
            self.edge = pn

    def _send_map(self, peer_id: bytes) -> None:
        conn = self.host.get(peer_id)
        if conn:
            conn.send({"t": "sw.map", "s": self.sidh, **self.map_obj()})

    # ── Vecinos ──────────────────────────────────────────────────────────

    def _add(self, conn: Connection, dist: int, caps: dict) -> Neighbour:
        nbr = self.nbrs.get(conn.peer_id)
        if nbr is None:
            nbr = self.nbrs[conn.peer_id] = Neighbour(conn.peer_id)
            logger.debug(tr("[%s] vecino %s (dist %s)"), self.sidh[:6], conn.short, dist)
        nbr.dist = dist if isinstance(dist, int) else NO_DIST
        nbr.caps = caps if isinstance(caps, dict) else {}
        conn.tags.add(self.tag)
        self.candidates.pop(conn.peer_id, None)
        return nbr

    def _remove(self, peer_id: bytes) -> None:
        nbr = self.nbrs.pop(peer_id, None)
        if nbr is None:
            return
        conn = self.host.get(peer_id)
        if conn:
            conn.tags.discard(self.tag)
        self._recompute_dist()

    def on_disconnected(self, peer_id: bytes) -> None:
        if peer_id in self.nbrs:
            self._remove(peer_id)
            self.candidates[peer_id] = time.monotonic() + 30

    def pex_list(self, exclude: Optional[bytes] = None, n: int = 8) -> List[dict]:
        out = []
        nbrs = sorted(self.nbrs.values(), key=lambda x: (x.dist, -int(is_super(x.caps))))
        for nbr in nbrs:
            if nbr.peer_id == exclude:
                continue
            addrs = self.host.peerstore.addrs(nbr.peer_id)
            if addrs:
                d = encode_peer(nbr.peer_id, addrs)
                d["d"] = nbr.dist
                out.append(d)
            if len(out) >= n:
                break
        return out

    def add_candidates(self, peers: List[dict]) -> None:
        for obj in peers[:20]:
            dec = decode_peer(obj)
            if not dec or dec[0] == self.host.peer_id:
                continue
            pid, addrs = dec
            self.host.peerstore.add_addrs(pid, addrs)
            if pid not in self.nbrs:
                self.candidates.setdefault(pid, 0.0)

    async def handle_join(self, conn: Connection, h: dict):
        pid = conn.peer_id
        caps = h.get("cap") if isinstance(h.get("cap"), dict) else {}
        if pid not in self.nbrs and len(self.nbrs) >= self.max_nbrs():
            victim = None
            if self.is_source and is_super(caps):
                normal = [n for n in self.nbrs.values() if not is_super(n.caps)]
                if normal:
                    victim = min(normal, key=lambda n: n.rx.rate + n.tx.rate * 0.1)
            if victim is None:
                return {"ok": False, "busy": True, "alt": self.pex_list(exclude=pid)}
            vconn = self.host.get(victim.peer_id)
            if vconn:
                vconn.send({"t": "sw.leave", "s": self.sidh, "alt": self.pex_list(exclude=victim.peer_id)})
            self._remove(victim.peer_id)
            logger.info("[%s] super-peer %s sustituye a %s", self.sidh[:6], conn.short,
                        short_id(victim.peer_id))
        self._add(conn, int(h.get("dist", NO_DIST)), caps)
        asyncio.get_running_loop().call_soon(self._send_map, pid)
        return {"ok": True, "dist": self.dist, "map": self.map_obj(), "iv": self.latest_iv,
                "cap": self.my_caps(), "pf": self.push_free()}

    async def join(self, peer_id: bytes) -> bool:
        if peer_id in self.nbrs or peer_id == self.host.peer_id:
            return peer_id in self.nbrs
        try:
            conn = await self.host.connect(peer_id)
            h, _ = await conn.request({"t": "sw.join", "s": self.sidh, "room": b64(self.room),
                                       "r": self.rendition, "dist": self.dist,
                                       "cap": self.my_caps()},
                                      timeout=10 * self.host.timeout_scale)
        except Exception as e:
            logger.debug(tr("[%s] no se pudo unir con %s: %s"), self.sidh[:6], short_id(peer_id), e)
            self.candidates[peer_id] = time.monotonic() + 30
            return False
        if self.closed:
            return False
        if not h.get("ok"):
            self.add_candidates(h.get("alt", []))
            self.candidates[peer_id] = time.monotonic() + 20
            return False
        nbr = self._add(conn, int(h.get("dist", NO_DIST)), h.get("cap", {}))
        nbr.push_free = int(h.get("pf", 0) or 0)
        if isinstance(h.get("map"), dict):
            self._apply_map(nbr, h["map"])
        self._recompute_dist()
        self._send_map(peer_id)
        iv = h.get("iv")
        if isinstance(iv, int) and iv not in self.inits:
            self.host.spawn(self._fetch_init(iv, nbr))
        return True

    def handle_leave(self, conn: Connection, h: dict) -> None:
        self.add_candidates(h.get("alt", []))
        if conn.peer_id in self.nbrs:
            self._remove(conn.peer_id)
            self.candidates[conn.peer_id] = time.monotonic() + 60

    def handle_stat(self, conn: Connection, h: dict) -> None:
        nbr = self.nbrs.get(conn.peer_id)
        if nbr is None:
            return
        try:
            nbr.dist = int(h.get("dist", NO_DIST))
            nbr.push_free = int(h.get("pf", 0))
            nbr.n = int(h.get("n", 0))
        except (TypeError, ValueError):
            return
        if isinstance(h.get("cap"), dict):
            nbr.caps = h["cap"]
        self._recompute_dist()

    def _recompute_dist(self) -> None:
        if self.is_source:
            return
        best = min((n.dist for n in self.nbrs.values()), default=NO_DIST)
        new = min(NO_DIST, best + 1)
        if new != self.dist:
            self.dist = new
            self._broadcast_stat()

    def _broadcast_stat(self) -> None:
        msg = {"t": "sw.stat", "s": self.sidh, "dist": self.dist, "pf": self.push_free(),
               "n": len(self.nbrs), "cap": self.my_caps()}
        for pid in list(self.nbrs):
            conn = self.host.get(pid)
            if conn:
                conn.send(msg)

    # ── Push ─────────────────────────────────────────────────────────────

    async def handle_push(self, conn: Connection, h: dict):
        nbr = self.nbrs.get(conn.peer_id)
        if nbr is None:
            return {"ok": False}
        if not h.get("on"):
            nbr.push_child = False
            return {"ok": True}
        if nbr.push_child or self.push_free() > 0:
            nbr.push_child = True
            return {"ok": True}
        return {"ok": False}

    def handle_unpush(self, conn: Connection, h: dict) -> None:
        nbr = self.nbrs.get(conn.peer_id)
        if nbr is not None:
            nbr.push_parent = False
            nbr.push_free = 0

    def _shed_push_children(self) -> None:
        """Si la subida ya no da para tantos hijos de push, soltar los peores."""
        children = [n for n in self.nbrs.values() if n.push_child]
        excess = len(children) - self.push_slots()
        if excess <= 0:
            return
        children.sort(key=lambda n: (int(is_super(n.caps)), n.rx.rate))
        for nbr in children[:excess]:
            nbr.push_child = False
            conn = self.host.get(nbr.peer_id)
            if conn:
                conn.send({"t": "sw.unpush", "s": self.sidh})

    async def _choose_push_parent(self) -> None:
        current = next((n for n in self.nbrs.values() if n.push_parent), None)
        if current and current.dist < self.dist and self.host.get(current.peer_id):
            return
        cands = [n for n in self.nbrs.values()
                 if n.dist < self.dist and n.push_free > 0 and not n.push_child]
        if not cands:
            if current and current.dist >= NO_DIST:
                await self._set_push(current, False)
            return
        cands.sort(key=lambda n: (n.dist, -int(is_super(n.caps)), -n.rx.rate))
        for cand in cands[:2]:
            if await self._set_push(cand, True):
                if current and current is not cand:
                    await self._set_push(current, False)
                return

    async def _set_push(self, nbr: Neighbour, on: bool) -> bool:
        conn = self.host.get(nbr.peer_id)
        if conn is None:
            return False
        try:
            h, _ = await conn.request({"t": "sw.push", "s": self.sidh, "on": on},
                                         timeout=8 * self.host.timeout_scale)
        except Exception:
            return False
        ok = bool(h.get("ok"))
        if on:
            nbr.push_parent = ok
            if not ok:
                nbr.push_free = 0
        else:
            nbr.push_parent = False
        return ok

    def _push(self, piece: Piece, exclude: Optional[bytes]) -> None:
        budget = max(512 * 1024, (self.bitrate_kbps() or 3000) * 1000 / 8 * 2)
        header = None
        for nbr in self.nbrs.values():
            if not nbr.push_child or nbr.peer_id == exclude or piece.pn in nbr.have:
                continue
            conn = self.host.get(nbr.peer_id)
            if conn is None or conn.bulk_bytes > budget:
                continue
            if header is None:
                header = {"t": "sw.piece", "s": self.sidh, **piece.header()}
            conn.send(header, piece.data, bulk=True)
            nbr.have.add(piece.pn)
            nbr.tx.add(len(piece.data))
            self.stats["pushed"] += 1

    # ── Recepción y almacenamiento de trozos ─────────────────────────────

    def set_init(self, record: InitRecord) -> None:
        """Emisor: init nuevo (ya firmado)."""
        self._store_init(record)

    def _store_init(self, record: InitRecord) -> None:
        self.inits[record.iv] = record
        if self.latest_iv is None or record.iv > self.latest_iv:
            self.latest_iv = record.iv
        for iv in sorted(self.inits)[:-3]:
            del self.inits[iv]
        waiters, self._init_waiters = self._init_waiters, []
        for f in waiters:
            if not f.done():
                f.set_result(record)

    def add_local_piece(self, piece: Piece) -> None:
        """Emisor: trozo recién salido del segmentador (ya firmado)."""
        self._store(piece, None)

    def _store(self, piece: Piece, sender: Optional[Neighbour]) -> None:
        pn = piece.pn
        self.store[pn] = piece
        self._recent.append((len(piece.data), max(1, piece.info.dur)))
        self.avg_piece_ms = self.avg_piece_ms * 0.9 + max(50, piece.info.dur) * 0.1
        if piece.info.segment_start:
            self.known_starts.add(pn)
        self._update_edge(pn)
        self.have_time.setdefault(pn, time.monotonic())
        self._prune()
        for f in self._waiters.pop(pn, []):
            if not f.done():
                f.set_result(piece)
        # Primero push (trozo entero) a los hijos; al resto, solo el aviso
        self._push(piece, sender.peer_id if sender else None)
        st = 1 if piece.info.segment_start else 0
        have = {"t": "sw.have", "s": self.sidh, "pn": pn, "st": st}
        for nbr in self.nbrs.values():
            if nbr is sender or pn in nbr.have:
                continue
            conn = self.host.get(nbr.peer_id)
            if conn:
                conn.send(have)
        if piece.info.iv not in self.inits and sender is not None:
            self.host.spawn(self._fetch_init(piece.info.iv, sender))
        if not self._providing and not self.is_source and len(self.store) >= 4:
            self.host.spawn(self._provide())

    def _reject_media(self, reason: str) -> None:
        """Datos con firma válida del emisor que no son vídeo: la sala es
        maliciosa (el vecino que los trae puede ser inocente, así que no se le
        penaliza). No se guardan, no se reenvían y no llegan al reproductor."""
        self.stats["bad"] += 1
        if self.rejected is not None:
            return
        self.rejected = reason
        logger.warning(tr("[%s] sala rechazada: datos que no son vídeo (%s)"), self.sidh[:6], reason)
        callback = self.service.on_media_rejected
        if callback is not None:
            callback(self, reason)

    def _hd_ok(self, init_data: bytes) -> bool:
        """Por encima de 720p, la sala tiene que llevar su ticket de Katphi Net Plus
        en el anuncio. Si aún no se conoce el anuncio, se deja pasar."""
        from katnet.plus import FREE_MAX_BROADCAST_HEIGHT
        check = self.service.hd_allowed
        if check is None or init_video_height(init_data) <= FREE_MAX_BROADCAST_HEIGHT:
            return True
        if check(self.room) is False:
            from ..service import PLUS_HD_REASON
            self.stats["bad"] += 1
            if self.rejected is None:
                self.rejected = PLUS_HD_REASON
                logger.info(tr("[%s] sala rechazada: %s"), self.sidh[:6], PLUS_HD_REASON)
                if self.service.on_media_rejected is not None:
                    self.service.on_media_rejected(self, PLUS_HD_REASON)
            return False
        return True

    def _receive(self, piece: Piece, sender: Neighbour) -> None:
        if self.rejected is not None:
            return
        pn = piece.pn
        if pn in self.store:
            self.stats["dup"] += 1
            return
        if self.store and pn < max(self.store) - self._retain_count() * 2:
            return
        if not piece.verify(self.room, self.sid):
            self.stats["bad"] += 1
            logger.warning(tr("[%s] trozo con firma no válida de %s: bloqueado"),
                           self.sidh[:6], short_id(sender.peer_id))
            self.host.peerstore.ban(sender.peer_id, 3600)
            conn = self.host.get(sender.peer_id)
            if conn:
                conn.close(tr("trozo con firma no válida"))
            return
        try:
            validate_piece(piece.data)
        except MediaRejected as e:
            self._reject_media(str(e))
            return
        sender.rx.add(len(piece.data))
        sender.have.add(pn)
        self.stats["ok"] += 1
        self._store(piece, sender)
        self.kick()

    def _retain_count(self) -> int:
        return max(40, int(RETAIN_MS / max(100.0, self.avg_piece_ms)))

    def _prune(self) -> None:
        keep = self._retain_count()
        if len(self.store) <= keep + 10:
            return
        floor = max(self.store) - keep
        oldest_cursor = min((c.pn for c in self.cursors if c.pn is not None), default=None)
        if oldest_cursor is not None:
            floor = min(floor, oldest_cursor - 2)
        for pn in [p for p in self.store if p < floor]:
            del self.store[pn]
        for pn in [p for p in self.have_time if p < floor]:
            del self.have_time[pn]
        self.known_starts = {s for s in self.known_starts if s >= floor - keep}
        for nbr in self.nbrs.values():
            if len(nbr.have) > keep * 3:
                nbr.have = {p for p in nbr.have if p >= floor}

    def handle_have(self, conn: Connection, h: dict) -> None:
        nbr = self.nbrs.get(conn.peer_id)
        if nbr is None:
            return
        try:
            pn = int(h["pn"])
        except (KeyError, TypeError, ValueError):
            return
        nbr.have.add(pn)
        if h.get("st"):
            nbr.starts.add(pn)
            self.known_starts.add(pn)
        nbr.edge = max(nbr.edge, pn)
        self.have_time.setdefault(pn, time.monotonic())
        self._update_edge(pn)
        self.kick()

    def handle_map(self, conn: Connection, h: dict) -> None:
        nbr = self.nbrs.get(conn.peer_id)
        if nbr is not None:
            self._apply_map(nbr, h)

    def handle_pushed_piece(self, conn: Connection, h: dict, data: bytes) -> None:
        nbr = self.nbrs.get(conn.peer_id)
        if nbr is None:
            return
        try:
            piece = Piece.from_header(h, data)
        except Exception:
            return
        self._receive(piece, nbr)

    async def handle_request(self, conn: Connection, h: dict):
        piece = self.store.get(int(h.get("pn", -1)))
        if piece is None:
            raise RequestError("missing")
        nbr = self.nbrs.get(conn.peer_id)
        if nbr is None:
            raise RequestError("not a neighbour")
        if self.service.overloaded() and not self._priority(nbr):
            raise RequestError("busy")
        nbr.tx.add(len(piece.data))
        nbr.have.add(piece.pn)
        self.stats["served"] += 1
        return {"s": self.sidh, **piece.header()}, piece.data

    def _priority(self, nbr: Neighbour) -> bool:
        """Tit-for-tat: con la subida saturada solo se atiende a los mejores."""
        if nbr.push_child or nbr.peer_id == self._optimistic:
            return True
        ranked = sorted(self.nbrs.values(), key=lambda n: n.rx.rate, reverse=True)
        top = {n.peer_id for n in ranked[:3] if n.rx.rate > 1000}
        return nbr.peer_id in top

    async def handle_init_request(self, conn: Connection, h: dict):
        iv = h.get("iv")
        rec = self.inits.get(iv) if isinstance(iv, int) else None
        if rec is None and self.latest_iv is not None:
            rec = self.inits.get(self.latest_iv)
        if rec is None:
            raise RequestError("missing")
        return rec.header(), rec.data

    async def _fetch_init(self, iv: int, nbr: Neighbour) -> None:
        if iv in self.inits:
            return
        conn = self.host.get(nbr.peer_id)
        if conn is None:
            return
        try:
            h, data = await conn.request({"t": "sw.init", "s": self.sidh, "iv": iv},
                                         timeout=10 * self.host.timeout_scale)
            rec = InitRecord.from_header(h, data)
        except Exception as e:
            logger.debug(tr("[%s] init no disponible en %s: %s"), self.sidh[:6], conn.short, e)
            return
        if not rec.verify(self.room, self.sid):
            logger.warning(tr("[%s] init con firma no válida de %s"), self.sidh[:6], conn.short)
            self.host.peerstore.ban(nbr.peer_id, 3600)
            conn.close(tr("init con firma no válida"))
            return
        try:
            validate_init(rec.data, rec.codecs)
        except MediaRejected as e:
            self._reject_media(str(e))
            return
        if not self._hd_ok(rec.data):
            return
        self._store_init(rec)

    # ── Planificador de peticiones ───────────────────────────────────────

    def kick(self) -> None:
        if self._kick_handle is None and not self.closed and not self.is_source:
            self._kick_handle = asyncio.get_running_loop().call_soon(self._schedule)

    def playhead(self) -> Optional[int]:
        cursors = [c.pn for c in self.cursors if c.pn is not None]
        if cursors:
            return min(cursors)
        if self.target_start is not None:
            return self.target_start
        if self.edge >= 0 and not self.cursors:
            return max(0, self.edge - SEED_LOOKBACK)     # modo semilla
        return None

    def choose_start(self) -> Optional[int]:
        """Último inicio de segmento conocido: menor latencia posible."""
        starts = [s for s in self.known_starts if s <= self.edge]
        if not starts:
            return None
        best = max(starts)
        # Si ese segmento acaba de empezar y casi nadie lo tiene, el anterior
        # arranca antes y con más margen
        older = [s for s in starts if s < best]
        if older and best not in self.store and sum(
                1 for n in self.nbrs.values() if best in n.have) == 0:
            best = max(older)
        return best

    def _schedule(self) -> None:
        self._kick_handle = None
        if self.closed or self.is_source or not self.nbrs:
            return
        start = self.playhead()
        if start is None:
            return
        now = time.monotonic()
        total = len(self.requests)
        parent = next((n for n in self.nbrs.values() if n.push_parent), None)
        lo = max(start, self.edge - FETCH_WINDOW * 2)
        hi = min(self.edge, start + FETCH_WINDOW)
        for pn in range(lo, hi + 1):
            if total >= MAX_TOTAL_INFLIGHT:
                break
            if pn in self.store or pn in self.requests:
                continue
            holders = [n for n in self.nbrs.values()
                       if pn in n.have and n.inflight < MAX_INFLIGHT and n.busy_until <= now]
            if not holders:
                continue
            if (parent is not None and pn in parent.have
                    and now - self.have_time.get(pn, now) < PUSH_GRACE * self.host.timeout_scale):
                continue    # está llegando por push
            best = min(holders, key=lambda n: (n.inflight, n.fails, -n.rx.rate, n.dist,
                                               random.random()))
            self.requests[pn] = best.peer_id
            best.inflight += 1
            total += 1
            self.host.spawn(self._fetch(pn, best))

    async def _fetch(self, pn: int, nbr: Neighbour) -> None:
        try:
            conn = self.host.get(nbr.peer_id)
            if conn is None:
                return
            h, data = await conn.request({"t": "sw.req", "s": self.sidh, "pn": pn},
                                         timeout=REQ_TIMEOUT * self.host.timeout_scale)
            piece = Piece.from_header(h, data)
            if piece.pn != pn:
                raise RequestError(tr("trozo equivocado"))
            nbr.fails = max(0, nbr.fails - 1)
            self._receive(piece, nbr)
        except RequestError as e:
            msg = str(e)
            if msg == "busy":
                nbr.busy_until = time.monotonic() + 1.0
            elif msg == "missing":
                nbr.have.discard(pn)
            else:
                nbr.fails += 1
                nbr.busy_until = time.monotonic() + 2.0
        except Exception as e:
            nbr.fails += 1
            logger.debug(tr("[%s] petición %s fallida: %s"), self.sidh[:6], pn, e)
        finally:
            nbr.inflight = max(0, nbr.inflight - 1)
            if self.requests.get(pn) == nbr.peer_id:
                del self.requests[pn]
            self.kick()

    async def _schedule_loop(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            self._schedule()

    # ── Mantenimiento de vecinos ─────────────────────────────────────────

    async def _provide(self) -> None:
        self._providing = True
        try:
            await self.service.dht.provide(dht_key(self.sid))
        except Exception as e:
            logger.debug(tr("[%s] no se pudo anunciar en la DHT: %s"), self.sidh[:6], e)

    async def _find_candidates(self) -> None:
        self._last_dht_lookup = time.monotonic()
        if self.source_hint:
            pid, addrs = self.source_hint
            self.host.peerstore.add_addrs(pid, addrs)
            self.candidates.setdefault(pid, 0.0)
        try:
            provs = await self.service.dht.find_providers(dht_key(self.sid), want=20)
        except Exception:
            provs = []
        for pid, addrs in provs:
            if pid not in self.nbrs and pid != self.host.peer_id:
                self.candidates.setdefault(pid, 0.0)

    async def _maintain_loop(self) -> None:
        tick = 0
        while True:
            try:
                await self._maintain(tick)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(tr("[%s] error manteniendo la malla"), self.sidh[:6])
            tick += 1
            await asyncio.sleep(2 if len(self.nbrs) >= MIN_NBRS else 1)

    async def _maintain(self, tick: int) -> None:
        now = time.monotonic()
        for pid in [p for p in self.nbrs if self.host.get(p) is None]:
            self._remove(pid)
        self._shed_push_children()
        if self.is_source:
            if tick % 2 == 0:
                self._broadcast_stat()
            if tick % 5 == 0:
                self._rotate_optimistic()
            return
        self._recompute_dist()
        # Buscar vecinos si faltan
        if len(self.nbrs) < MIN_NBRS or (self.dist >= NO_DIST and tick % 3 == 0):
            if (not self.candidates or now - self._last_dht_lookup > 30) and \
                    now - self._last_dht_lookup > 5:
                await self._find_candidates()
            ready = [p for p, t in self.candidates.items() if t <= now and p not in self.nbrs]
            if self.source_hint and self.source_hint[0] in ready and self.dist >= NO_DIST:
                ready.remove(self.source_hint[0])
                ready.insert(0, self.source_hint[0])
            else:
                random.shuffle(ready)
            want = max(1, TARGET_NBRS - len(self.nbrs))
            if ready:
                await asyncio.gather(*(self.join(p) for p in ready[:min(3, want)]))
        elif len(self.nbrs) > self.max_nbrs():
            worst = min((n for n in self.nbrs.values() if not n.push_child and not n.push_parent),
                        key=lambda n: (n.rx.rate - n.dist * 100), default=None)
            if worst:
                conn = self.host.get(worst.peer_id)
                if conn:
                    conn.send({"t": "sw.leave", "s": self.sidh, "alt": self.pex_list(worst.peer_id)})
                self._remove(worst.peer_id)
        await self._choose_push_parent()
        if tick % 2 == 0:
            self._broadcast_stat()
        if tick % 5 == 0:
            for pid in list(self.nbrs):
                self._send_map(pid)
            self._rotate_optimistic()
            # Intercambio de vecinos (PEX)
            pex = self.pex_list(n=6)
            for pid in list(self.nbrs):
                conn = self.host.get(pid)
                if conn:
                    conn.send({"t": "sw.pex", "s": self.sidh,
                               "peers": [p for p in pex if p["id"] != b64(pid)]})

    def _rotate_optimistic(self) -> None:
        pool = [n.peer_id for n in self.nbrs.values() if not n.push_child]
        self._optimistic = random.choice(pool) if pool else None

    # ── Espera de trozos (reproductor local) ─────────────────────────────

    async def wait_piece(self, pn: int, timeout: float) -> Optional[Piece]:
        piece = self.store.get(pn)
        if piece is not None:
            return piece
        fut = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(pn, []).append(fut)
        self.kick()
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            lst = self._waiters.get(pn)
            if lst and fut in lst:
                lst.remove(fut)
                if not lst:
                    del self._waiters[pn]

    async def wait_init(self, iv: Optional[int], timeout: float) -> Optional[InitRecord]:
        deadline = time.monotonic() + timeout
        while True:
            if iv is None and self.latest_iv is not None:
                return self.inits[self.latest_iv]
            if iv is not None and iv in self.inits:
                return self.inits[iv]
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.closed:
                return None
            if iv is not None:
                for nbr in list(self.nbrs.values()):
                    self.host.spawn(self._fetch_init(iv, nbr))
                    break
            fut = asyncio.get_running_loop().create_future()
            self._init_waiters.append(fut)
            try:
                await asyncio.wait_for(fut, min(remaining, 2.0))
            except asyncio.TimeoutError:
                pass

    def next_start_after(self, pn: int) -> Optional[int]:
        later = [s for s in self.known_starts if s > pn]
        return min(later) if later else None


class Cursor:
    """Posición de reproducción de un reproductor local en una malla."""

    def __init__(self, swarm: Swarm):
        self.swarm = swarm
        self.pn: Optional[int] = None
        swarm.cursors.add(self)

    def close(self) -> None:
        self.swarm.cursors.discard(self)


class SwarmService:
    """Registra los manejadores ``sw.*`` y reparte cada mensaje a su malla."""

    def __init__(self, host: Host, dht: DHT, upload_kbps: float = 0,
                 super_peer_mode: str = "auto"):
        self.host = host
        self.dht = dht
        self.upload_kbps = upload_kbps
        self.super_peer_mode = super_peer_mode      # auto | on | off
        self.swarms: Dict[str, Swarm] = {}
        self.on_media_rejected: Optional[Callable[[Swarm, str], None]] = None
        # ¿Puede la sala emitir por encima de 720p? (TVFeature.room_hd_allowed)
        self.hd_allowed: Optional[Callable[[bytes], Optional[bool]]] = None
        for t, fn in (("sw.join", self._on_join), ("sw.req", self._on_req),
                      ("sw.init", self._on_init), ("sw.push", self._on_push)):
            host.set_handler(t, fn)
        for t, fn in (("sw.have", self._on_have), ("sw.map", self._on_map),
                      ("sw.leave", self._on_leave), ("sw.stat", self._on_stat),
                      ("sw.piece", self._on_piece), ("sw.pex", self._on_pex),
                      ("sw.unpush", self._on_unpush)):
            host.set_handler(t, fn)
        host.on_disconnected.append(self._on_disconnected)

    def is_super_peer(self, bitrate_kbps: float = 0) -> bool:
        if self.super_peer_mode == "off":
            return False
        if self.super_peer_mode == "on":
            return True
        if not self.host.reachable:
            return False
        if time.time() - self.host.started < 120:
            return False
        br = bitrate_kbps or 3000
        return self.upload_kbps <= 0 or self.upload_kbps >= br * 2

    def overloaded(self) -> bool:
        pending = sum(c.bulk_bytes for c in self.host.connections.values())
        rate = self.host.upload.rate
        budget = rate * 1.5 if rate > 0 else 8 * 1024 * 1024
        return pending > max(budget, 256 * 1024)

    def open(self, room: bytes, rendition: str, source_key: Optional[KeyPair] = None) -> Swarm:
        sid = swarm_id(room, rendition).hex()
        sw = self.swarms.get(sid)
        if sw is None or sw.closed:
            sw = Swarm(self, room, rendition, source_key)
            self.swarms[sid] = sw
            sw.start()
        return sw

    def close(self, swarm: Swarm) -> None:
        swarm.stop()
        if self.swarms.get(swarm.sidh) is swarm:
            del self.swarms[swarm.sidh]

    def _swarm(self, h: dict) -> Optional[Swarm]:
        sw = self.swarms.get(h.get("s", ""))
        return sw if sw and not sw.closed else None

    def _on_disconnected(self, conn: Connection) -> None:
        for sw in list(self.swarms.values()):
            sw.on_disconnected(conn.peer_id)

    async def _on_join(self, conn, h, p):
        sw = self._swarm(h)
        if sw is None:
            raise RequestError(tr("no participo en esa sala"))
        return await sw.handle_join(conn, h)

    async def _on_req(self, conn, h, p):
        sw = self._swarm(h)
        if sw is None:
            raise RequestError("missing")
        return await sw.handle_request(conn, h)

    async def _on_init(self, conn, h, p):
        sw = self._swarm(h)
        if sw is None:
            raise RequestError("missing")
        return await sw.handle_init_request(conn, h)

    async def _on_push(self, conn, h, p):
        sw = self._swarm(h)
        if sw is None:
            return {"ok": False}
        return await sw.handle_push(conn, h)

    async def _on_have(self, conn, h, p):
        sw = self._swarm(h)
        if sw:
            sw.handle_have(conn, h)

    async def _on_map(self, conn, h, p):
        sw = self._swarm(h)
        if sw:
            sw.handle_map(conn, h)

    async def _on_leave(self, conn, h, p):
        sw = self._swarm(h)
        if sw:
            sw.handle_leave(conn, h)

    async def _on_stat(self, conn, h, p):
        sw = self._swarm(h)
        if sw:
            sw.handle_stat(conn, h)

    async def _on_piece(self, conn, h, p):
        sw = self._swarm(h)
        if sw:
            sw.handle_pushed_piece(conn, h, p)

    async def _on_unpush(self, conn, h, p):
        sw = self._swarm(h)
        if sw:
            sw.handle_unpush(conn, h)

    async def _on_pex(self, conn, h, p):
        sw = self._swarm(h)
        if sw and isinstance(h.get("peers"), list):
            sw.add_candidates(h["peers"])
