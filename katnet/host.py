"""
Host P2P: conexiones cifradas, multiplexado de protocolos y petición/respuesta.

Cada par de nodos comparte UNA conexión (TCP directa o circuito relay) por la
que viajan todos los protocolos (DHT, pubsub, vídeo, relay...). El tipo del
mensaje (``t``) decide qué manejador lo atiende.

Prioridades de envío: los mensajes de control (pequeños) adelantan siempre a
los de datos (``bulk``: trozos de vídeo, tráfico reenviado por relay), que se
trocean en tramas de 60 KB y pasan por el limitador de subida. Así un
segmento de vídeo de 300 KB no retrasa un ``have`` o un mensaje de chat.

Al conectar, cada lado envía ``id`` (identify): direcciones de escucha, la
dirección desde la que ve al otro (sirve de STUN) y capacidades. AutoNAT:
un nodo pide a otros que le llamen a su dirección pública para saber si es
alcanzable desde fuera.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import collections
import ipaddress
import logging
import random
import socket
import sys
import time
from typing import Awaitable, Callable, Dict, List, Optional, Set, Tuple

from . import wire
from .identity import KeyPair, b32, short_id, unb32
from .peerstore import Peerstore
from .ratelimit import RateMeter, TokenBucket
from .secure import HandshakeError, Pipe, SecureChannel, TcpPipe, handshake

logger = logging.getLogger(__name__)

FRAG = 60 * 1024
MAX_MESSAGE = 8 * 1024 * 1024
KIND_CTRL, KIND_FRAG, KIND_LAST = 0, 1, 2
IDENTIFY_TIMEOUT = 10.0
DIAL_TIMEOUT = 8.0
AGENT = "katphi-tv/1.0"

Handler = Callable[["Connection", dict, bytes], Awaitable[Optional[object]]]


class RequestError(Exception):
    pass


def is_public_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_global


def is_loopback(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def primary_lan_ip() -> Optional[str]:
    """IP local de la ruta por defecto (no envía nada por la red)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        ip = s.getsockname()[0]
        return None if ip.startswith("0.") else ip
    except OSError:
        return None
    finally:
        s.close()


