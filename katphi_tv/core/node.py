"""
TVNode: el nodo completo de Katphi TV (sin Qt).

Une las tres redes lógicas sobre el mismo host P2P:

- Descubrimiento de salas: Directory (GossipSub ``ktv/rooms/1`` + DHT).
- Distribución del vídeo: SwarmService (una malla por sala y calidad).
- Chat: Chat (un tema GossipSub por sala).

Y la parte local: servidor RTMP para OBS, segmentador CMAF firmado,
transcodificación opcional y servidor HTTP para el reproductor.

Se usa igual desde el plugin (en un hilo con su propio bucle asyncio, ver
NodeThread) que desde el nodo sin interfaz (headless.py).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import wire
from .blocklist import Blocklist
from .chat import Chat
from .config import Settings, default_data_dir
from .directory import CATEGORIES, Directory
from .discovery import Discovery
from .host import Host, is_public_ip
from .httpserver import HttpServer
from .identity import KeyPair, b32, b64, parse_key, short_id, unb64, write_secret
from .kademlia import DHT
from .media.rtmp import RtmpServer
from .media.segmenter import InitInfo, PieceInfo, Segmenter
from .media.transcoder import Transcoder, ffmpeg_path
from .netapi import NetApi
from .peerstore import Peerstore
from .pubsub import PubSub
from .relay import HolePuncher, RelayClient, RelayService
from .stream.piece import InitRecord, Piece
from .stream.swarm import Swarm, SwarmService
from .tor import TorService, install_help
from .upnp import PortMapping

logger = logging.getLogger(__name__)

VERSION = "1.0.0"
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

    def __init__(self, node: "TVNode", room: OwnedRoom):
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

    @property
    def room_id(self) -> str:
        return self.room.room_id

    def info(self) -> dict:
        d = {"room_id": self.room_id, "state": self.state, "obs_connected": self.publishing,
             "renditions": list(self.renditions.values()), "started": self.started_ms,
             "rtmp_url": self.node.rtmp_url(), "stream_key": self.room.stream_key,
             "viewers": self.node.viewer_count(self.room.key.public)}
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
        rec = InitRecord(init.iv, init.data, init.codecs).sign(self.room.key, self.src.sid)
        self.src.set_init(rec)
        v = init.video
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
            logger.info("Sala %s en directo", short_id(self.room.key.public))
            self._announce_task = self.node.host.spawn(self._announce_loop())
        self.node.emit("broadcast", self.info())

    def _on_piece(self, info: PieceInfo, data: bytes) -> None:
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
                "nick": self.node.chat.nick[:32],
                "viewers": self.node.viewer_count(r.key.public),
                "rends": list(self.renditions.values()), "started": self.started_ms,
                "node": b64(self.node.host.peer_id), "addrs": self.node.host.listen_addrs(),
                "live": live}

    async def _announce_loop(self) -> None:
        while self.state == "live":
            try:
                self.seq += 1
                await self.node.directory.publish(self.room.key, self.announcement_fields(),
                                                  self.seq, to_dht=self._announces % 10 == 0)
                self._announces += 1
            except Exception:
                logger.exception("Error anunciando la sala")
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
        logger.info("Fin del directo de %s", short_id(self.room.key.public))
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


class TVNode(NetApi):
    def __init__(self, data_dir: Optional[Path] = None, settings: Optional[Settings] = None,
                 *, enable_rtmp: bool = True, enable_http: bool = True):
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings = settings or Settings.load(self.data_dir)
        if settings is not None and settings._path is None:
            settings._path = self.data_dir / "settings.json"
        self.enable_rtmp = enable_rtmp
        self.enable_http = enable_http
        self.tor_mode = self.settings.network == "tor"
        if self.tor_mode and not self.settings.persistent_identity:
            # ID de nodo nuevo en cada sesión: no se puede seguir a la misma
            # máquina entre sesiones ni entre salas
            self.node_key = KeyPair()
        else:
            self.node_key = KeyPair.load_or_create(self.data_dir / "node.key")
        self.user_key = KeyPair.load_or_create(self.data_dir / "user.key")
        self.listeners: List[Callable[[str, object], None]] = []
        self.rooms: Dict[str, OwnedRoom] = {}
        self.broadcasts: Dict[str, Broadcast] = {}
        self.armed: set = set()
        self.watching: Dict[str, Dict[str, Swarm]] = {}
        self._watch_locks: Dict[str, asyncio.Lock] = {}
        self.upnp = PortMapping()
        self.tor: Optional[TorService] = None
        self.started = False
        self._tasks: List[asyncio.Task] = []
        self._rooms_dirty: Optional[asyncio.TimerHandle] = None
        self._build()
        self._load_rooms()

    def _build(self) -> None:
        s = self.settings
        tor = self.tor_mode
        # En la red Tor los peers recordados son direcciones onion; si la
        # identidad es efímera, también lo son las de la sesión anterior
        self.peerstore = Peerstore(self.data_dir / ("peers_tor.json" if tor else "peers.json"))
        self.host = Host(self.node_key,
                         listen_host="127.0.0.1" if tor else s.listen_host,
                         listen_port=0 if tor else s.listen_port,
                         peerstore=self.peerstore, upload_kbps=s.upload_kbps,
                         max_connections=s.max_connections,
                         announce_loopback=s.announce_loopback)
        if tor:
            self.host.tor_only = True
            self.host.timeout_scale = 4.0
            self.tor = TorService(self.data_dir, binary=s.tor_binary, control=s.tor_control,
                                  control_password=s.tor_control_password,
                                  extra_config=s.tor_config,
                                  key_file=(self.data_dir / "onion.key"
                                            if s.persistent_identity else None))
        self.host.caps_fn = self._caps
        self.dht = DHT(self.host)
        self.pubsub = PubSub(self.host)
        # Relay, hole punching, UPnP y LAN revelan IPs: fuera en la red Tor
        self.relay_service = RelayService(self.host, enabled=s.relay_enabled and not tor)
        self.relay_client = RelayClient(self.host, self.relay_service)
        self.puncher = HolePuncher(self.host, enabled=s.hole_punching and not tor)
        self.blocklist = Blocklist(s)
        self.directory = Directory(self.host, self.pubsub, self.dht,
                                   is_blocked=lambda ann: not self.blocklist.should_relay(ann))
        self.directory.listeners.append(self._on_rooms_changed)
        self.chat = Chat(self.host, self.pubsub, self.user_key,
                         is_user_blocked=self.blocklist.user_blocked)
        self.chat.nick = s.nickname or self.chat.nick
        self.chat.listeners.append(lambda room, ev, data: self.emit(
            "chat", {"room_id": room, "event": ev, "data": data}))
        self.swarms = SwarmService(self.host, self.dht, upload_kbps=s.upload_kbps,
                                   super_peer_mode=s.super_peer)
        self.discovery = Discovery(self.host, self.dht, bootstrap=s.bootstrap,
                                   dns_seeds=[] if tor else s.dns_seeds,
                                   lan=s.lan_discovery and not tor)
        self.rtmp = RtmpServer(self._authorize, host=s.rtmp_host, port=s.rtmp_port)
        self.http = HttpServer(self, port=s.http_port)
        self._build_net()

    def _caps(self) -> dict:
        return {"relay": bool(self.relay_service.active and self.host.reachable),
                "reach": bool(self.host.reachable), "sp": self.swarms.is_super_peer(),
                "up": self.settings.upload_kbps, "dht": True}

    # ── Eventos para la interfaz ─────────────────────────────────────────

    def emit(self, event: str, data) -> None:
        for cb in list(self.listeners):
            try:
                cb(event, data)
            except Exception:
                logger.exception("Error en un oyente de eventos")

    def _on_rooms_changed(self) -> None:
        if self._rooms_dirty is None:
            loop = asyncio.get_running_loop()
            self._rooms_dirty = loop.call_later(0.5, self._emit_rooms)

    def _emit_rooms(self) -> None:
        self._rooms_dirty = None
        self.emit("rooms", self.list_rooms())

    # ── Ciclo de vida ────────────────────────────────────────────────────

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.peerstore.load()
        await self.host.start()
        self.dht.start()
        self.pubsub.start()
        self.relay_client.start()
        self.directory.start()
        self.chat.start()
        if self.enable_rtmp:
            try:
                await self.rtmp.start()
            except OSError as e:
                logger.warning("Puerto RTMP %s ocupado (%s); se usa otro", self.rtmp.port, e)
                self.rtmp.port = 0
                await self.rtmp.start()
        if self.enable_http:
            await self.http.start()
        if self.tor_mode:
            # Tor tarda en conectar: no se bloquea el arranque
            self._tasks.append(self.host.spawn(self._start_tor()))
        else:
            await self.discovery.start()
        self._tasks.append(self.host.spawn(self._network_maintenance()))
        self._tasks.append(self.host.spawn(self._status_loop()))
        self.started = True
        logger.info("Katphi TV %s: nodo %s", VERSION, short_id(self.host.peer_id))

    async def stop(self) -> None:
        for bc in list(self.broadcasts.values()):
            try:
                await asyncio.wait_for(bc.stop(), 5)
            except Exception:
                pass
        for t in self._tasks:
            t.cancel()
        for room_id in list(self.watching):
            await self.stop_watching(room_id)
        if self.vault.unlocked:
            self.vault.lock()
        self.chat.stop()
        self.directory.stop()
        await self.discovery.stop()
        await self.rtmp.stop()
        await self.http.stop()
        self.peerstore.save()
        await self.host.stop()
        if self.tor is not None:
            await self.tor.stop()
        if self.upnp.external_port:
            await asyncio.get_running_loop().run_in_executor(None, self.upnp.unmap)
        self.started = False

    async def _start_tor(self) -> None:
        port = self.settings.listen_port or 47100
        try:
            onion = await self.tor.start(self.host.listen_port, port,
                                         on_progress=lambda: self.emit("status", self.status()))
        except Exception as e:
            logger.error("Katphi TV no puede usar Tor: %s", e)
            self.emit("status", self.status())
            return
        self.host.tor_socks = self.tor.socks
        self.host.onion_addr = wire.onion_addr(onion, port)
        self.host.reachable = True          # un servicio onion siempre es alcanzable
        self.host.push_identify()
        await self.discovery.start()
        self.emit("status", self.status())

    async def _network_maintenance(self) -> None:
        loop = asyncio.get_running_loop()
        s = self.settings
        if self.tor_mode:
            loop.run_in_executor(None, self.blocklist.refresh)
            tick = 0
            while True:
                await asyncio.sleep(30)
                tick += 1
                self._autolock_check()
                if tick % 10 == 0:
                    self.peerstore.save()
        if s.upnp and self.host.listen_enabled:
            mapped = await loop.run_in_executor(None, self.upnp.map, self.host.listen_port)
            if mapped:
                ip, port = mapped
                self.host.mapped_port = port
                if is_public_ip(ip):
                    self.host.public_ip = ip
        loop.run_in_executor(None, self.blocklist.refresh)
        tick = 0
        while True:
            await asyncio.sleep(10 if tick < 6 else 30)
            tick += 1
            self._autolock_check()
            try:
                if self.host.connections and (tick <= 3 or tick % 20 == 0 or self.host.reachable is None):
                    await self.host.check_reachability()
                want = self.host.reachable is False or (
                    self.host.reachable is None and tick >= 3 and not self.host.public_ip)
                self.relay_client.want_reservations = bool(want)
                if tick % 10 == 0:
                    self.peerstore.save()
                if tick % 720 == 0:
                    loop.run_in_executor(None, self.blocklist.refresh)
            except Exception:
                logger.exception("Error en el mantenimiento de red")

    async def _status_loop(self) -> None:
        while True:
            await asyncio.sleep(2)
            self.emit("status", self.status())

    # ── Estado ───────────────────────────────────────────────────────────

    def status(self) -> dict:
        h = self.host
        return {
            "version": VERSION,
            "network": self.settings.network,
            "tor": dict(self.tor.info(), help=install_help()) if self.tor else None,
            "onion": h.onion_addr,
            "node_id": b32(h.peer_id),
            "user_id": b32(self.user_key.public),
            "nickname": self.chat.nick,
            "connections": len(h.connections),
            "relayed_connections": sum(1 for c in h.connections.values() if c.relayed),
            "dht_peers": len(self.dht.table),
            "listen_port": h.listen_port,
            "public_ip": h.public_ip,
            "reachable": h.reachable,
            "upnp": bool(self.upnp.external_port),
            "relay_addrs": list(h.relay_addrs),
            "relay_circuits": len(self.relay_service.circuits),
            "super_peer": self.swarms.is_super_peer(),
            "rx_kbps": round(h.rx.rate * 8 / 1000),
            "tx_kbps": round(h.tx.rate * 8 / 1000),
            "upload_limit_kbps": self.settings.upload_kbps,
            "rooms_online": len(self.directory.rooms),
            "rtmp_url": self.rtmp_url(),
            "ffmpeg": bool(ffmpeg_path()),
            "watching": {rid: {r: sw.info() for r, sw in d.items()}
                         for rid, d in self.watching.items()},
            "broadcasts": {rid: bc.info() for rid, bc in self.broadcasts.items()},
        }

    def peers(self) -> List[dict]:
        out = []
        for c in self.host.connections.values():
            addr = c.remote or "relay"
            if self.tor_mode:
                onion = next((a for a in c.info.get("listen", []) if a.startswith("onion:")), "")
                addr = (onion[6:22] + "….onion") if onion else "Tor"
            out.append({"id": c.short, "addr": addr, "relayed": c.relayed,
                        "outbound": c.outbound, "agent": c.info.get("agent", ""),
                        "super": bool(c.caps.get("sp")), "reach": bool(c.caps.get("reach")),
                        "rx_kbps": round(c.rx.rate * 8 / 1000),
                        "tx_kbps": round(c.tx.rate * 8 / 1000),
                        "tags": sorted(c.tags)})
        return out

    def viewer_count(self, room: bytes) -> int:
        rc = self.chat.room(room)
        if rc is None:
            return 0
        me = b64(self.user_key.public)
        now = time.time()
        return sum(1 for u, t in rc.presence.items() if u != me and now - t < 120)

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
            logger.warning("rooms.json no válido: %s", e)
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
                logger.warning("Sala propia no válida en rooms.json: %s", e)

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
            raise ValueError("La sala necesita un título")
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

    async def watch(self, room_id: str, quality: str = "auto") -> dict:
        room = parse_key(room_id)
        rid = b32(room)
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

    async def ensure_watching(self, room: bytes, rendition: str,
                              ann: Optional[dict] = None) -> Optional[Swarm]:
        rid = b32(room)
        if rendition not in ("src", "low"):
            return None
        lock = self._watch_locks.setdefault(rid, asyncio.Lock())
        async with lock:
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

    def set_nickname(self, nick: str) -> None:
        nick = (nick or "").strip()[:32]
        self.chat.nick = nick or "anon-" + short_id(self.user_key.public)[:4]
        self.messenger.nick = self.chat.nick
        self.settings.update({"nickname": nick})
        if self.messenger.active:
            self.host.spawn(self.messenger.publish_locator())

    # ── Ajustes ──────────────────────────────────────────────────────────

    def settings_dict(self) -> dict:
        d = self.settings.to_dict()
        d["_ffmpeg"] = bool(ffmpeg_path())
        return d

    def update_settings(self, values: dict) -> List[str]:
        """Aplica lo que se puede en caliente; devuelve lo que necesita reinicio."""
        restart = []
        live = {"upload_kbps", "relay_enabled", "super_peer", "hide_nsfw", "blocked_keywords",
                "blocklists", "nickname", "default_quality", "low_quality", "low_quality_height",
                "low_quality_kbps", "chunk_ms", "blocked_rooms", "blocked_users",
                "auto_download_mb", "vault_autolock_min"}
        for k, v in values.items():
            if getattr(self.settings, k, None) != v and k not in live:
                restart.append(k)
        self.settings.update(values)
        s = self.settings
        self.host.upload.set_rate(s.upload_kbps * 1000 / 8)
        self.swarms.upload_kbps = s.upload_kbps
        self.swarms.super_peer_mode = s.super_peer
        self.relay_service.enabled = s.relay_enabled and not self.tor_mode
        self.files.auto_download = max(0, int(s.auto_download_mb)) * 1024 * 1024
        if "nickname" in values:
            self.set_nickname(values["nickname"])
        if "blocklists" in values:
            asyncio.get_running_loop().run_in_executor(None, self.blocklist.refresh, True)
        self.host.push_identify()
        self._on_rooms_changed()
        return restart


class NodeThread:
    """Ejecuta un TVNode en un hilo con su propio bucle asyncio.

    La interfaz (Qt) llama a ``call(fn, ...)``: si ``fn`` es una corrutina se
    ejecuta en el bucle del nodo, si no, se llama dentro del bucle. Devuelve
    un concurrent.futures.Future.
    """

    def __init__(self, node_factory: Callable[[], TVNode]):
        self.node_factory = node_factory
        self.node: Optional[TVNode] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self.error: Optional[BaseException] = None

    def start(self, timeout: float = 20) -> None:
        self.thread = threading.Thread(target=self._run, name="katphi-tv", daemon=True)
        self.thread.start()
        if not self._ready.wait(timeout):
            raise TimeoutError("el nodo de Katphi TV no arrancó")
        if self.error:
            raise self.error

    def _run(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.node = self.node_factory()
            self.loop.run_until_complete(self.node.start())
        except BaseException as e:
            self.error = e
            logger.exception("No se pudo arrancar el nodo de Katphi TV")
            self._ready.set()
            return
        self._ready.set()
        try:
            self.loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(self.loop)
                for t in pending:
                    t.cancel()
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            self.loop.close()

    def call(self, fn, *args, **kwargs) -> concurrent.futures.Future:
        if self.loop is None or not self.loop.is_running():
            f: concurrent.futures.Future = concurrent.futures.Future()
            f.set_exception(RuntimeError("el nodo no está en marcha"))
            return f
        if inspect.iscoroutinefunction(fn):
            return asyncio.run_coroutine_threadsafe(fn(*args, **kwargs), self.loop)

        async def wrapper():
            return fn(*args, **kwargs)
        return asyncio.run_coroutine_threadsafe(wrapper(), self.loop)

    def stop(self, timeout: float = 8) -> None:
        if self.loop is None or not self.loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(self.node.stop(), self.loop).result(timeout)
        except Exception as e:
            logger.warning("Parada del nodo incompleta: %s", e)
        self.loop.call_soon_threadsafe(self.loop.stop)
        if self.thread:
            self.thread.join(timeout)
