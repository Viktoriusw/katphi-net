"""
NetNode: el nodo común de Katphi Net (sin Qt).

Lo comparten los tres plugins premium. Contiene la identidad, la conexión a
Tor, el host P2P cifrado, la DHT, GossipSub, relay/hole punching (solo fuera
de Tor), el descubrimiento de nodos, los buzones y los usuarios
(localizador y entrega de sobres).

Encima se montan los módulos de producto (feature.py):

- Katphi TV (``katnet_tv``): salas, emisión desde OBS, malla de vídeo, chat
  de sala.
- Katphi Chat (``katnet_chat``): bóveda cifrada y mensajería.
- Katphi Files (``katnet_files``): intercambio de archivos.

Se usa igual desde los plugins (en un hilo con su propio bucle asyncio, ver
NodeThread) que desde el nodo sin interfaz (headless.py).
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import concurrent.futures
import inspect
import logging
import json
import os
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Union

from . import plus_ticket, wire
from .config import DEFAULT_BOOTSTRAP, Settings, default_data_dir
from .discovery import Discovery
from .feature import Feature
from .host import Host, is_public_ip
from .identity import KeyPair, b32, b64, short_id, unb64, write_secret
from .kademlia import DHT
from .mailbox import MailboxService
from .peerstore import Peerstore
from .profiles import ANNOUNCE_INTERVAL as PROFILE_INTERVAL, ProfileDirectory, tag_of
from .pubsub import PubSub
from .relay import HolePuncher, RelayClient, RelayService
from .tor import TorService, install_help
from .upnp import PortMapping
from .users import Users

logger = logging.getLogger(__name__)

VERSION = "1.3.0"
FEATURE_TICK = 30

BASE_LIVE_SETTINGS = {"upload_kbps", "relay_enabled", "nickname", "discoverable", "bio"}

FeatureSpec = Union[Feature, Callable[[], Feature]]


class NetNode:
    def __init__(self, data_dir: Optional[Path] = None, settings: Optional[Settings] = None,
                 features: Optional[List[FeatureSpec]] = None):
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)      # claves, salas y nodos: solo para este usuario
        except OSError:
            pass
        self.settings = settings or Settings.load(self.data_dir)
        if settings is not None and settings._path is None:
            settings._path = self.data_dir / "settings.json"
        self.tor_mode = self.settings.network == "tor"
        if self.tor_mode and not self.settings.persistent_identity:
            # ID de nodo nuevo en cada sesión: no se puede seguir a la misma
            # máquina entre sesiones
            self.node_key = KeyPair()
        else:
            self.node_key = KeyPair.load_or_create(self.data_dir / "node.key")
        self.user_key = KeyPair.load_or_create(self.data_dir / "user.key")
        self.listeners: List[Callable[[str, object], None]] = []
        self.features: Dict[str, Feature] = {}
        self.plus = False               # Katphi Net Plus (lo indica el navegador)
        self.plus_tickets: Dict[str, dict] = self._load_plus_tickets()   # b64(clave) -> ticket
        self.upnp = PortMapping()
        self.tor: Optional[TorService] = None
        self.started = False
        self.last_ui_activity = time.monotonic()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._tasks: List[asyncio.Task] = []
        self._build()
        for spec in features or []:
            self._attach(spec)

    def bootstrap_entries(self) -> List[str]:
        """Nodos de arranque: los del usuario y, en la red Tor, los oficiales.

        Los oficiales no se guardan en los ajustes del usuario: así quien ya
        tenía una lista guardada (vacía en las versiones anteriores) también
        los recibe al actualizar."""
        entries = list(self.settings.bootstrap)
        if self.settings.use_default_bootstrap and self.tor_mode:
            entries += [e for e in DEFAULT_BOOTSTRAP if e not in entries]
        return entries

    def _build(self) -> None:
        s = self.settings
        tor = self.tor_mode
        # En la red Tor los peers recordados son direcciones onion; si la
        # identidad es efímera, también lo son las de la sesión anterior
        self.peerstore = Peerstore(self.data_dir / ("peers_tor.json" if tor else "peers.json"),
                                   only_fixed=tor)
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
        self.discovery = Discovery(self.host, self.dht, bootstrap=self.bootstrap_entries(),
                                   dns_seeds=[] if tor else s.dns_seeds,
                                   lan=s.lan_discovery and not tor)
        self.mailbox = MailboxService(self.host, self.dht)
        self.users = Users(self.host, self.dht, self.mailbox, self.user_key)
        self.users.nick = self.nick
        self.profiles = ProfileDirectory(self.host, self.pubsub)
        self._profile_seq = int(time.time())
        self._profile_published = False

    def _caps(self) -> dict:
        caps = {"relay": bool(self.relay_service.active and self.host.reachable),
                "reach": bool(self.host.reachable), "sp": False,
                "up": self.settings.upload_kbps, "dht": True}
        if self.settings.persistent_identity:
            caps["fix"] = True      # dirección estable: se puede recordar entre sesiones
        for f in self.features.values():
            caps.update(f.caps())
        return caps

    # ── Módulos ──────────────────────────────────────────────────────────

    def __getattr__(self, name: str):
        # Solo se llama si el atributo no existe en el nodo: se busca en los
        # módulos (API de TV, chat, archivos...)
        if name.startswith("_") or name == "features":
            raise AttributeError(name)
        for f in self.__dict__.get("features", {}).values():
            if hasattr(f, name):
                return getattr(f, name)
        raise AttributeError(tr("ningún módulo de Katphi Net ofrece «{name}»", name=name))

    def has_feature(self, name: str) -> bool:
        return name in self.features

    def feature(self, name: str) -> Optional[Feature]:
        return self.features.get(name)

    def _attach(self, spec: FeatureSpec) -> Feature:
        feature = spec() if callable(spec) and not isinstance(spec, Feature) else spec
        if feature.name in self.features:
            return self.features[feature.name]
        feature.attach(self)
        self.features[feature.name] = feature
        for other in list(self.features.values()):
            if other is not feature:
                other.on_feature_added(feature)
                feature.on_feature_added(other)
        return feature

    async def add_feature(self, spec: FeatureSpec) -> str:
        """Une un módulo al nodo, también con el nodo ya en marcha."""
        feature = self._attach(spec)
        if self.started:
            await feature.start()
        self.emit("features", self.feature_list())
        return feature.name

    async def remove_feature(self, name: str) -> None:
        feature = self.features.pop(name, None)
        if feature is None:
            return
        try:
            await feature.stop()
        except Exception:
            logger.exception(tr("Error parando el módulo %s"), name)
        for other in self.features.values():
            other.on_feature_removed(feature)
        self.emit("features", self.feature_list())

    def feature_list(self) -> List[str]:
        return list(self.features)

    # ── Eventos para la interfaz ─────────────────────────────────────────

    def emit(self, event: str, data) -> None:
        for cb in list(self.listeners):
            try:
                cb(event, data)
            except Exception:
                logger.exception(tr("Error en un oyente de eventos"))

    def touch(self) -> None:
        """La interfaz avisa de actividad (para el bloqueo automático)."""
        self.last_ui_activity = time.monotonic()

    # ── Ciclo de vida ────────────────────────────────────────────────────

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.peerstore.load()
        if self.tor_mode:
            self.peerstore.save()   # borra del disco lo que dejaron versiones anteriores
        await self.host.start()
        self.dht.start()
        self.pubsub.start()
        self.profiles.start()
        self.relay_client.start()
        self.started = True
        for f in list(self.features.values()):
            await f.start()
        if self.tor_mode:
            # Tor tarda en conectar: no se bloquea el arranque
            self._tasks.append(self.host.spawn(self._start_tor()))
        else:
            await self.discovery.start()
        self._tasks.append(self.host.spawn(self._network_maintenance()))
        self._tasks.append(self.host.spawn(self._feature_loop()))
        self._tasks.append(self.host.spawn(self._status_loop()))
        self._tasks.append(self.host.spawn(self._profile_loop()))
        logger.info(tr("Katphi Net %s: nodo %s (%s)"), VERSION, short_id(self.host.peer_id),
                    ", ".join(self.features) or tr("sin módulos"))

    async def stop(self) -> None:
        for f in reversed(list(self.features.values())):
            try:
                await asyncio.wait_for(f.stop(), 8)
            except Exception:
                logger.exception(tr("Error parando el módulo %s"), f.name)
        for t in self._tasks:
            t.cancel()
        self.profiles.stop()
        self.users.stop()
        await self.discovery.stop()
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
            logger.error(tr("Katphi Net no puede usar Tor: %s"), e)
            self.emit("status", self.status())
            return
        self.host.tor_socks = self.tor.socks
        self.host.onion_addr = wire.onion_addr(onion, port)
        self.host.reachable = True          # un servicio onion siempre es alcanzable
        self.host.push_identify()
        await self.discovery.start()
        self.users.republish()
        self.emit("status", self.status())

    async def _network_maintenance(self) -> None:
        loop = asyncio.get_running_loop()
        s = self.settings
        if self.tor_mode:
            tick = 0
            while True:
                await asyncio.sleep(30)
                tick += 1
                if tick % 10 == 0:
                    self.peerstore.save()
        if s.upnp and self.host.listen_enabled:
            mapped = await loop.run_in_executor(None, self.upnp.map, self.host.listen_port)
            if mapped:
                ip, port = mapped
                self.host.mapped_port = port
                if is_public_ip(ip):
                    self.host.public_ip = ip
        tick = 0
        while True:
            await asyncio.sleep(10 if tick < 6 else 30)
            tick += 1
            try:
                if self.host.connections and (tick <= 3 or tick % 20 == 0 or self.host.reachable is None):
                    await self.host.check_reachability()
                want = self.host.reachable is False or (
                    self.host.reachable is None and tick >= 3 and not self.host.public_ip)
                self.relay_client.want_reservations = bool(want)
                if tick % 10 == 0:
                    self.peerstore.save()
            except Exception:
                logger.exception(tr("Error en el mantenimiento de red"))

    async def _feature_loop(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(FEATURE_TICK)
            n += 1
            for f in list(self.features.values()):
                try:
                    f.tick(n)
                except Exception:
                    logger.exception(tr("Error en el mantenimiento de %s"), f.name)

    async def _profile_loop(self) -> None:
        await asyncio.sleep(5)
        while True:
            try:
                await self.publish_profile()
            except Exception:
                logger.exception(tr("Error publicando el perfil"))
            await asyncio.sleep(PROFILE_INTERVAL)

    async def publish_profile(self) -> bool:
        """Publica el perfil si es visible; si se acaba de ocultar, publica la retirada."""
        s = self.settings
        if s.discoverable:
            fields = {"nick": self.nick, "bio": (s.bio or "").strip()[:160]}
        elif self._profile_published:
            fields = {"gone": True}
        else:
            return False
        self._profile_seq += 1
        await self.profiles.publish(self.user_key, fields, self._profile_seq)
        self._profile_published = bool(s.discoverable)
        return True

    def search(self, query: str = "", kinds=("groups", "users", "rooms")) -> dict:
        """Buscador de Katphi Net: grupos públicos, usuarios visibles y salas de TV.

        Busca en lo que este nodo ha recibido de la red (no hay índice central)."""
        q = (query or "").strip()
        out = {"groups": None, "users": None, "rooms": None}
        if "users" in kinds:
            out["users"] = self.profiles.search(q, exclude=self.users.me)
        if "groups" in kinds and self.has_feature("chat"):
            out["groups"] = self.feature("chat").public_groups(q)
        if "rooms" in kinds and self.has_feature("tv"):
            ql = q.lower()
            out["rooms"] = [r for r in self.feature("tv").list_rooms()
                            if not ql or ql in r.get("title", "").lower()
                            or ql in r.get("streamer", "").lower()
                            or any(ql in t.lower() for t in r.get("tags", []))]
        return out

    async def _status_loop(self) -> None:
        while True:
            await asyncio.sleep(2)
            self.emit("status", self.status())

    # ── Estado ───────────────────────────────────────────────────────────

    @property
    def nick(self) -> str:
        return (self.settings.nickname or "").strip()[:32] or \
            "anon-" + short_id(self.user_key.public)[:4]

    def status(self) -> dict:
        h = self.host
        st = {
            "version": VERSION,
            "features": self.feature_list(),
            "network": self.settings.network,
            "tor": dict(self.tor.info(), help=install_help()) if self.tor else None,
            "onion": h.onion_addr,
            "node_address": self.node_address(),
            "bootstrap_count": len(self.bootstrap_entries()),
            "node_id": b32(h.peer_id),
            "user_id": b32(self.user_key.public),
            "nickname": self.nick,
            "user_tag": tag_of(b32(self.user_key.public)),
            "discoverable": bool(self.settings.discoverable),
            "connections": len(h.connections),
            "relayed_connections": sum(1 for c in h.connections.values() if c.relayed),
            "dht_peers": len(self.dht.table),
            "listen_port": h.listen_port,
            "public_ip": h.public_ip,
            "reachable": h.reachable,
            "upnp": bool(self.upnp.external_port),
            "relay_addrs": list(h.relay_addrs),
            "relay_circuits": len(self.relay_service.circuits),
            "rx_kbps": round(h.rx.rate * 8 / 1000),
            "tx_kbps": round(h.tx.rate * 8 / 1000),
            "upload_limit_kbps": self.settings.upload_kbps,
            "plus": self.plus,
            "plus_verified": self.plus_ticket(self.user_key.public) is not None,
        }
        for f in list(self.features.values()):
            try:
                st.update(f.status())
            except Exception:
                logger.exception(tr("Error en el estado de %s"), f.name)
        return st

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

    # ── Conectar con otros nodos ─────────────────────────────────────────

    def node_address(self) -> str:
        """Dirección de este nodo para que otros se conecten (``id@host:puerto``).

        En Tor es la dirección onion (cambia en cada sesión salvo con
        «dirección fija»). Vacía mientras Tor no ha publicado el servicio."""
        addrs = self.host.listen_addrs()
        if not addrs:
            return ""
        addr = next((a for a in addrs if a.startswith("onion:")), addrs[0])
        return f"{b32(self.host.peer_id)}@{addr.split(':', 1)[1]}"

    async def connect_peer(self, entry: str, remember: bool = False) -> str:
        """Conecta con un nodo por su dirección (``id@xxxx.onion:47100``).

        Sirve para entrar en la red sin nodos de arranque: basta con la
        dirección de cualquier usuario conectado. Con ``remember`` se guarda
        como nodo de arranque."""
        from .discovery import parse_bootstrap

        try:
            pid, addr = parse_bootstrap(entry)
        except Exception:
            raise ValueError(tr("dirección de nodo no válida (formato: id@xxxx.onion:47100)"))
        if self.host.tor_only and not addr.startswith("onion:"):
            raise ValueError(tr("en la red Tor solo se puede conectar con direcciones .onion"))
        if pid == self.host.peer_id:
            raise ValueError(tr("esa es la dirección de este mismo nodo"))
        try:
            conn = await (self.host.connect(pid, [addr]) if pid else self.host.dial_tcp(addr))
        except Exception as e:
            raise ConnectionError(tr("no se pudo conectar con el nodo: {e}", e=e)) from e
        self.discovery.bootstrapped.set()
        self.host.spawn(self.dht.bootstrap())
        entry = entry.strip()
        if remember and entry not in self.settings.bootstrap:
            self.settings.update({"bootstrap": list(self.settings.bootstrap) + [entry]})
            self.discovery.bootstrap_entries.append(entry)
        self.emit("status", self.status())
        return conn.short

    def profile(self) -> dict:
        d = {"user_id": b32(self.user_key.public), "nick": self.nick,
             "online": bool(self.host.listen_addrs())}
        for f in self.features.values():
            extra = getattr(f, "profile_extra", None)
            if extra:
                d.update(extra())
        return d

    # ── Tickets de Katphi Net Plus (firma ciega, ver plus_ticket.py) ──────

    def _tickets_path(self) -> Path:
        return self.data_dir / "plus_tickets.json"

    def _load_plus_tickets(self) -> Dict[str, dict]:
        try:
            data = json.loads(self._tickets_path().read_text("utf-8"))
            return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}
        except (OSError, ValueError, AttributeError):
            return {}

    def _save_plus_tickets(self) -> None:
        write_secret(self._tickets_path(), json.dumps(self.plus_tickets).encode("utf-8"))

    def plus_keys(self) -> List[bytes]:
        """Claves propias que necesitan ticket: la de usuario y las que pida cada módulo
        (las salas de TV propias)."""
        keys = [self.user_key.public]
        for f in list(self.features.values()):
            try:
                keys += [k for k in f.plus_keys() if k not in keys]
            except Exception:
                logger.exception(tr("Error en las claves Plus de %s"), f.name)
        return keys

    def plus_ticket(self, key: bytes, at: Optional[float] = None) -> Optional[dict]:
        """Ticket propio válido para ``key`` (en ``at``; ahora y un minuto más si es None)."""
        t = self.plus_tickets.get(b64(key))
        if t is None:
            return None
        margin = 60 if at is None else 0
        return t if plus_ticket.ticket_valid(t, key, at=at, margin=margin) else None

    def plus_ticket_needs(self) -> List[str]:
        """Claves (b64) sin ticket o con un ticket que caduca pronto. El navegador
        las ciega y pide la firma al servidor de Katphi (solo con Plus)."""
        if not self.plus:
            return []
        return [b64(k) for k in self.plus_keys()
                if not plus_ticket.ticket_valid(self.plus_tickets.get(b64(k)), k,
                                                margin=plus_ticket.RENEW_BEFORE_S)]

    def add_plus_tickets(self, tickets: Dict[str, dict]) -> int:
        """Guarda los tickets recibidos que sean válidos para claves propias."""
        own = {b64(k): k for k in self.plus_keys()}
        added = 0
        for kb, t in (tickets or {}).items():
            key = own.get(kb)
            if key is not None and plus_ticket.ticket_valid(t, key):
                self.plus_tickets[kb] = t
                added += 1
        # Fuera los caducados y los de claves que ya no son nuestras (salas borradas)
        self.plus_tickets = {kb: t for kb, t in self.plus_tickets.items()
                             if kb in own and plus_ticket.ticket_valid(t, own[kb])}
        self._save_plus_tickets()
        if added:
            logger.info(tr("Katphi Net Plus: %d tickets nuevos"), added)
            for f in list(self.features.values()):
                try:
                    f.on_plus_tickets()
                except Exception:
                    logger.exception(tr("Error aplicando tickets Plus en %s"), f.name)
            self.emit("status", self.status())
        return added

    def set_plus(self, active: bool) -> bool:
        """El navegador indica si la cuenta tiene Katphi Net Plus."""
        active = bool(active)
        if active != self.plus:
            self.plus = active
            logger.info("Katphi Net Plus %s", tr("activo") if active else tr("inactivo"))
            for f in list(self.features.values()):
                try:
                    f.on_plus(active)
                except Exception:
                    logger.exception(tr("Error aplicando Plus en %s"), f.name)
            self.emit("status", self.status())
        return self.plus

    def set_nickname(self, nick: str) -> None:
        self.settings.update({"nickname": (nick or "").strip()[:32]})
        self.users.nick = self.nick
        for f in self.features.values():
            f.on_nick(self.nick)
        self.users.republish()
        if self.started and self.settings.discoverable:
            self.host.spawn(self.publish_profile())

    # ── Ajustes ──────────────────────────────────────────────────────────

    def settings_dict(self) -> dict:
        d = self.settings.to_dict()
        d["_features"] = self.feature_list()
        for f in self.features.values():
            d.update(f.settings_extra())
        return d

    def update_settings(self, values: dict) -> List[str]:
        """Aplica lo que se puede en caliente; devuelve lo que necesita reinicio."""
        live = set(BASE_LIVE_SETTINGS)
        for f in self.features.values():
            live |= set(f.live_settings)
        restart = [k for k, v in values.items()
                   if getattr(self.settings, k, None) != v and k not in live]
        nick_changed = "nickname" in values and values["nickname"] != self.settings.nickname
        profile_changed = any(k in values and values[k] != getattr(self.settings, k)
                              for k in ("discoverable", "bio"))
        self.settings.update(values)
        s = self.settings
        self.host.upload.set_rate(s.upload_kbps * 1000 / 8)
        self.relay_service.enabled = s.relay_enabled and not self.tor_mode
        if nick_changed:
            self.set_nickname(values["nickname"])
        elif profile_changed and self.started:
            self.host.spawn(self.publish_profile())
        for f in self.features.values():
            f.on_settings(values)
        self.host.push_identify()
        return restart


class NodeThread:
    """Ejecuta un NetNode en un hilo con su propio bucle asyncio.

    La interfaz (Qt) llama a ``call(fn, ...)``: si ``fn`` es una corrutina se
    ejecuta en el bucle del nodo, si no, se llama dentro del bucle. Devuelve
    un concurrent.futures.Future.
    """

    def __init__(self, node_factory: Callable[[], NetNode]):
        self.node_factory = node_factory
        self.node: Optional[NetNode] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self.error: Optional[BaseException] = None

    def start(self, timeout: float = 20) -> None:
        self.thread = threading.Thread(target=self._run, name="katphi-net", daemon=True)
        self.thread.start()
        if not self._ready.wait(timeout):
            raise TimeoutError(tr("el nodo de Katphi Net no arrancó"))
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
            logger.exception(tr("No se pudo arrancar el nodo de Katphi Net"))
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
            f.set_exception(RuntimeError(tr("el nodo no está en marcha")))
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
            logger.warning(tr("Parada del nodo incompleta: %s"), e)
        self.loop.call_soon_threadsafe(self.loop.stop)
        if self.thread:
            self.thread.join(timeout)
