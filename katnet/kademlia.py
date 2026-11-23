"""
DHT Kademlia.

Sirve para dos cosas:

- Proveedores: "quién tiene la sala X". Cada espectador se anuncia como
  proveedor de la clave del enjambre de la sala; quien llega pregunta y
  obtiene a qué nodos conectarse.
- Registros firmados: el anuncio de cada sala se guarda bajo
  SHA-256("room:" ‖ clave de la sala), así se puede entrar a una sala por su
  ID aunque el anuncio aún no haya llegado por pubsub. Un validador por
  espacio de nombres (``ns``) comprueba la firma y gana el ``seq`` más alto.

Distancia XOR sobre SHA-256 del ID de nodo, k=20, α=3.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import collections
import json
import logging
import os
import random
import time
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from .host import Connection, Host
from .identity import b64, dht_key, unb64

logger = logging.getLogger(__name__)

K = 20
ALPHA = 3
QUERY_TIMEOUT = 6.0
PROVIDER_TTL = 15 * 60
RECORD_TTL = 30 * 60
MAX_PROVIDERS_PER_KEY = 200
MAX_KEYS = 20000
MAX_RECORD_BYTES = 8 * 1024


def distance(a: bytes, b: bytes) -> int:
    return int.from_bytes(a, "big") ^ int.from_bytes(b, "big")


def encode_peer(peer_id: bytes, addrs: Iterable[str]) -> dict:
    return {"id": b64(peer_id), "a": list(addrs)[:6]}


def decode_peer(obj) -> Optional[Tuple[bytes, List[str]]]:
    try:
        pid = unb64(obj["id"])
        addrs = [a for a in obj.get("a", []) if isinstance(a, str) and len(a) < 120][:6]
        if len(pid) != 32:
            return None
        return pid, addrs
    except Exception:
        return None


class RoutingTable:
    def __init__(self, self_id: bytes):
        self.self_key = dht_key(self_id)
        self.buckets: List[collections.OrderedDict] = [collections.OrderedDict() for _ in range(256)]

    def _index(self, peer_id: bytes) -> int:
        d = distance(self.self_key, dht_key(peer_id))
        return max(0, d.bit_length() - 1)

    def update(self, peer_id: bytes, is_alive: Callable[[bytes], bool]) -> None:
        bucket = self.buckets[self._index(peer_id)]
        if peer_id in bucket:
            bucket.move_to_end(peer_id)
            return
        if len(bucket) >= K:
            # Se reemplaza el más antiguo solo si ya no responde
            oldest = next(iter(bucket))
            if is_alive(oldest):
                return
            del bucket[oldest]
        bucket[peer_id] = time.time()

    def remove(self, peer_id: bytes) -> None:
        self.buckets[self._index(peer_id)].pop(peer_id, None)

    def __contains__(self, peer_id: bytes) -> bool:
        return peer_id in self.buckets[self._index(peer_id)]

    def __len__(self) -> int:
        return sum(len(b) for b in self.buckets)

    def all(self) -> List[bytes]:
        return [p for b in self.buckets for p in b]

    def closest(self, key: bytes, n: int = K) -> List[bytes]:
        return sorted(self.all(), key=lambda p: distance(key, dht_key(p)))[:n]


class DHT:
    def __init__(self, host: Host):
        self.host = host
        self.table = RoutingTable(host.peer_id)
        self.providers: Dict[bytes, Dict[bytes, Tuple[List[str], float]]] = {}
        self.records: Dict[bytes, Tuple[dict, float]] = {}
        self.validators: Dict[str, Callable[[bytes, dict], bool]] = {}
        self._provided: Dict[bytes, float] = {}
        self._task: Optional[asyncio.Task] = None
        host.set_handler("kad.find_node", self._on_find_node)
        host.set_handler("kad.get_providers", self._on_get_providers)
        host.set_handler("kad.add_provider", self._on_add_provider)
        host.set_handler("kad.put", self._on_put)
        host.set_handler("kad.get", self._on_get)
        host.on_connected.append(self._on_connected)
        host.on_disconnected.append(self._on_disconnected)

    def start(self) -> None:
        self._task = self.host.spawn(self._maintenance())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()

    # ── Tabla de rutas ───────────────────────────────────────────────────

    def _is_server(self, conn: Connection) -> bool:
        """Solo entran en la tabla nodos a los que se puede llamar."""
        caps = conn.caps
        if caps.get("dht") is False:
            return False
        listen = conn.info.get("listen", [])
        return any(a.startswith(("tcp:", "relay:", "onion:")) for a in listen)

    def _on_connected(self, conn: Connection) -> None:
        if self._is_server(conn):
            self.table.update(conn.peer_id, lambda p: self.host.get(p) is not None)

    def _on_disconnected(self, conn: Connection) -> None:
        # Se conserva en la tabla: estar desconectado no es estar caído
        pass

    def add_peer(self, peer_id: bytes, addrs: List[str]) -> None:
        if peer_id == self.host.peer_id:
            return
        if addrs:
            self.host.peerstore.add_addrs(peer_id, addrs)
        self.table.update(peer_id, lambda p: self.host.get(p) is not None)

    def _peers_for(self, ids: Iterable[bytes]) -> List[dict]:
        out = []
        for pid in ids:
            addrs = self.host.peerstore.addrs(pid)
            if addrs:
                out.append(encode_peer(pid, addrs))
        return out

    # ── Manejadores ──────────────────────────────────────────────────────

    def _key(self, header: dict) -> bytes:
        key = unb64(header.get("key", ""))
        if len(key) != 32:
            raise ValueError(tr("clave no válida"))
        return key

    async def _on_find_node(self, conn, header, payload):
        key = self._key(header)
        closer = [p for p in self.table.closest(key, K + 1) if p != conn.peer_id][:K]
        return {"peers": self._peers_for(closer)}

    async def _on_get_providers(self, conn, header, payload):
        key = self._key(header)
        now = time.time()
        provs = [(pid, addrs) for pid, (addrs, exp) in self.providers.get(key, {}).items()
                 if exp > now]
        random.shuffle(provs)
        closer = [p for p in self.table.closest(key, K + 1) if p != conn.peer_id][:K]
        return {"providers": [encode_peer(p, a) for p, a in provs[:K]],
                "peers": self._peers_for(closer)}

    async def _on_add_provider(self, conn, header, payload):
        key = self._key(header)
        # El proveedor es siempre quien envía: no se puede anunciar a otro
        addrs = [a for a in header.get("a", []) if isinstance(a, str) and len(a) < 120][:6]
        if not addrs:
            addrs = self.host.peerstore.addrs(conn.peer_id)
        if not addrs:
            return {"ok": False}
        self._store_provider(key, conn.peer_id, addrs)
        return {"ok": True}

    def _store_provider(self, key: bytes, peer_id: bytes, addrs: List[str]) -> None:
        if key not in self.providers and len(self.providers) >= MAX_KEYS:
            return
        provs = self.providers.setdefault(key, {})
        if peer_id not in provs and len(provs) >= MAX_PROVIDERS_PER_KEY:
            oldest = min(provs.items(), key=lambda kv: kv[1][1])[0]
            del provs[oldest]
        provs[peer_id] = (addrs, time.time() + PROVIDER_TTL)

    def _validate(self, key: bytes, record) -> bool:
        if not isinstance(record, dict):
            return False
        fn = self.validators.get(record.get("ns", ""))
        try:
            return bool(fn and fn(key, record))
        except Exception:
            return False

    def _store_record(self, key: bytes, record: dict) -> bool:
        current = self.records.get(key)
        if current and current[0].get("seq", 0) >= record.get("seq", 0):
            return False
        if key not in self.records and len(self.records) >= MAX_KEYS:
            return False
        self.records[key] = (record, time.time() + RECORD_TTL)
        return True

    async def _on_put(self, conn, header, payload):
        key = self._key(header)
        if len(payload) > MAX_RECORD_BYTES:
            return {"ok": False}
        try:
            record = json.loads(payload.decode("utf-8"))
        except Exception:
            return {"ok": False}
        if not self._validate(key, record):
            return {"ok": False}
        self._store_record(key, record)
        return {"ok": True}

    async def _on_get(self, conn, header, payload):
        key = self._key(header)
        closer = [p for p in self.table.closest(key, K + 1) if p != conn.peer_id][:K]
        rec = self.records.get(key)
        body = json.dumps(rec[0]).encode() if rec and rec[1] > time.time() else b""
        return {"peers": self._peers_for(closer), "found": bool(body)}, body

    # ── Búsqueda iterativa ───────────────────────────────────────────────

    async def _query(self, peer_id: bytes, header: dict) -> Optional[Tuple[dict, bytes]]:
        try:
            t = QUERY_TIMEOUT * self.host.timeout_scale
            conn = await self.host.connect(peer_id, timeout=t)
            return await conn.request(header, timeout=t)
        except Exception as e:
            logger.debug(tr("Consulta DHT a %s fallida: %s"), b64(peer_id)[:8], e)
            if self.host.get(peer_id) is None:
                self.table.remove(peer_id)
            return None

    async def _iterate(self, key: bytes, header: dict,
                       on_result: Callable[[bytes, dict, bytes], bool]) -> List[bytes]:
        """Búsqueda de Kademlia. ``on_result`` devuelve True para parar."""
        seen: Set[bytes] = {self.host.peer_id}
        shortlist = [p for p in self.table.closest(key, K)]
        seen.update(shortlist)
        queried: Set[bytes] = set()
        responded: List[bytes] = []
        stop = False
        while not stop:
            shortlist.sort(key=lambda p: distance(key, dht_key(p)))
            pending = [p for p in shortlist[:K] if p not in queried][:ALPHA]
            if not pending:
                break
            queried.update(pending)
            results = await asyncio.gather(*(self._query(p, header) for p in pending))
            for pid, res in zip(pending, results):
                if res is None:
                    shortlist.remove(pid)
                    continue
                h, body = res
                responded.append(pid)
                for obj in h.get("peers", []):
                    dec = decode_peer(obj)
                    if not dec or dec[0] in seen:
                        continue
                    seen.add(dec[0])
                    self.host.peerstore.add_addrs(dec[0], dec[1])
                    shortlist.append(dec[0])
                if on_result(pid, h, body):
                    stop = True
        responded.sort(key=lambda p: distance(key, dht_key(p)))
        return responded[:K]

    async def find_node(self, key: bytes) -> List[bytes]:
        return await self._iterate(key, {"t": "kad.find_node", "key": b64(key)},
                                   lambda *_: False)

    async def provide(self, key: bytes, addrs: Optional[List[str]] = None) -> int:
        addrs = addrs or self.host.listen_addrs()
        if not addrs:
            return 0
        self._provided[key] = time.time()
        self._store_provider(key, self.host.peer_id, addrs)
        closest = await self.find_node(key)
        header = {"t": "kad.add_provider", "key": b64(key), "a": addrs}
        res = await asyncio.gather(*(self._query(p, header) for p in closest))
        return sum(1 for r in res if r and r[0].get("ok"))

    def stop_providing(self, key: bytes) -> None:
        self._provided.pop(key, None)
        self.providers.get(key, {}).pop(self.host.peer_id, None)

    async def find_providers(self, key: bytes, want: int = K) -> List[Tuple[bytes, List[str]]]:
        found: Dict[bytes, List[str]] = {}
        now = time.time()
        for pid, (addrs, exp) in self.providers.get(key, {}).items():
            if exp > now and pid != self.host.peer_id:
                found[pid] = addrs

        def collect(_pid, h, _body):
            for obj in h.get("providers", []):
                dec = decode_peer(obj)
                if dec and dec[0] != self.host.peer_id:
                    found[dec[0]] = dec[1]
                    self.host.peerstore.add_addrs(dec[0], dec[1])
            return len(found) >= want

        if len(found) < want:
            await self._iterate(key, {"t": "kad.get_providers", "key": b64(key)}, collect)
        return list(found.items())[:max(want, 1) * 2]

    async def put(self, key: bytes, record: dict) -> int:
        if not self._validate(key, record):
            raise ValueError(tr("registro no válido"))
        self._store_record(key, record)
        body = json.dumps(record).encode()
        closest = await self.find_node(key)
        header = {"t": "kad.put", "key": b64(key)}

        async def put_one(pid):
            try:
                t = QUERY_TIMEOUT * self.host.timeout_scale
                conn = await self.host.connect(pid, timeout=t)
                h, _ = await conn.request(header, body, timeout=t)
                return bool(h.get("ok"))
            except Exception:
                return False

        res = await asyncio.gather(*(put_one(p) for p in closest))
        return sum(res)

    async def get(self, key: bytes) -> Optional[dict]:
        best: List[Optional[dict]] = [None]
        local = self.records.get(key)
        if local and local[1] > time.time():
            best[0] = local[0]

        def collect(_pid, h, body):
            if body:
                try:
                    rec = json.loads(body.decode("utf-8"))
                except Exception:
                    return False
                if self._validate(key, rec) and (
                        best[0] is None or rec.get("seq", 0) > best[0].get("seq", 0)):
                    best[0] = rec
            return False

        await self._iterate(key, {"t": "kad.get", "key": b64(key)}, collect)
        if best[0] is not None:
            self._store_record(key, best[0])
        return best[0]

    async def bootstrap(self) -> None:
        await self.find_node(dht_key(self.host.peer_id))

    # ── Mantenimiento ────────────────────────────────────────────────────

    async def _maintenance(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(30)
            tick += 1
            now = time.time()
            for key in list(self.providers):
                provs = self.providers[key]
                for pid in [p for p, (_, exp) in provs.items() if exp <= now]:
                    del provs[pid]
                if not provs:
                    del self.providers[key]
            for key in [k for k, (_, exp) in self.records.items() if exp <= now]:
                del self.records[key]
            # Republicar lo que proveemos cada 5 min
            if tick % 10 == 0:
                for key in list(self._provided):
                    self.host.spawn(self.provide(key))
            # Refrescar la tabla con una búsqueda aleatoria cada 5 min
            if tick % 10 == 5 and len(self.table):
                self.host.spawn(self.find_node(os.urandom(32)))
