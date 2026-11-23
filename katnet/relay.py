"""
Relay de circuitos y hole punching (equivalentes a circuit relay v2 y DCUtR).

Un nodo detrás de NAT no recibe conexiones. Para que se le pueda llamar:

1. Reserva plaza en uno o dos nodos públicos con el relay activado
   (``relay.reserve``) y anuncia la dirección ``relay:<id del relay>``.
2. Quien quiera conectar pide al relay un circuito (``relay.connect``). El
   relay avisa al destino (``relay.incoming``) y desde ese momento reenvía
   los bytes en los dos sentidos (``relay.data``). El handshake cifrado va
   DENTRO del circuito: el relay no puede leer ni alterar el contenido.
3. Control de flujo por créditos (``relay.ack``): cada extremo tiene como
   mucho WINDOW bytes sin confirmar, así el relay nunca acumula memoria.

Con la conexión relayada abierta, los dos extremos intentan una conexión TCP
directa a la vez (apertura simultánea, ``dcutr.*``). Si funciona, el host se
queda con la directa y cierra la del relay.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import itertools
import logging
import random
import socket
import sys
import time
from typing import Dict, List, Optional, Tuple

from . import wire
from .host import Connection, Host, is_public_ip
from .identity import b32, b64, short_id, unb64
from .secure import Pipe, TcpPipe

logger = logging.getLogger(__name__)

WINDOW = 512 * 1024
CHUNK = 32 * 1024
RESERVATION_TTL = 30 * 60
MAX_CIRCUITS = 64
MAX_RESERVATIONS = 128


class RelayPipe(Pipe):
    relayed = True

    def __init__(self, client: "RelayClient", conn: Connection, cid: int):
        self.client = client
        self.conn = conn
        self.cid = cid
        self.remote = ""
        self._buf = bytearray()
        self._data = asyncio.Event()
        self._eof = False
        self._out = bytearray()
        self._credits = WINDOW
        self._credit = asyncio.Event()
        self._consumed = 0
        self._lock = asyncio.Lock()

    @property
    def relay_id(self) -> bytes:
        return self.conn.peer_id

    def feed(self, data: bytes) -> None:
        self._buf += data
        self._data.set()

    def add_credits(self, n: int) -> None:
        self._credits += n
        self._credit.set()

    def eof(self) -> None:
        self._eof = True
        self._data.set()
        self._credit.set()

    async def readexactly(self, n: int) -> bytes:
        while len(self._buf) < n:
            if self._eof:
                raise asyncio.IncompleteReadError(bytes(self._buf), n)
            self._data.clear()
            await self._data.wait()
        data = bytes(self._buf[:n])
        del self._buf[:n]
        self._consumed += n
        if self._consumed >= WINDOW // 4:
            self.conn.send({"t": "relay.ack", "c": self.cid, "n": self._consumed})
            self._consumed = 0
        return data

    def write(self, data: bytes) -> None:
        if self._eof:
            raise ConnectionError(tr("circuito cerrado"))
        self._out += data

    async def drain(self) -> None:
        async with self._lock:
            while self._out:
                if self._eof or self.conn.closed:
                    raise ConnectionError(tr("circuito cerrado"))
                if self._credits <= 0:
                    self._credit.clear()
                    await self._credit.wait()
                    continue
                n = min(len(self._out), self._credits, CHUNK)
                chunk = bytes(self._out[:n])
                del self._out[:n]
                self._credits -= n
                self.conn.send({"t": "relay.data", "c": self.cid}, chunk, bulk=True)

    def close(self) -> None:
        if not self._eof:
            self.conn.send({"t": "relay.close", "c": self.cid})
        self.eof()
        self.client.pipes.pop((self.conn.peer_id, self.cid), None)


class Circuit:
    __slots__ = ("cid", "a", "b", "inflight", "created", "bytes")

    def __init__(self, cid: int, a: Connection, b: Connection):
        self.cid = cid
        self.a = a
        self.b = b
        self.inflight = {a.peer_id: 0, b.peer_id: 0}   # bytes enviados por cada lado sin confirmar
        self.created = time.time()
        self.bytes = 0

    def other(self, conn: Connection) -> Optional[Connection]:
        if conn is self.a or conn.peer_id == self.a.peer_id:
            return self.b
        if conn is self.b or conn.peer_id == self.b.peer_id:
            return self.a
        return None


class RelayService:
    """Lado servidor: solo en nodos alcanzables y con el relay activado."""

    def __init__(self, host: Host, enabled: bool = True, max_circuits: int = MAX_CIRCUITS):
        self.host = host
        self.enabled = enabled
        self.max_circuits = max_circuits
        self.reservations: Dict[bytes, float] = {}
        self.circuits: Dict[int, Circuit] = {}
        self._ids = itertools.count(random.randint(1, 1 << 30))
        host.set_handler("relay.reserve", self._on_reserve)
        host.set_handler("relay.connect", self._on_connect)
        host.on_disconnected.append(self._on_disconnected)

    @property
    def active(self) -> bool:
        return self.enabled and self.host.listen_enabled

    async def _on_reserve(self, conn: Connection, header: dict, payload: bytes):
        now = time.time()
        for pid in [p for p, exp in self.reservations.items() if exp < now]:
            del self.reservations[pid]
        if not self.active or conn.relayed:
            raise_err(tr("relay no disponible"))
        if conn.peer_id not in self.reservations and len(self.reservations) >= MAX_RESERVATIONS:
            raise_err(tr("relay lleno"))
        self.reservations[conn.peer_id] = now + RESERVATION_TTL
        conn.tags.add("relay-reservation")
        return {"ok": True, "ttl": RESERVATION_TTL}

    async def _on_connect(self, conn: Connection, header: dict, payload: bytes):
        if not self.active:
            raise_err(tr("relay no disponible"))
        target = unb64(header.get("target", ""))
        if self.reservations.get(target, 0) < time.time():
            raise_err(tr("el destino no tiene reserva en este relay"))
        dst = self.host.get(target)
        if dst is None or dst.relayed:
            raise_err(tr("destino no conectado"))
        if len(self.circuits) >= self.max_circuits:
            raise_err(tr("demasiados circuitos"))
        cid = next(self._ids)
        circuit = Circuit(cid, conn, dst)
        self.circuits[cid] = circuit
        try:
            h, _ = await dst.request({"t": "relay.incoming", "from": b64(conn.peer_id), "c": cid},
                                     timeout=10)
            if not h.get("ok"):
                raise_err(tr("el destino rechazó el circuito"))
        except Exception:
            self.circuits.pop(cid, None)
            raise
        return {"ok": True, "c": cid}

    def forward(self, conn: Connection, header: dict, payload: bytes) -> bool:
        """Reenvía relay.data/ack/close. Devuelve False si no es un circuito nuestro."""
        circuit = self.circuits.get(header.get("c"))
        if circuit is None:
            return False
        other = circuit.other(conn)
        if other is None:
            return False
        t = header["t"]
        if t == "relay.data":
            sent = circuit.inflight.get(conn.peer_id, 0) + len(payload)
            if sent > WINDOW * 2:
                logger.debug(tr("Circuito %s excede la ventana; se cierra"), circuit.cid)
                self._close_circuit(circuit)
                return True
            circuit.inflight[conn.peer_id] = sent
            circuit.bytes += len(payload)
            other.send({"t": "relay.data", "c": circuit.cid}, payload, bulk=True)
        elif t == "relay.ack":
            n = int(header.get("n", 0))
            circuit.inflight[other.peer_id] = max(0, circuit.inflight.get(other.peer_id, 0) - n)
            other.send({"t": "relay.ack", "c": circuit.cid, "n": n})
        elif t == "relay.close":
            other.send({"t": "relay.close", "c": circuit.cid})
            self.circuits.pop(circuit.cid, None)
        return True

    def _close_circuit(self, circuit: Circuit) -> None:
        self.circuits.pop(circuit.cid, None)
        for c in (circuit.a, circuit.b):
            c.send({"t": "relay.close", "c": circuit.cid})

    def _on_disconnected(self, conn: Connection) -> None:
        self.reservations.pop(conn.peer_id, None)
        for circuit in list(self.circuits.values()):
            if circuit.a.peer_id == conn.peer_id or circuit.b.peer_id == conn.peer_id:
                other = circuit.other(conn)
                self.circuits.pop(circuit.cid, None)
                if other is not None and not other.closed:
                    other.send({"t": "relay.close", "c": circuit.cid})


def raise_err(msg: str):
    from .host import RequestError
    raise RequestError(msg)


class RelayClient:
    """Lado cliente: abrir circuitos, aceptar entrantes y mantener reservas."""

    def __init__(self, host: Host, service: RelayService):
        self.host = host
        self.service = service
        self.pipes: Dict[Tuple[bytes, int], RelayPipe] = {}
        self.reserved: Dict[bytes, float] = {}
        self.want_reservations = False
        self._task: Optional[asyncio.Task] = None
        host.relay_dialer = self.dial
        host.set_handler("relay.incoming", self._on_incoming)
        host.set_handler("relay.data", self._on_relay_msg)
        host.set_handler("relay.ack", self._on_relay_msg)
        host.set_handler("relay.close", self._on_relay_msg)
        host.on_disconnected.append(self._on_disconnected)

    def start(self) -> None:
        self._task = self.host.spawn(self._maintain())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def dial(self, relay_id: bytes, target: bytes) -> Pipe:
        conn = await self.host.connect(relay_id)
        if conn.relayed:
            raise ConnectionError(tr("no se encadenan relays"))
        h, _ = await conn.request({"t": "relay.connect", "target": b64(target)}, timeout=15)
        pipe = RelayPipe(self, conn, int(h["c"]))
        self.pipes[(conn.peer_id, pipe.cid)] = pipe
        return pipe

    async def _on_incoming(self, conn: Connection, header: dict, payload: bytes):
        if conn.peer_id not in self.reserved:
            return {"ok": False}
        remote = unb64(header.get("from", ""))
        cid = int(header["c"])
        pipe = RelayPipe(self, conn, cid)
        self.pipes[(conn.peer_id, cid)] = pipe
        self.host.spawn(self._accept(pipe, remote))
        return {"ok": True}

    async def _accept(self, pipe: RelayPipe, remote: bytes) -> None:
        try:
            await self.host.upgrade(pipe, initiator=False, expected=remote)
        except Exception as e:
            logger.debug(tr("Circuito entrante fallido: %s"), e)
            pipe.close()

    async def _on_relay_msg(self, conn: Connection, header: dict, payload: bytes) -> None:
        pipe = self.pipes.get((conn.peer_id, header.get("c")))
        if pipe is not None:
            t = header["t"]
            if t == "relay.data":
                pipe.feed(payload)
            elif t == "relay.ack":
                pipe.add_credits(int(header.get("n", 0)))
            else:
                self.pipes.pop((conn.peer_id, pipe.cid), None)
                pipe.eof()
            return
        self.service.forward(conn, header, payload)

    def _on_disconnected(self, conn: Connection) -> None:
        for key in [k for k in self.pipes if k[0] == conn.peer_id]:
            self.pipes.pop(key).eof()
        if self.reserved.pop(conn.peer_id, None) is not None:
            self._update_addrs()

    def _update_addrs(self) -> None:
        addrs = [f"relay:{b32(pid)}" for pid in self.reserved]
        if addrs != self.host.relay_addrs:
            self.host.relay_addrs = addrs
            self.host.push_identify()

    async def reserve(self, relay_id: bytes) -> bool:
        try:
            conn = await self.host.connect(relay_id)
            if conn.relayed:
                return False
            h, _ = await conn.request({"t": "relay.reserve"}, timeout=10)
        except Exception as e:
            logger.debug(tr("Reserva en %s fallida: %s"), short_id(relay_id), e)
            return False
        if not h.get("ok"):
            return False
        conn.tags.add("relay")
        self.reserved[relay_id] = time.time() + int(h.get("ttl", RESERVATION_TTL))
        self._update_addrs()
        logger.info(tr("Reserva de relay en %s"), short_id(relay_id))
        return True

    def relay_candidates(self) -> List[bytes]:
        out = []
        for conn in self.host.connections.values():
            caps = conn.caps
            if conn.relayed or not caps.get("relay") or not caps.get("reach"):
                continue
            out.append(conn.peer_id)
        random.shuffle(out)
        return out

    async def _maintain(self) -> None:
        while True:
            try:
                now = time.time()
                if self.want_reservations:
                    for pid, exp in list(self.reserved.items()):
                        if exp - now < RESERVATION_TTL / 3:
                            await self.reserve(pid)
                    for pid in self.relay_candidates():
                        if len(self.reserved) >= 2:
                            break
                        if pid not in self.reserved:
                            await self.reserve(pid)
                elif self.reserved:
                    self.reserved.clear()
                    self._update_addrs()
            except Exception:
                logger.exception(tr("Error manteniendo reservas de relay"))
            await asyncio.sleep(10)


class HolePuncher:
    """DCUtR: de conexión relayada a conexión directa por apertura simultánea TCP."""

    def __init__(self, host: Host, enabled: bool = True):
        self.host = host
        self.enabled = enabled and sys.platform != "win32" and hasattr(socket, "SO_REUSEPORT")
        self._attempted: Dict[bytes, float] = {}
        host.set_handler("dcutr.connect", self._on_connect)
        host.set_handler("dcutr.sync", self._on_sync)
        host.on_connected.append(self._on_connected)
        self._remote_addrs: Dict[bytes, List[str]] = {}

    def _my_addrs(self) -> List[str]:
        if not self.host.public_ip or self.host.hide_direct_addrs:
            return []
        return [wire.tcp_addr(self.host.public_ip, self.host.listen_port)]

    def _on_connected(self, conn: Connection) -> None:
        if (self.enabled and conn.relayed and conn.outbound and self._my_addrs()
                and time.time() - self._attempted.get(conn.peer_id, 0) > 300):
            self._attempted[conn.peer_id] = time.time()
            self.host.spawn(self._initiate(conn))

    async def _initiate(self, conn: Connection) -> None:
        await asyncio.sleep(0.5)
        try:
            t0 = time.monotonic()
            h, _ = await conn.request({"t": "dcutr.connect", "addrs": self._my_addrs()}, timeout=10)
            rtt = time.monotonic() - t0
            addrs = [a for a in h.get("addrs", []) if isinstance(a, str)]
            if not addrs:
                return
            conn.send({"t": "dcutr.sync"})
            await asyncio.sleep(rtt / 2)
            await self._punch(conn.peer_id, addrs)
        except Exception as e:
            logger.debug(tr("Hole punching con %s fallido: %s"), conn.short, e)

    async def _on_connect(self, conn: Connection, header: dict, payload: bytes):
        if not self.enabled or not conn.relayed:
            return {"addrs": []}
        self._remote_addrs[conn.peer_id] = [a for a in header.get("addrs", [])
                                            if isinstance(a, str)][:2]
        return {"addrs": self._my_addrs()}

    async def _on_sync(self, conn: Connection, header: dict, payload: bytes) -> None:
        addrs = self._remote_addrs.pop(conn.peer_id, [])
        if addrs:
            self.host.spawn(self._punch(conn.peer_id, addrs))

    async def _punch(self, peer_id: bytes, addrs: List[str]) -> None:
        loop = asyncio.get_running_loop()
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            current = self.host.get(peer_id)
            if current and not current.relayed:
                return
            for addr in addrs:
                try:
                    ip, port = wire.parse_tcp_addr(addr)
                except ValueError:
                    continue
                if not is_public_ip(ip):
                    continue
                family = socket.AF_INET6 if ":" in ip else socket.AF_INET
                sock = socket.socket(family, socket.SOCK_STREAM)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                    sock.bind(("::" if family == socket.AF_INET6 else "0.0.0.0",
                               self.host.listen_port))
                    sock.setblocking(False)
                    await asyncio.wait_for(loop.sock_connect(sock, (ip, port)), 1.5)
                except Exception:
                    sock.close()
                    continue
                reader, writer = await asyncio.open_connection(sock=sock)
                pipe = TcpPipe(reader, writer)
                try:
                    conn = await self.host.upgrade(pipe, initiator=True, expected=peer_id)
                    logger.info(tr("Hole punching con %s: conexión directa"), conn.short)
                    return
                except Exception as e:
                    logger.debug(tr("Handshake tras hole punching fallido: %s"), e)
                    pipe.close()
            await asyncio.sleep(0.3)