class Connection:
    def __init__(self, host: "Host", channel: SecureChannel):
        self.host = host
        self.channel = channel
        self.peer_id: bytes = channel.remote_id
        self.outbound = channel.initiator
        self.relayed = channel.pipe.relayed
        self.remote = channel.pipe.remote
        self.info: dict = {}
        self.identified = asyncio.Event()
        self.tags: Set[str] = set()
        self.closed = False
        self.opened = time.monotonic()
        self.last_active = time.monotonic()
        self.rx = RateMeter()
        self.tx = RateMeter()
        self.bulk_bytes = 0
        self._ctrl: collections.deque = collections.deque()
        self._bulk: collections.deque = collections.deque()
        self._bulk_off = 0
        self._wake = asyncio.Event()
        self._pending: Dict[int, asyncio.Future] = {}
        self._next_id = 1
        self._rx_frag = bytearray()
        self._tasks: List[asyncio.Task] = []
        self.close_callbacks: List[Callable[["Connection"], None]] = []

    # ── API ──────────────────────────────────────────────────────────────

    @property
    def short(self) -> str:
        return short_id(self.peer_id)

    @property
    def caps(self) -> dict:
        c = self.info.get("caps")
        return c if isinstance(c, dict) else {}

    def start(self) -> None:
        self._tasks = [asyncio.ensure_future(self._reader()),
                       asyncio.ensure_future(self._writer())]

    def send(self, header: dict, payload: bytes = b"", bulk: bool = False) -> bool:
        if self.closed:
            return False
        data = wire.encode(header, payload)
        if len(data) > MAX_MESSAGE:
            raise ValueError(tr("mensaje demasiado grande"))
        if bulk or len(data) > FRAG:
            self._bulk.append(data)
            self.bulk_bytes += len(data)
        else:
            self._ctrl.append(data)
        self._wake.set()
        return True

    async def request(self, header: dict, payload: bytes = b"", timeout: float = 10.0,
                      bulk: bool = False) -> Tuple[dict, bytes]:
        if self.closed:
            raise RequestError(tr("conexión cerrada"))
        rid = self._next_id
        self._next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            self.send(dict(header, id=rid), payload, bulk)
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise RequestError(tr("{value}: sin respuesta", value=header.get('t'))) from None
        finally:
            self._pending.pop(rid, None)

    def reply(self, req: dict, header: dict, payload: bytes = b"") -> None:
        h = dict(header)
        h.setdefault("t", req["t"] + ".r")
        h["re"] = req["id"]
        self.send(h, payload, bulk=len(payload) > 16 * 1024)

    def close(self, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        if reason:
            logger.debug(tr("Cerrando conexión con %s: %s"), self.short, reason)
        self.channel.close()
        self._wake.set()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(RequestError(tr("conexión cerrada")))
        self._pending.clear()
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for t in self._tasks:
            if t is not current:
                t.cancel()
        for cb in list(self.close_callbacks):
            try:
                cb(self)
            except Exception:
                logger.exception(tr("Error en callback de cierre"))
        self.host._on_closed(self)

    # ── E/S ──────────────────────────────────────────────────────────────

    async def _writer(self) -> None:
        try:
            while not self.closed:
                if self._ctrl:
                    data = self._ctrl.popleft()
                    await self.channel.write_frame(bytes([KIND_CTRL]) + data)
                    self.tx.add(len(data))
                    self.host.tx.add(len(data))
                elif self._bulk:
                    data = self._bulk[0]
                    chunk = data[self._bulk_off:self._bulk_off + FRAG]
                    last = self._bulk_off + len(chunk) >= len(data)
                    await self.host.upload.acquire(len(chunk))
                    if self.closed:
                        return
                    await self.channel.write_frame(bytes([KIND_LAST if last else KIND_FRAG]) + chunk)
                    self.tx.add(len(chunk))
                    self.host.tx.add(len(chunk))
                    if last:
                        self._bulk.popleft()
                        self._bulk_off = 0
                        self.bulk_bytes -= len(data)
                    else:
                        self._bulk_off += len(chunk)
                else:
                    self._wake.clear()
                    await self._wake.wait()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.close(tr("error de escritura: {e}", e=e))

    async def _reader(self) -> None:
        try:
            while not self.closed:
                frame = await self.channel.read_frame()
                if not frame:
                    raise wire.ProtocolError(tr("trama vacía"))
                self.rx.add(len(frame))
                self.host.rx.add(len(frame))
                kind, body = frame[0], frame[1:]
                if kind == KIND_CTRL:
                    await self._dispatch(body)
                elif kind in (KIND_FRAG, KIND_LAST):
                    self._rx_frag += body
                    if len(self._rx_frag) > MAX_MESSAGE:
                        raise wire.ProtocolError(tr("mensaje demasiado grande"))
                    if kind == KIND_LAST:
                        data = bytes(self._rx_frag)
                        self._rx_frag = bytearray()
                        await self._dispatch(data)
                else:
                    raise wire.ProtocolError(tr("tipo de trama desconocido"))
        except asyncio.CancelledError:
            pass
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            self.close(tr("conexión cerrada por el otro extremo"))
        except Exception as e:
            self.close(tr("error de lectura: {e}", e=e))

    async def _dispatch(self, data: bytes) -> None:
        header, payload = wire.decode(data)
        self.last_active = time.monotonic()
        re = header.get("re")
        if re is not None:
            fut = self._pending.get(re)
            if fut and not fut.done():
                if header["t"] == "err":
                    fut.set_exception(RequestError(str(header.get("e", "error"))))
                else:
                    fut.set_result((header, payload))
            return
        await self.host._handle(self, header, payload)


class Host:
    def __init__(self, keypair: KeyPair, *, listen_host: str = "0.0.0.0",
                 listen_port: int = 0, peerstore: Optional[Peerstore] = None,
                 upload_kbps: float = 0, max_connections: int = 160,
                 announce_loopback: bool = False, listen: bool = True):
        self.keypair = keypair
        self.peer_id = keypair.public
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.listen_enabled = listen
        self.announce_loopback = announce_loopback
        self.peerstore = peerstore or Peerstore()
        self.upload = TokenBucket(upload_kbps * 1000 / 8)
        self.rx = RateMeter()
        self.tx = RateMeter()
        self.max_connections = max_connections
        self.connections: Dict[bytes, Connection] = {}
        self._handlers: Dict[str, Handler] = {}
        self._dialing: Dict[bytes, asyncio.Future] = {}
        self._server: Optional[asyncio.base_events.Server] = None
        self._tasks: Set[asyncio.Task] = set()
        self.on_connected: List[Callable[[Connection], None]] = []
        self.on_disconnected: List[Callable[[Connection], None]] = []
        self.caps_fn: Callable[[], dict] = dict
        self.relay_dialer: Optional[Callable[[bytes, bytes], Awaitable[Pipe]]] = None
        # Direcciones públicas conocidas
        self._observed: Dict[str, Set[bytes]] = {}
        self.public_ip: Optional[str] = None
        self.mapped_port: Optional[int] = None      # UPnP
        self.reachable: Optional[bool] = None       # AutoNAT
        self.relay_addrs: List[str] = []
        self.hide_direct_addrs = False              # modo privacidad
        # Red Tor: solo dirección onion propia y conexiones por el SOCKS de Tor.
        # Ningún otro nodo llega a conocer nuestra IP ni nosotros la suya.
        self.tor_only = False
        self.tor_socks: Optional[Tuple[str, int]] = None
        self.onion_addr: Optional[str] = None
        self.timeout_scale = 1.0
        self.started = time.time()
        self.set_handler("id", self._on_identify)
        self.set_handler("ping", self._on_ping)
        self.set_handler("autonat", self._on_autonat)

    # ── Ciclo de vida ────────────────────────────────────────────────────

    async def start(self) -> None:
        if not self.listen_enabled:
            return
        kwargs = {}
        if sys.platform != "win32" and hasattr(socket, "SO_REUSEPORT"):
            kwargs["reuse_port"] = True     # necesario para el hole punching TCP
        try:
            self._server = await asyncio.start_server(
                self._on_inbound, self.listen_host, self.listen_port, **kwargs)
        except OSError:
            if not self.listen_port:
                raise
            logger.warning(tr("Puerto %s ocupado; se usa uno libre"), self.listen_port)
            self._server = await asyncio.start_server(
                self._on_inbound, self.listen_host, 0, **kwargs)
        self.listen_port = self._server.sockets[0].getsockname()[1]
        logger.info(tr("Nodo %s escuchando en el puerto %s"), short_id(self.peer_id), self.listen_port)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for conn in list(self.connections.values()):
            conn.close("parada")
        for t in list(self._tasks):
            t.cancel()
        if self._server:
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2)
            except Exception:
                pass

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.debug(tr("Tarea terminada con error: %r"), task.exception())

    # ── Protocolos ───────────────────────────────────────────────────────

    def set_handler(self, msg_type: str, fn: Handler) -> None:
        self._handlers[msg_type] = fn

    async def _handle(self, conn: Connection, header: dict, payload: bytes) -> None:
        t = header["t"]
        fn = self._handlers.get(t)
        rid = header.get("id")
        if fn is None:
            if rid is not None:
                conn.send({"t": "err", "re": rid, "e": tr("protocolo no soportado")})
            return
        if rid is None:
            try:
                await fn(conn, header, payload)
            except Exception:
                logger.exception(tr("Error en el manejador de %s"), t)
            return
        self.spawn(self._run_request(fn, conn, header, payload))

    async def _run_request(self, fn: Handler, conn: Connection, header: dict, payload: bytes):
        try:
            res = await fn(conn, header, payload)
        except RequestError as e:
            conn.send({"t": "err", "re": header["id"], "e": str(e)})
            return
        except Exception as e:
            logger.exception("Error atendiendo %s", header["t"])
            conn.send({"t": "err", "re": header["id"], "e": tr("error interno: {name__}", name__=type(e).__name__)})
            return
        if res is None:
            res = {}
        if isinstance(res, tuple):
            h, p = res
        else:
            h, p = res, b""
        conn.reply(header, h, p)

    # ── Direcciones ──────────────────────────────────────────────────────

    def public_addr(self) -> Optional[str]:
        if self.public_ip and (self.reachable or self.mapped_port):
            return wire.tcp_addr(self.public_ip, self.mapped_port or self.listen_port)
        return None

    def listen_addrs(self) -> List[str]:
        if self.tor_only:
            return [self.onion_addr] if self.onion_addr else []
        addrs: List[str] = []
        if self.listen_enabled and self.listen_port and not self.hide_direct_addrs:
            pub = self.public_addr()
            if pub:
                addrs.append(pub)
            lan = primary_lan_ip()
            if lan and (self.listen_host in ("0.0.0.0", "", lan)):
                addrs.append(wire.tcp_addr(lan, self.listen_port))
            if self.announce_loopback or not lan:
                addrs.append(wire.tcp_addr("127.0.0.1", self.listen_port))
        addrs.extend(self.relay_addrs)
        seen = set()
        return [a for a in addrs if not (a in seen or seen.add(a))]

    def identify_msg(self, conn: Connection) -> dict:
        return {"t": "id", "listen": self.listen_addrs(),
                "obs": "" if (conn.relayed or self.tor_only) else conn.remote, "agent": AGENT,
                "caps": self.caps_fn()}

    def push_identify(self) -> None:
        for conn in list(self.connections.values()):
            conn.send(self.identify_msg(conn))

    async def _on_identify(self, conn: Connection, header: dict, payload: bytes) -> None:
        listen = [a for a in header.get("listen", []) if isinstance(a, str)][:8]
        if self.tor_only:
            # En la red Tor no se guarda ni se usa ninguna dirección IP
            listen = [a for a in listen if wire.is_onion_addr(a)]
        conn.info = {"listen": listen, "agent": str(header.get("agent", ""))[:64],
                     "caps": header.get("caps") if isinstance(header.get("caps"), dict) else {}}
        if self.tor_only:
            self.peerstore.add_addrs(conn.peer_id, listen)
            self.peerstore.get(conn.peer_id).caps = conn.info["caps"]
            conn.identified.set()
            return
        addrs = list(listen)
        # La IP desde la que nos llama + su puerto de escucha también es candidata
        if not conn.relayed and not conn.outbound and conn.remote:
            ip = conn.remote.rpartition(":")[0]
            for a in listen:
                try:
                    _, port = wire.parse_tcp_addr(a)
                except ValueError:
                    continue
                cand = wire.tcp_addr(ip.strip("[]"), port)
                if cand not in addrs:
                    addrs.append(cand)
                break
        if not conn.relayed and conn.outbound and conn.remote:
            ip, _, port = conn.remote.rpartition(":")
            if port.isdigit():
                cand = wire.tcp_addr(ip.strip("[]"), int(port))
                if cand not in addrs:
                    addrs.insert(0, cand)
        self.peerstore.add_addrs(conn.peer_id, addrs)
        self.peerstore.get(conn.peer_id).caps = conn.info["caps"]
        obs = header.get("obs")
        if isinstance(obs, str) and obs:
            self._add_observation(obs.rpartition(":")[0].strip("[]"), conn.peer_id)
        conn.identified.set()

    def _add_observation(self, ip: str, reporter: bytes) -> None:
        if not is_public_ip(ip):
            return
        voters = self._observed.setdefault(ip, set())
        voters.add(reporter)
        best = max(self._observed.items(), key=lambda kv: len(kv[1]))[0]
        if best != self.public_ip:
            logger.info(tr("IP pública observada: %s"), best)
            self.public_ip = best
            self.reachable = None

    # ── Conexiones entrantes y salientes ─────────────────────────────────

    async def _on_inbound(self, reader, writer) -> None:
        pipe = TcpPipe(reader, writer)
        if self.tor_only:
            pipe.remote = ""        # llega desde el propio Tor local
        if len(self.connections) >= self.max_connections:
            pipe.close()
            return
        try:
            await self.upgrade(pipe, initiator=False)
        except Exception as e:
            logger.debug(tr("Conexión entrante descartada (%s): %s"), pipe.remote, e)
            pipe.close()

    async def upgrade(self, pipe: Pipe, initiator: bool,
                      expected: Optional[bytes] = None) -> Connection:
        """Handshake + identify sobre un pipe ya abierto."""
        channel = await handshake(pipe, self.keypair, initiator, expected)
        if self.peerstore.is_banned(channel.remote_id):
            channel.close()
            raise HandshakeError(tr("nodo bloqueado"))
        conn = Connection(self, channel)
        conn.start()
        conn.send(self.identify_msg(conn))
        try:
            await asyncio.wait_for(conn.identified.wait(), IDENTIFY_TIMEOUT * self.timeout_scale)
        except asyncio.TimeoutError:
            conn.close(tr("sin identify"))
            raise HandshakeError(tr("el nodo no se identificó")) from None
        if conn.closed:
            raise HandshakeError(tr("conexión cerrada al identificar"))
        return self._register(conn)

    def _better(self, a: Connection, b: Connection) -> Connection:
        """Regla determinista (los dos extremos eligen la misma) para
        quedarse con una sola conexión entre dos nodos."""
        if a.relayed != b.relayed:
            return b if a.relayed else a
        low = min(self.peer_id, a.peer_id)
        a_init = self.peer_id if a.outbound else a.peer_id
        b_init = self.peer_id if b.outbound else b.peer_id
        if (a_init == low) != (b_init == low):
            return a if a_init == low else b
        return a

    def _register(self, conn: Connection) -> Connection:
        existing = self.connections.get(conn.peer_id)
        if existing is not None and not existing.closed:
            keep = self._better(existing, conn)
            drop = conn if keep is existing else existing
            if keep is conn:
                self.connections[conn.peer_id] = conn
                conn.tags |= existing.tags
                self._fire(self.on_connected, conn, replaced=True)
            # Cerrar con algo de margen deja terminar respuestas en vuelo
            asyncio.get_running_loop().call_later(5, drop.close, tr("conexión duplicada"))
            return keep
        self.connections[conn.peer_id] = conn
        self.peerstore.mark_ok(conn.peer_id)
        logger.debug(tr("Conectado con %s (%s%s)"), conn.short, conn.remote or "relay",
                     tr(", saliente") if conn.outbound else "")
        self._fire(self.on_connected, conn)
        return conn

    def _fire(self, callbacks, conn, replaced=False):
        for cb in list(callbacks):
            try:
                cb(conn)
            except Exception:
                logger.exception(tr("Error en callback de conexión"))

    def _on_closed(self, conn: Connection) -> None:
        if self.connections.get(conn.peer_id) is conn:
            del self.connections[conn.peer_id]
            self._fire(self.on_disconnected, conn)

    def get(self, peer_id: bytes) -> Optional[Connection]:
        conn = self.connections.get(peer_id)
        return conn if conn and not conn.closed else None

    async def dial_tcp(self, addr: str, expected: Optional[bytes] = None,
                       timeout: Optional[float] = None) -> Connection:
        """Conecta a una dirección ``tcp:`` u ``onion:``."""
        timeout = timeout or DIAL_TIMEOUT * self.timeout_scale
        if addr.startswith("onion:"):
            if self.tor_socks is None:
                raise ConnectionError(tr("Tor no está disponible"))
            from .tor import socks_connect
            host, port = wire.parse_onion_addr(addr)
            # Circuitos distintos por destino (aislamiento por credenciales SOCKS)
            isolation = expected.hex()[:16] if expected else host[:16]
            reader, writer = await socks_connect(self.tor_socks, host, port, timeout, isolation)
        else:
            if self.tor_only:
                raise ConnectionError(tr("en la red Tor no se conecta a direcciones IP"))
            host, port = wire.parse_tcp_addr(addr)
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        pipe = TcpPipe(reader, writer)
        if self.tor_only:
            pipe.remote = ""
        try:
            return await self.upgrade(pipe, initiator=True, expected=expected)
        except Exception:
            pipe.close()
            raise

    async def dial_relay(self, relay_id: bytes, target: bytes) -> Connection:
        if self.relay_dialer is None:
            raise ConnectionError(tr("relay no disponible"))
        pipe = await self.relay_dialer(relay_id, target)
        try:
            return await self.upgrade(pipe, initiator=True, expected=target)
        except Exception:
            pipe.close()
            raise

    async def connect(self, peer_id: bytes, addrs: Optional[List[str]] = None,
                      timeout: Optional[float] = None) -> Connection:
        timeout = max(timeout or 0, DIAL_TIMEOUT * 2 * self.timeout_scale)
        if peer_id == self.peer_id:
            raise ConnectionError(tr("no se puede conectar con uno mismo"))
        conn = self.get(peer_id)
        if conn:
            return conn
        if self.peerstore.is_banned(peer_id):
            raise ConnectionError(tr("nodo bloqueado"))
        if addrs:
            self.peerstore.add_addrs(peer_id, addrs)
        pending = self._dialing.get(peer_id)
        if pending is None:
            pending = asyncio.ensure_future(self._dial(peer_id))
            self._dialing[peer_id] = pending
            pending.add_done_callback(lambda f, p=peer_id: self._dial_done(p, f))
        return await asyncio.wait_for(asyncio.shield(pending), timeout)

    def _dial_done(self, peer_id: bytes, fut: asyncio.Future) -> None:
        self._dialing.pop(peer_id, None)
        # Quien esperaba (wait_for + shield) pudo irse por tiempo o al apagar el
        # nodo: se recoge la excepción para que asyncio no avise de una
        # "Task exception was never retrieved".
        if not fut.cancelled() and fut.exception() is not None:
            logger.debug(tr("Conexión con %s fallida: %s"), short_id(peer_id), fut.exception())

    async def _dial(self, peer_id: bytes) -> Connection:
        addrs = self.peerstore.addrs(peer_id)
        tcp = [a for a in addrs if a.startswith("tcp:")]
        relays = [a for a in addrs if wire.is_relay_addr(a)]
        own = set(self.listen_addrs())
        tcp = [a for a in tcp if a not in own]
        if self.tor_only:
            tcp = [a for a in addrs if a.startswith("onion:") and a not in own]
            relays = []
        elif self.hide_direct_addrs:
            # Modo privacidad: no revelar nuestra IP llamando directamente
            tcp = []
        errors = []
        if tcp:
            try:
                return await self._dial_parallel(peer_id, tcp)
            except Exception as e:
                errors.append(str(e))
        for addr in relays:
            try:
                relay_id = unb32(addr.split(":", 1)[1])
            except Exception:
                continue
            if relay_id in (self.peer_id, peer_id):
                continue
            try:
                return await self.dial_relay(relay_id, peer_id)
            except Exception as e:
                errors.append(f"relay {short_id(relay_id)}: {e}")
        self.peerstore.mark_failure(peer_id)
        raise ConnectionError(tr("no se pudo conectar con {value}: ", value=short_id(peer_id))
                              + ("; ".join(errors) or tr("sin direcciones")))

    async def _dial_parallel(self, peer_id: bytes, addrs: List[str]) -> Connection:
        """Happy eyeballs: lanza los intentos escalonados y gana el primero."""
        tasks: List[asyncio.Task] = []
        last_error: Optional[BaseException] = None
        try:
            for i, addr in enumerate(addrs[:6]):
                tasks.append(asyncio.ensure_future(self.dial_tcp(addr, expected=peer_id)))
                done, _ = await asyncio.wait(tasks, timeout=0.25 if i < len(addrs) - 1 else None,
                                             return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    if t.exception() is None:
                        return t.result()
                    last_error = t.exception()
                    tasks.remove(t)
            while tasks:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    tasks.remove(t)
                    if t.exception() is None:
                        return t.result()
                    last_error = t.exception()
            raise ConnectionError(str(last_error) if last_error else tr("sin direcciones"))
        finally:
            for t in tasks:
                t.cancel()

    # ── ping y AutoNAT ───────────────────────────────────────────────────

    async def _on_ping(self, conn, header, payload):
        return {"t": "pong"}

    async def ping(self, conn: Connection) -> float:
        t0 = time.monotonic()
        await conn.request({"t": "ping"}, timeout=10)
        rtt = time.monotonic() - t0
        conn.info["rtt"] = rtt
        return rtt

    async def _on_autonat(self, conn: Connection, header: dict, payload: bytes):
        """Llamar al solicitante a la dirección que dice tener. Solo se
        aceptan direcciones con la IP desde la que nos habla (no se puede
        usar para que ataquemos a terceros)."""
        if conn.relayed or not conn.remote or self.tor_only:
            return {"ok": None}
        src_ip = conn.remote.rpartition(":")[0].strip("[]")
        for addr in header.get("addrs", [])[:2]:
            try:
                ip, port = wire.parse_tcp_addr(addr)
            except (ValueError, TypeError):
                continue
            if ip != src_ip:
                continue
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), 5)
            except Exception:
                continue
            pipe = TcpPipe(reader, writer)
            try:
                await handshake(pipe, self.keypair, True, expected=conn.peer_id, timeout=5)
                return {"ok": addr}
            except Exception:
                continue
            finally:
                pipe.close()
        return {"ok": None}

    async def check_reachability(self) -> Optional[bool]:
        """Pregunta a hasta 3 nodos si nos pueden llamar desde fuera."""
        if not self.listen_enabled or not self.public_ip or self.tor_only:
            return self.reachable
        cand = wire.tcp_addr(self.public_ip, self.mapped_port or self.listen_port)
        conns = [c for c in self.connections.values() if not c.relayed and c.remote
                 and is_public_ip(c.remote.rpartition(":")[0].strip("[]"))]
        random.shuffle(conns)
        ok = fail = 0
        for conn in conns[:3]:
            try:
                h, _ = await conn.request({"t": "autonat", "addrs": [cand]}, timeout=15)
            except Exception:
                continue
            if h.get("ok"):
                ok += 1
                break
            fail += 1
        if ok:
            changed = self.reachable is not True
            self.reachable = True
        elif fail >= 2:
            changed = self.reachable is not False
            self.reachable = False
        else:
            changed = False
        if changed:
            logger.info(tr("Alcanzable desde Internet: %s"), self.reachable)
            self.push_identify()
        return self.reachable
