"""
Katphi TV: salas en directo sobre el nodo común de Katphi Net.

Une tres redes lógicas sobre el mismo host P2P:

- Descubrimiento de salas: Directory (GossipSub ``ktv/rooms/1`` + DHT).
- Distribución del vídeo: SwarmService (una malla por sala y calidad).
- Chat de sala: RoomChat (un tema GossipSub por sala).

Y la parte local: servidor RTMP para OBS, segmentador CMAF firmado,
transcodificación opcional y servidor HTTP para el reproductor.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from katnet.feature import Feature
from katnet.identity import KeyPair, b32, b64, parse_key, short_id, unb64, write_secret
from katnet.plus import FREE_MAX_BROADCAST_HEIGHT, NAME as PLUS_NAME, WHERE as PLUS_WHERE
from katnet.plus_ticket import ticket_valid

from .blocklist import Blocklist
from .directory import CATEGORIES, Directory
from .httpserver import HttpServer
from .media.rtmp import RtmpServer
from .media.segmenter import InitInfo, PieceInfo, Segmenter
from .media.transcoder import Transcoder, ffmpeg_path
from .roomchat import Chat
from .stream.piece import InitRecord, Piece
from .stream.swarm import Swarm, SwarmService

logger = logging.getLogger(__name__)

PLUS_HD_REASON = tr("emisión por encima de 720p sin Katphi Net Plus")

OBS_RECONNECT_GRACE = 20
ANNOUNCE_INTERVAL = 30


@dataclass
class OwnedRoom:
    key: KeyPair
    title: str
    category: str = "other"
    lang: str = ""
    nsfw: bool = False
    tags: List[str] = field(default_factory=list)
    stream_key: str = field(default_factory=lambda: "ktv_" + secrets.token_urlsafe(18))

    @property
    def room_id(self) -> str:
        return self.key.id_text

    def to_dict(self) -> dict:
        return {"room_id": self.room_id, "title": self.title, "category": self.category,
                "lang": self.lang, "nsfw": self.nsfw, "tags": self.tags,
                "stream_key": self.stream_key}


class Broadcast:
    """Emisión de una sala propia: de OBS a la malla."""

    def __init__(self, node: "TVFeature", room: OwnedRoom):
        self.node = node
        self.room = room
        self.state = "waiting"          # waiting (esperando a OBS) | live | ended
        self.src: Optional[Swarm] = None
        self.low: Optional[Swarm] = None
        self.transcoder: Optional[Transcoder] = None
        self.segmenter: Optional[Segmenter] = None
        self.meta: dict = {}
        self.renditions: Dict[str, dict] = {}
        self.next_pn = 0
        self.next_iv = 0
        self.low_next_pn = 0
        self.low_next_iv = 0
        self.seq = int(time.time())
        self.started_ms = 0
        self.publishing = False
        self._end_timer: Optional[asyncio.TimerHandle] = None
        self._announce_task: Optional[asyncio.Task] = None
        self._announces = 0
        self.source_rejected = False    # vídeo por encima de lo permitido sin Plus
        self.notice = ""

    @property
    def room_id(self) -> str:
        return self.room.room_id

    def info(self) -> dict:
        d = {"room_id": self.room_id, "state": self.state, "obs_connected": self.publishing,
             "renditions": list(self.renditions.values()), "started": self.started_ms,
             "rtmp_url": self.node.rtmp_url(), "stream_key": self.room.stream_key,
             "viewers": self.node.viewer_count(self.room.key.public),
             "notice": self.notice, "max_height": self.node.max_broadcast_height(self.room.key.public)}
        if self.src:
            d["swarm"] = self.src.info()
        if self.low:
            d["swarm_low"] = self.low.info()
        return d

    # ── OBS ──────────────────────────────────────────────────────────────

    def new_session(self) -> Optional[Segmenter]:
        if self.publishing:
            return None
        self.publishing = True
        self.source_rejected = False
        self.notice = ""
        if self._end_timer:
            self._end_timer.cancel()
            self._end_timer = None
        if self.src is None:
            self.src = self.node.swarms.open(self.room.key.public, "src", self.room.key)
        self.segmenter = Segmenter(self._on_init, self._on_piece, self._on_metadata, self._on_end,
                                   chunk_ms=self.node.settings.chunk_ms,
                                   first_pn=self.next_pn, first_iv=self.next_iv)
        self.node.emit("broadcast", self.info())
        return self.segmenter

    def _on_metadata(self, meta: dict) -> None:
        self.meta = meta

    def _on_init(self, init: InitInfo) -> None:
        if self.src is None:
            return
        v = init.video
        limit = self.node.max_broadcast_height(self.room.key.public)
        if limit and v is not None and (v.height or 0) > limit:
            # Sin Katphi Net Plus (o sin su ticket para esta sala) no se publica vídeo
            # por encima de `limit`: los espectadores con clientes oficiales lo rechazarían
            self.source_rejected = True
            if self.node.node.plus:
                self.notice = (tr("{PLUS_NAME} está activo, pero esta sala aún no está verificada con el servidor de Katphi, así que de momento se emite como máximo a {limit}p. Espera un minuto (con la sesión iniciada en el navegador) y vuelve a iniciar la emisión en OBS.", PLUS_NAME=PLUS_NAME, limit=limit))
            else:
                self.notice = (tr("Sin {PLUS_NAME} se emite como máximo a {limit}p y tu emisión es de {height}p. En OBS, baja la resolución de salida a {limit}p o menos (Ajustes > Vídeo) y vuelve a iniciar la emisión, o hazte con Plus. ", PLUS_NAME=PLUS_NAME, limit=limit, height=v.height)
                               + PLUS_WHERE)
            logger.info(tr("Sala %s: emisión de %sp rechazada sin Plus (máximo %sp)"),
                        short_id(self.room.key.public), v.height, limit)
            self.node.emit("broadcast", self.info())
            return
        self.source_rejected = False
        self.notice = ""
        rec = InitRecord(init.iv, init.data, init.codecs).sign(self.room.key, self.src.sid)
        self.src.set_init(rec)
        self.renditions["src"] = {"r": "src", "codecs": init.codecs,
                                  "w": v.width if v else 0, "h": v.height if v else 0,
                                  "kbps": int(self.meta.get("videodatarate", 0) or 0)
                                  + int(self.meta.get("audiodatarate", 0) or 0)}
        if self.transcoder is None and self.node.settings.low_quality and ffmpeg_path() \
                and v is not None and (v.height or 9999) > self.node.settings.low_quality_height:
            self.node.host.spawn(self._start_low())
        if self.transcoder:
            self.transcoder.feed(init.data)
        if self.state != "live":
            self.state = "live"
            self.started_ms = int(time.time() * 1000)
            logger.info(tr("Sala %s en directo"), short_id(self.room.key.public))
            self._announce_task = self.node.host.spawn(self._announce_loop())
        self.node.emit("broadcast", self.info())

    def _on_piece(self, info: PieceInfo, data: bytes) -> None:
        if self.src is None or self.source_rejected:    # parada, o vídeo no permitido sin Plus
            return
        piece = Piece(info, data).sign(self.room.key, self.src.sid)
        self.src.add_local_piece(piece)
        self.next_pn = info.pn + 1
        self.next_iv = info.iv + 1
        if self.transcoder:
            self.transcoder.feed(data)
        kbps = self.src.bitrate_kbps()
        if kbps and "src" in self.renditions:
            self.renditions["src"]["kbps"] = int(kbps)

    def _on_end(self) -> None:
        self.publishing = False
        self.segmenter = None
        self.node.emit("broadcast", self.info())
        if self.state == "live":
            # OBS puede reconectar (cortes de red): se espera antes de cerrar
            loop = asyncio.get_running_loop()
            self._end_timer = loop.call_later(
                OBS_RECONNECT_GRACE, lambda: self.node.host.spawn(self.end_live()))

    # ── Calidad baja ─────────────────────────────────────────────────────

    async def _start_low(self) -> None:
        s = self.node.settings
        if self.low is None:
            self.low = self.node.swarms.open(self.room.key.public, "low", self.room.key)
        seg = Segmenter(self._on_low_init, self._on_low_piece, None, self._on_low_end,
                        chunk_ms=s.chunk_ms, first_pn=self.low_next_pn, first_iv=self.low_next_iv)
        self.transcoder = Transcoder(seg, height=s.low_quality_height, video_kbps=s.low_quality_kbps)
        if not await self.transcoder.start():
            self.transcoder = None
            return
        if self.src and self.src.latest_iv is not None:
            self.transcoder.feed(self.src.inits[self.src.latest_iv].data)

    def _on_low_init(self, init: InitInfo) -> None:
        if self.low is None:
            return
        rec = InitRecord(init.iv, init.data, init.codecs).sign(self.room.key, self.low.sid)
        self.low.set_init(rec)
        v = init.video
        self.renditions["low"] = {"r": "low", "codecs": init.codecs,
                                  "w": v.width if v else 0, "h": v.height if v else 0,
                                  "kbps": self.node.settings.low_quality_kbps + 96}

    def _on_low_piece(self, info: PieceInfo, data: bytes) -> None:
        if self.low is None:
            return
        self.low.add_local_piece(Piece(info, data).sign(self.room.key, self.low.sid))
        self.low_next_pn = info.pn + 1
        self.low_next_iv = info.iv + 1

    def _on_low_end(self) -> None:
        self.transcoder = None
        self.renditions.pop("low", None)

    # ── Anuncios ─────────────────────────────────────────────────────────

    def announcement_fields(self, live: bool = True) -> dict:
        r = self.room
        return {"title": r.title[:120], "cat": r.category if r.category in CATEGORIES else "other",
                "lang": r.lang[:8], "nsfw": bool(r.nsfw), "tags": r.tags[:8],
                "nick": self.node.chat.nick_for(r.key.public)[:32],
                "viewers": self.node.viewer_count(r.key.public),
                "rends": [dict(r) for r in self.renditions.values()], "started": self.started_ms,
                "node": b64(self.node.host.peer_id), "addrs": self.node.host.listen_addrs(),
                "live": live, **self._plus_field()}

    def _plus_field(self) -> dict:
        """Ticket Plus de la sala: sin él, los clientes oficiales no reproducen
        emisiones por encima de 720p."""
        ticket = self.node.node.plus_ticket(self.room.key.public)
        return {"plus": ticket} if ticket else {}

    async def _announce_loop(self) -> None:
        while self.state == "live":
            try:
                self.seq += 1
                await self.node.directory.publish(self.room.key, self.announcement_fields(),
                                                  self.seq, to_dht=self._announces % 10 == 0)
                self._announces += 1
            except Exception:
                logger.exception(tr("Error anunciando la sala"))
            await asyncio.sleep(ANNOUNCE_INTERVAL)

    async def end_live(self) -> None:
        if self.state != "live":
            return
        self.state = "ended" if not self.node.is_armed(self.room_id) else "waiting"
        if self._announce_task:
            self._announce_task.cancel()
        self.seq += 1
        try:
            await self.node.directory.publish(self.room.key, self.announcement_fields(live=False),
                                              self.seq, to_dht=True)
        except Exception:
            pass
        if self.transcoder:
            await self.transcoder.stop()
            self.transcoder = None
        self.renditions.clear()
        logger.info(tr("Fin del directo de %s"), short_id(self.room.key.public))
        self.node.emit("broadcast", self.info())

    async def stop(self) -> None:
        if self._end_timer:
            self._end_timer.cancel()
        await self.end_live()
        await asyncio.sleep(0)
        for sw in (self.src, self.low):
            if sw:
                self.node.swarms.close(sw)
        self.src = self.low = None



class TVFeature(Feature):
    name = "tv"
    live_settings = ("super_peer", "hide_nsfw", "blocked_keywords", "blocklists",
                     "default_quality", "low_quality", "low_quality_height", "low_quality_kbps",
                     "chunk_ms", "blocked_rooms", "blocked_users")

    def __init__(self, *, enable_rtmp: bool = True, enable_http: bool = True):
        super().__init__()
        self.enable_rtmp = enable_rtmp
        self.enable_http = enable_http
        self.rooms: Dict[str, OwnedRoom] = {}
        self.broadcasts: Dict[str, Broadcast] = {}
        self.armed: set = set()
        self.watching: Dict[str, Dict[str, Swarm]] = {}
        self.rejected: Dict[str, str] = {}      # salas cuyo emisor firmó algo que no es vídeo
        self._watch_locks: Dict[str, asyncio.Lock] = {}
        self._rooms_dirty: Optional[asyncio.TimerHandle] = None

    # Atajos al nodo común (Broadcast y HttpServer los usan)
    @property
    def settings(self):
        return self.node.settings

    @property
    def host(self):
        return self.node.host

    @property
    def data_dir(self) -> Path:
        return self.node.data_dir

    @property
    def tor_mode(self) -> bool:
        return self.node.tor_mode

    @property
    def user_key(self) -> KeyPair:
        return self.node.user_key

    def emit(self, event: str, data) -> None:
        self.node.emit(event, data)

    def max_broadcast_height(self, room_key: Optional[bytes] = None) -> Optional[int]:
        """Resolución máxima de emisión: sin límite con Katphi Net Plus (y, para una
        sala concreta, con su ticket Plus firmado)."""
        if not self.node.plus:
            return FREE_MAX_BROADCAST_HEIGHT
        if room_key is not None and self.node.plus_ticket(room_key) is None:
            return FREE_MAX_BROADCAST_HEIGHT
        return None

    def plus_keys(self) -> list:
        return [r.key.public for r in self.rooms.values()]

    def room_hd_allowed(self, room: bytes) -> Optional[bool]:
        """¿Puede esta sala emitir por encima de 720p? None si no se conoce su anuncio."""
        info = self.directory.rooms.get(b32(room))
        if info is None:
            return None
        return ticket_valid(info.ann.get("plus"), room)

    def attach(self, node) -> None:
        super().attach(node)
        s = node.settings
        # En Tor las listas se descargan solo por Tor (socks = None hasta que arranque)
        self.blocklist = Blocklist(s, tor_socks=(lambda: node.host.tor_socks)
                                   if node.tor_mode else None)
        self.directory = Directory(node.host, node.pubsub, node.dht,
                                   is_blocked=lambda ann: not self.blocklist.should_relay(ann))
        self.directory.listeners.append(self._on_rooms_changed)
        self.chat = Chat(node.host, node.pubsub, node.user_key,
                         is_user_blocked=self.blocklist.user_blocked)
        self.chat.nick = node.nick
        self.chat.listeners.append(lambda room, ev, data: self.emit(
            "chat", {"room_id": room, "event": ev, "data": data}))
        self.swarms = SwarmService(node.host, node.dht, upload_kbps=s.upload_kbps,
                                   super_peer_mode=s.super_peer)
        self.swarms.on_media_rejected = lambda sw, reason: self.reject_room(sw.room, reason)
        self.swarms.hd_allowed = self.room_hd_allowed
        self.rtmp = RtmpServer(self._authorize, host=s.rtmp_host, port=s.rtmp_port)
        self.http = HttpServer(self, port=s.http_port)
        self._load_rooms()

    async def start(self) -> None:
        self.directory.start()
        self.chat.start()
        if self.enable_rtmp:
            try:
                await self.rtmp.start()
            except OSError as e:
                logger.warning(tr("Puerto RTMP %s ocupado (%s); se usa otro"), self.rtmp.port, e)
                self.rtmp.port = 0
                await self.rtmp.start()
        if self.enable_http:
            await self.http.start()
        asyncio.get_running_loop().run_in_executor(None, self.blocklist.refresh)

    async def stop(self) -> None:
        for bc in list(self.broadcasts.values()):
            try:
                await asyncio.wait_for(bc.stop(), 5)
            except Exception:
                pass
        for room_id in list(self.watching):
            await self.stop_watching(room_id)
        self.chat.stop()
        self.directory.stop()
        await self.rtmp.stop()
        await self.http.stop()

    def tick(self, n: int) -> None:
        if n % 720 == 0 or self.blocklist.pending():     # cada 6 horas o al estar Tor listo
            asyncio.get_running_loop().run_in_executor(None, self.blocklist.refresh)

    def caps(self) -> dict:
        return {"sp": self.swarms.is_super_peer()}

    def status(self) -> dict:
        return {
            "super_peer": self.swarms.is_super_peer(),
            "rooms_online": len(self.directory.rooms),
            "rtmp_url": self.rtmp_url(),
            "ffmpeg": bool(ffmpeg_path()),
            "rejected_rooms": dict(self.rejected),
            "watching": {rid: {r: sw.info() for r, sw in d.items()}
                         for rid, d in self.watching.items()},
            "broadcasts": {rid: bc.info() for rid, bc in self.broadcasts.items()},
        }

    def settings_extra(self) -> dict:
        return {"_ffmpeg": bool(ffmpeg_path())}

    def on_settings(self, values: dict) -> None:
        s = self.settings
        self.swarms.upload_kbps = s.upload_kbps
        self.swarms.super_peer_mode = s.super_peer
        if "blocklists" in values:
            asyncio.get_running_loop().run_in_executor(None, self.blocklist.refresh, True)
        self._on_rooms_changed()

    def on_nick(self, nick: str) -> None:
        self.chat.nick = nick

    # ── Eventos ──────────────────────────────────────────────────────────

    def _on_rooms_changed(self) -> None:
        if self._rooms_dirty is None:
            loop = asyncio.get_running_loop()
            self._rooms_dirty = loop.call_later(0.5, self._emit_rooms)

    def _emit_rooms(self) -> None:
        self._rooms_dirty = None
        self.emit("rooms", self.list_rooms())

    # ── Salas ────────────────────────────────────────────────────────────

    def viewer_count(self, room: bytes) -> int:
        rc = self.chat.room(room)
        if rc is None:
            return 0
        now = time.time()
        return sum(1 for u, t in rc.presence.items()
                   if not self.chat.is_mine(rc, u) and now - t < 120)

    def rtmp_url(self) -> str:
        host = self.settings.rtmp_host
        if host in ("0.0.0.0", ""):
            host = "127.0.0.1"
        return f"rtmp://{host}:{self.rtmp.port}/live"

    # ── Directorio ───────────────────────────────────────────────────────

    def list_rooms(self) -> List[dict]:
        out = []
        for info in self.directory.rooms.values():
            if self.blocklist.room_blocked(info.ann):
                continue
            d = info.to_dict()
            d["own"] = d["room_id"] in self.rooms
            out.append(d)
        out.sort(key=lambda r: (-r["viewers"], r["title"].lower()))
        return out

    # ── Salas propias ────────────────────────────────────────────────────

    def _rooms_file(self) -> Path:
        return self.data_dir / "rooms.json"

    def _load_rooms(self) -> None:
        path = self._rooms_file()
        if not path.exists():
            return
        try:
            items = json.loads(path.read_text("utf-8"))
        except Exception as e:
            logger.warning(tr("rooms.json no válido: %s"), e)
            return
        for it in items if isinstance(items, list) else []:
            try:
                seed_path = self.data_dir / "rooms" / f"{it['room_id']}.key"
                key = KeyPair.from_seed(seed_path.read_bytes())
                if key.id_text != it["room_id"]:
                    continue
                room = OwnedRoom(key, str(it.get("title", "Sin título")), it.get("category", "other"),
                                 str(it.get("lang", "")), bool(it.get("nsfw")),
                                 list(it.get("tags", []))[:8], str(it.get("stream_key") or ""))
                if not room.stream_key:
                    room.stream_key = "ktv_" + secrets.token_urlsafe(18)
                self.rooms[room.room_id] = room
            except Exception as e:
                logger.warning(tr("Sala propia no válida en rooms.json: %s"), e)

    def _save_rooms(self) -> None:
        path = self._rooms_file()
        data = json.dumps([r.to_dict() for r in self.rooms.values()], indent=2, ensure_ascii=False)
        write_secret(path, data.encode("utf-8"))      # contiene las claves de emisión

    def owned_rooms(self) -> List[dict]:
        out = []
        for r in self.rooms.values():
            d = r.to_dict()
            bc = self.broadcasts.get(r.room_id)
            d["armed"] = r.room_id in self.armed
            d["broadcast"] = bc.info() if bc else None
            out.append(d)
        return out

    def create_room(self, title: str, category: str = "other", lang: str = "",
                    nsfw: bool = False, tags: Optional[List[str]] = None) -> dict:
        title = (title or "").strip()[:120]
        if not title:
            raise ValueError(tr("La sala necesita un título"))
        key = KeyPair()
        write_secret(self.data_dir / "rooms" / f"{key.id_text}.key", key.seed())
        room = OwnedRoom(key, title, category if category in CATEGORIES else "other",
                         (lang or "")[:8], bool(nsfw), [t[:24] for t in (tags or [])][:8])
        self.rooms[room.room_id] = room
        self._save_rooms()
        return room.to_dict()

    def update_room(self, room_id: str, **fields) -> dict:
        room = self.rooms[room_id]
        if "title" in fields and str(fields["title"]).strip():
            room.title = str(fields["title"]).strip()[:120]
        if "category" in fields and fields["category"] in CATEGORIES:
            room.category = fields["category"]
        if "lang" in fields:
            room.lang = str(fields["lang"])[:8]
        if "nsfw" in fields:
            room.nsfw = bool(fields["nsfw"])
        if "tags" in fields:
            room.tags = [str(t)[:24] for t in fields["tags"]][:8]
        self._save_rooms()
        return room.to_dict()

    def regenerate_stream_key(self, room_id: str) -> str:
        room = self.rooms[room_id]
        room.stream_key = "ktv_" + secrets.token_urlsafe(18)
        self._save_rooms()
        return room.stream_key

    async def delete_room(self, room_id: str) -> None:
        await self.stop_broadcast(room_id)
        room = self.rooms.pop(room_id, None)
        if room:
            self._save_rooms()
            try:
                (self.data_dir / "rooms" / f"{room_id}.key").unlink()
            except FileNotFoundError:
                pass

    # ── Emisión ──────────────────────────────────────────────────────────

    def is_armed(self, room_id: str) -> bool:
        return room_id in self.armed

    async def start_broadcast(self, room_id: str) -> dict:
        """Prepara la sala: desde ahora la clave de emisión vale para OBS."""
        room = self.rooms[room_id]
        self.armed.add(room_id)
        bc = self.broadcasts.get(room_id)
        if bc is None:
            bc = self.broadcasts[room_id] = Broadcast(self, room)
        self.chat.join(room.key.public, owner_key=room.key)
        self.emit("broadcast", bc.info())
        return bc.info()

    async def stop_broadcast(self, room_id: str) -> None:
        self.armed.discard(room_id)
        bc = self.broadcasts.pop(room_id, None)
        if bc:
            for s in list(self.rtmp.sessions):
                if s.sink is bc.segmenter and bc.segmenter is not None:
                    s.writer.close()
            await bc.stop()
            self.emit("broadcast", bc.info())
        room = self.rooms.get(room_id)
        if room and room_id not in self.watching:
            self.chat.leave(room.key.public)

    def _authorize(self, app: str, key: str):
        for room_id in list(self.armed):
            room = self.rooms.get(room_id)
            if room and secrets.compare_digest(room.stream_key.encode(), key.encode()):
                bc = self.broadcasts.get(room_id)
                return bc.new_session() if bc else None
        return None

    # ── Ver una sala ─────────────────────────────────────────────────────

    def _pick_rendition(self, ann: Optional[dict], quality: str) -> str:
        rends = {r.get("r"): r for r in (ann or {}).get("rends", []) if isinstance(r, dict)}
        if quality in ("src", "low") and (quality in rends or not rends):
            return quality
        if "low" in rends and "src" in rends:
            if self.tor_mode:
                return "low"        # el ancho de banda de un circuito Tor es limitado
            up = self.settings.upload_kbps
            src_kbps = int(rends["src"].get("kbps") or 0)
            if 0 < up < max(src_kbps, 1500):
                return "low"
        return "src" if "src" in rends or not rends else next(iter(rends))

    def reject_room(self, room: bytes, reason: str) -> None:
        """El emisor ha firmado datos que no son vídeo: se deja de ver la sala,
        se oculta y no se reenvía durante esta sesión. No se guarda en disco: la
        validación se aplica siempre, y así un fallo nuestro no la bloquea para
        siempre."""
        rid = b32(room)
        if rid in self.rejected:
            return
        self.rejected[rid] = reason
        logger.warning(tr("Sala %s bloqueada: %s"), short_id(room), reason)
        self.blocklist.reject_room(b64(room))
        if rid in self.watching:
            self.host.spawn(self.stop_watching(rid))
        self._on_rooms_changed()
        self.emit("status", self.node.status())

    async def watch(self, room_id: str, quality: str = "auto") -> dict:
        room = parse_key(room_id)
        rid = b32(room)
        if rid in self.rejected:
            if self.rejected[rid] == PLUS_HD_REASON:
                raise RuntimeError(tr("Esta sala emite por encima de {FREE_MAX_BROADCAST_HEIGHT}p sin {PLUS_NAME}: los clientes oficiales no la reproducen.", FREE_MAX_BROADCAST_HEIGHT=FREE_MAX_BROADCAST_HEIGHT, PLUS_NAME=PLUS_NAME))
            raise RuntimeError(tr("Esta sala se ha bloqueado por seguridad: "
                               "su emisor envía datos que no son vídeo."))
        ann = await self.directory.lookup(room)
        rendition = self._pick_rendition(ann, quality if quality != "auto" else self.settings.default_quality)
        # Una sola calidad a la vez por sala
        for r in list(self.watching.get(rid, {})):
            if r != rendition:
                self.swarms.close(self.watching[rid].pop(r))
        await self.ensure_watching(room, rendition, ann)
        return {"room_id": rid, "rendition": rendition,
                "url": self.http.live_url(rid, rendition),
                "watch_url": self.http.watch_url(rid, rendition),
                "renditions": [r.get("r") for r in (ann or {}).get("rends", []) if isinstance(r, dict)],
                "title": (ann or {}).get("title", ""), "found": ann is not None}

    # ── Enlaces de sala ──────────────────────────────────────────────────

    def room_link(self, room_id: str) -> str:
        """Enlace para compartir una sala: ``ktv1/<sala>/<id>@<xxxx.onion:47100>``.

        Lleva la dirección de este nodo, así que quien lo abre puede entrar
        aunque no tenga ningún nodo de arranque configurado."""
        rid = b32(parse_key(room_id))
        addr = self.node.node_address()
        if not addr:
            raise RuntimeError(tr("todavía no hay dirección: espera a que conecte Tor"))
        return f"ktv1/{rid}/{addr}"

    @staticmethod
    def parse_room_link(link: str):
        """``ktv1/<sala>/<dirección del nodo>`` → (id de sala, dirección)."""
        parts = (link or "").strip().split("/", 2)
        if len(parts) != 3 or parts[0] != "ktv1" or "@" not in parts[2]:
            raise ValueError(tr("enlace de sala no válido"))
        try:
            rid = b32(parse_key(parts[1]))
        except Exception:
            raise ValueError(tr("enlace de sala no válido"))
        return rid, parts[2]

    async def join_room_link(self, link: str) -> dict:
        """Abre un enlace de sala: conecta con el nodo que lo compartió y trae su
        lista de salas. Después se ve con ``watch``."""
        rid, addr = self.parse_room_link(link)
        await self.node.connect_peer(addr)
        from katnet.discovery import parse_bootstrap
        pid, _ = parse_bootstrap(addr)
        conn = self.host.get(pid) if pid else None
        if conn is not None:
            await self.directory.sync_from(conn)
        ann = await self.directory.lookup(parse_key(rid))
        self._on_rooms_changed()
        return {"room_id": rid, "found": ann is not None,
                "title": (ann or {}).get("title", ""), "live": bool((ann or {}).get("live"))}

    async def ensure_watching(self, room: bytes, rendition: str,
                              ann: Optional[dict] = None) -> Optional[Swarm]:
        rid = b32(room)
        if rendition not in ("src", "low") or rid in self.rejected:
            return None
        lock = self._watch_locks.setdefault(rid, asyncio.Lock())
        async with lock:
            if rid in self.rejected:
                return None
            # La sala propia en emisión se ve directamente desde el origen
            bc = self.broadcasts.get(rid)
            if bc is not None:
                sw = bc.src if rendition == "src" else bc.low
                if sw is not None:
                    return sw
            current = self.watching.get(rid, {}).get(rendition)
            if current is not None and not current.closed:
                return current
            if ann is None:
                ann = await self.directory.lookup(room)
            sw = self.swarms.open(room, rendition)
            if ann:
                try:
                    sw.source_hint = (unb64(ann["node"]),
                                      [a for a in ann.get("addrs", []) if isinstance(a, str)])
                except Exception:
                    pass
            self.watching.setdefault(rid, {})[rendition] = sw
            self.chat.join(room)
            self.emit("watch", {"room_id": rid, "rendition": rendition, "state": "joining"})
            return sw

    async def stop_watching(self, room_id: str) -> None:
        rid = b32(parse_key(room_id))
        for sw in self.watching.pop(rid, {}).values():
            self.swarms.close(sw)
        if rid not in self.broadcasts:
            self.chat.leave(parse_key(rid))
        self.emit("watch", {"room_id": rid, "state": "stopped"})

    # ── Chat ─────────────────────────────────────────────────────────────

    def chat_history(self, room_id: str) -> List[dict]:
        rc = self.chat.room(parse_key(room_id))
        if rc is None:
            return []
        out = []
        for m in rc.history:
            if self.blocklist.user_blocked(m.author):
                continue
            d = m.to_dict()
            d["mod"] = self.chat._is_mod(rc, m.author)
            d["owner"] = m.author in (b64(rc.room), rc.owner_user)
            out.append(d)
        return out

    def send_chat(self, room_id: str, text: str) -> bool:
        return self.chat.send(parse_key(room_id), text)

    def chat_delete(self, room_id: str, mid: str) -> None:
        self.chat.delete(parse_key(room_id), mid)

    def chat_ban(self, room_id: str, user: str, seconds: int = 0) -> None:
        self.chat.ban(parse_key(room_id), user, seconds)

    def chat_unban(self, room_id: str, user: str) -> None:
        self.chat.unban(parse_key(room_id), user)

    def chat_add_mod(self, room_id: str, user: str) -> None:
        room = parse_key(room_id)
        rc = self.chat.room(room)
        if rc is not None:
            self.chat.set_moderation(room, rc.mods | {user}, rc.bans, rc.slow)

    def moderation(self, room_id: str) -> dict:
        rc = self.chat.room(parse_key(room_id))
        if rc is None:
            return {"mods": [], "bans": {}, "slow": 0}
        return {"mods": sorted(rc.mods), "bans": dict(rc.bans), "slow": rc.slow}

    def blocklist_user(self, user: str) -> None:
        self.blocklist.block_user(user)

    def blocklist_room(self, room_id: str) -> None:
        self.blocklist.block_room(room_id)
        self._on_rooms_changed()

    def blocklist_summary(self) -> List[dict]:
        return self.blocklist.summary()
