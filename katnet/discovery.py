"""
Entrada a la red y gestión del número de conexiones.

No hay servidor central, pero hace falta alguna "puerta" para el primer
contacto. Se prueban, por este orden:

1. Nodos recordados de sesiones anteriores (peerstore).
2. Nodos de arranque configurados (``tcp:host:puerto`` o ``id@tcp:host:puerto``).
   Pueden ser nodos comunitarios ejecutando ``headless.py``.
3. Semillas DNS: un nombre cuyos registros A/AAAA son nodos de arranque.
4. Descubrimiento en la red local por multicast UDP (sin configuración).

Después, el gestor de conexiones mantiene entre ``low`` y ``high``
conexiones: si faltan, conecta con nodos de la DHT y del peerstore; si
sobran, cierra las inactivas que ningún protocolo protege.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import json
import logging
import random
import socket
import struct
import time
from typing import List, Optional, Tuple

from . import wire
from .host import Host
from .identity import b64, parse_key, unb64

logger = logging.getLogger(__name__)

LAN_GROUP = "239.255.71.71"
LAN_PORT = 47101
DEFAULT_PORT = 47100


def parse_bootstrap(entry: str) -> Tuple[Optional[bytes], str]:
    """``host:puerto``, ``xxxx.onion:puerto`` o ``id@...``."""
    entry = entry.strip()
    peer_id = None
    if "@" in entry:
        pid_text, entry = entry.split("@", 1)
        peer_id = parse_key(pid_text)
    bare = entry.split(":", 1)[1] if entry.startswith(("tcp:", "onion:")) else entry
    if bare.rpartition(":")[0].endswith(".onion"):
        host, _, port = bare.rpartition(":")
        addr = wire.onion_addr(host, int(port))
        wire.parse_onion_addr(addr)
        return peer_id, addr
    if not entry.startswith("tcp:"):
        entry = "tcp:" + entry
    host, port = wire.parse_tcp_addr(entry)
    return peer_id, wire.tcp_addr(host, port)


class LanDiscovery(asyncio.DatagramProtocol):
    def __init__(self, host: Host):
        self.host = host
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        try:
            msg = json.loads(data.decode("utf-8"))
            if msg.get("ktv") != 1:
                return
            pid = unb64(msg["id"])
            port = int(msg["port"])
        except Exception:
            return
        if pid == self.host.peer_id or self.host.get(pid) or len(pid) != 32:
            return
        self.host.spawn(self._connect(pid, wire.tcp_addr(addr[0], port)))

    async def _connect(self, pid: bytes, addr: str) -> None:
        try:
            await self.host.connect(pid, [addr])
            logger.info(tr("Nodo encontrado en la red local: %s"), addr)
        except Exception as e:
            logger.debug(tr("No se pudo conectar con el nodo local %s: %s"), addr, e)

    def beacon(self) -> None:
        if self.transport and self.host.listen_port and not self.host.hide_direct_addrs:
            msg = json.dumps({"ktv": 1, "id": b64(self.host.peer_id),
                              "port": self.host.listen_port}).encode()
            try:
                self.transport.sendto(msg, (LAN_GROUP, LAN_PORT))
            except OSError:
                pass


class Discovery:
    def __init__(self, host: Host, dht, *, bootstrap: List[str], dns_seeds: List[str],
                 lan: bool = True, low: int = 8, high: int = 48):
        self.host = host
        self.dht = dht
        self.bootstrap_entries = list(bootstrap)
        self.dns_seeds = list(dns_seeds)
        self.lan_enabled = lan
        self.low = low
        self.high = high
        self.lan: Optional[LanDiscovery] = None
        self._lan_transport = None
        self._task: Optional[asyncio.Task] = None
        self.bootstrapped = asyncio.Event()

    async def start(self) -> None:
        if self.lan_enabled and self.host.listen_enabled:
            await self._start_lan()
        self._task = self.host.spawn(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._lan_transport:
            self._lan_transport.close()

    async def _start_lan(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind(("", LAN_PORT))
            mreq = struct.pack("4s4s", socket.inet_aton(LAN_GROUP), socket.inet_aton("0.0.0.0"))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
            sock.setblocking(False)
            self._lan_transport, self.lan = await loop.create_datagram_endpoint(
                lambda: LanDiscovery(self.host), sock=sock)
        except OSError as e:
            logger.info(tr("Descubrimiento en red local no disponible: %s"), e)

    async def _resolve_seeds(self) -> List[str]:
        loop = asyncio.get_running_loop()
        out = []
        for seed in self.dns_seeds:
            name, _, port = seed.partition(":")
            try:
                infos = await asyncio.wait_for(
                    loop.getaddrinfo(name, int(port or DEFAULT_PORT), type=socket.SOCK_STREAM), 5)
            except Exception as e:
                logger.debug(tr("Semilla DNS %s no resuelve: %s"), seed, e)
                continue
            for info in infos:
                ip, p = info[4][0], info[4][1]
                out.append(wire.tcp_addr(ip, p))
        return out

    async def bootstrap(self) -> int:
        """Conecta con nodos conocidos/configurados. Devuelve cuántos respondieron."""
        attempts = []
        for info in self.host.peerstore.candidates(8, exclude=self.host.connections):
            attempts.append(self.host.connect(info.peer_id))
        for entry in self.bootstrap_entries:
            try:
                pid, addr = parse_bootstrap(entry)
            except Exception:
                logger.warning(tr("Nodo de arranque no válido: %s"), entry)
                continue
            if self.host.tor_only and not addr.startswith("onion:"):
                logger.warning(tr("Red Tor: se ignora el nodo de arranque no onion %s"), entry)
                continue
            if pid and self.host.get(pid):
                continue
            attempts.append(self.host.connect(pid, [addr]) if pid else self.host.dial_tcp(addr))
        if not self.host.tor_only:
            for addr in await self._resolve_seeds():
                attempts.append(self.host.dial_tcp(addr))
        if self.lan:
            self.lan.beacon()
        if not attempts:
            return 0
        results = await asyncio.gather(*attempts, return_exceptions=True)
        ok = sum(1 for r in results if not isinstance(r, BaseException))
        if ok or self.host.connections:
            self.bootstrapped.set()
            try:
                await self.dht.bootstrap()
            except Exception as e:
                logger.debug(tr("Arranque de la DHT fallido: %s"), e)
        logger.info(tr("Arranque: %s/%s nodos respondieron"), ok, len(attempts))
        return ok

    async def _loop(self) -> None:
        await self.bootstrap()
        tick = 0
        while True:
            await asyncio.sleep(5)
            tick += 1
            try:
                if self.lan and tick % 3 == 0:
                    self.lan.beacon()
                n = len(self.host.connections)
                if n == 0 and tick % 4 == 0:
                    await self.bootstrap()
                elif n < self.low and tick % 2 == 0:
                    await self._fill(self.low - n)
                elif n > self.high:
                    self._trim(n - self.high)
                if self.host.connections:
                    self.bootstrapped.set()
            except Exception:
                logger.exception(tr("Error en el gestor de conexiones"))

    async def _fill(self, missing: int) -> None:
        connected = set(self.host.connections)
        pool = [p for p in self.dht.table.all() if p not in connected]
        pool += [p.peer_id for p in self.host.peerstore.candidates(missing * 2, exclude=connected)]
        random.shuffle(pool)
        tasks = [self.host.connect(pid) for pid in dict.fromkeys(pool).keys()][:missing]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _trim(self, excess: int) -> None:
        now = time.monotonic()
        idle = [c for c in self.host.connections.values()
                if not c.tags and now - c.opened > 60]
        idle.sort(key=lambda c: c.last_active)
        for conn in idle[:excess]:
            conn.close(tr("exceso de conexiones"))
