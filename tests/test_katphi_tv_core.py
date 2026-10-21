"""Tests de la red P2P de Katphi TV: cifrado, host, DHT, pubsub, relay,
directorio de salas, chat y listas de bloqueo."""

import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from katphi_tv.core import directory as dirmod  # noqa: E402
from katphi_tv.core import pubsub as ps  # noqa: E402
from katphi_tv.core import wire  # noqa: E402
from katphi_tv.core.blocklist import Blocklist  # noqa: E402
from katphi_tv.core.chat import Chat  # noqa: E402
from katphi_tv.core.config import Settings  # noqa: E402
from katphi_tv.core.host import Host, RequestError  # noqa: E402
from katphi_tv.core.identity import KeyPair, b32, b64, dht_key, parse_key  # noqa: E402
from katphi_tv.core.kademlia import DHT  # noqa: E402
from katphi_tv.core.pubsub import PubSub  # noqa: E402
from katphi_tv.core.relay import RelayClient, RelayService  # noqa: E402
from katphi_tv.core.secure import HandshakeError, Pipe, handshake  # noqa: E402


def run(coro, timeout=60):
    return asyncio.run(asyncio.wait_for(coro, timeout))


class MemPipe(Pipe):
    """Pipe en memoria para probar el handshake sin sockets."""

    def __init__(self):
        self.inbox = asyncio.Queue()
        self.buf = bytearray()
        self.peer = None

    async def readexactly(self, n):
        while len(self.buf) < n:
            self.buf += await self.inbox.get()
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def write(self, data):
        self.peer.inbox.put_nowait(bytes(data))

    async def drain(self):
        await asyncio.sleep(0)

    def close(self):
        pass


def mem_pair():
    a, b = MemPipe(), MemPipe()
    a.peer, b.peer = b, a
    return a, b


class Node:
    def __init__(self, listen=True):
        self.host = Host(KeyPair(), listen_host="127.0.0.1", announce_loopback=True, listen=listen)
        self.dht = DHT(self.host)
        self.ps = PubSub(self.host)
        self.relay = RelayService(self.host)
        self.rc = RelayClient(self.host, self.relay)
        self.host.caps_fn = lambda: {"relay": listen, "reach": listen}

    async def start(self):
        await self.host.start()
        self.dht.start()
        self.ps.start()

    @property
    def addr(self):
        return f"tcp:127.0.0.1:{self.host.listen_port}"


async def network(n):
    nodes = [Node() for _ in range(n)]
    for node in nodes:
        await node.start()
    for node in nodes[1:]:
        await node.host.connect(nodes[0].host.peer_id, [nodes[0].addr])
    for node in nodes[1:]:
        await node.dht.bootstrap()
    return nodes


async def stop_all(nodes):
    for node in nodes:
        await node.host.stop()


# ── Identidad y cifrado ──────────────────────────────────────────────────────

def test_ids_base32_y_base64():
    kp = KeyPair()
    assert parse_key(kp.id_text) == kp.public
    assert parse_key(b64(kp.public)) == kp.public
    with pytest.raises(ValueError):
        parse_key("no-es-una-clave")


def test_clave_persistente(tmp_path):
    a = KeyPair.load_or_create(tmp_path / "k.key")
    b = KeyPair.load_or_create(tmp_path / "k.key")
    assert a.public == b.public
    if os.name == "posix":
        assert (tmp_path / "k.key").stat().st_mode & 0o777 == 0o600


def test_handshake_autentica_y_cifra():
    async def main():
        ka, kb = KeyPair(), KeyPair()
        pa, pb = mem_pair()
        ca, cb = await asyncio.gather(handshake(pa, ka, True, expected=kb.public),
                                      handshake(pb, kb, False))
        assert ca.remote_id == kb.public and cb.remote_id == ka.public
        await ca.write_frame(b"hola")
        assert await cb.read_frame() == b"hola"
        await cb.write_frame(b"adios")
        assert await ca.read_frame() == b"adios"
    run(main())


def test_handshake_rechaza_nodo_inesperado():
    async def main():
        pa, pb = mem_pair()
        with pytest.raises(HandshakeError):
            await asyncio.gather(handshake(pa, KeyPair(), True, expected=KeyPair().public),
                                 handshake(pb, KeyPair(), False))
    run(main())


def test_handshake_apertura_simultanea():
    """Los dos extremos se creen iniciadores (hole punching TCP)."""
    async def main():
        ka, kb = KeyPair(), KeyPair()
        pa, pb = mem_pair()
        ca, cb = await asyncio.gather(handshake(pa, ka, True), handshake(pb, kb, True))
        assert ca.initiator != cb.initiator
        await ca.write_frame(b"x" * 1000)
        assert await cb.read_frame() == b"x" * 1000
    run(main())


def test_trama_alterada_se_detecta():
    async def main():
        pa, pb = mem_pair()
        ca, cb = await asyncio.gather(handshake(pa, KeyPair(), True), handshake(pb, KeyPair(), False))
        orig = pa.write
        pa.write = lambda data: orig(data[:-1] + bytes([data[-1] ^ 1]))
        await ca.write_frame(b"dato")
        with pytest.raises(Exception):
            await cb.read_frame()
    run(main())


def test_wire_direcciones():
    assert wire.parse_tcp_addr("tcp:1.2.3.4:4710") == ("1.2.3.4", 4710)
    assert wire.parse_tcp_addr(wire.tcp_addr("2001:db8::1", 80)) == ("2001:db8::1", 80)
    with pytest.raises(ValueError):
        wire.parse_tcp_addr("tcp:1.2.3.4:99999")
    h, p = wire.decode(wire.encode({"t": "x", "a": "ñ"}, b"\x00\x01"))
    assert h == {"t": "x", "a": "ñ"} and p == b"\x00\x01"


# ── Host ─────────────────────────────────────────────────────────────────────

def test_host_peticion_grande_y_conexion_unica():
    async def main():
        a, b = Node(), Node()
        await a.start()
        await b.start()

        async def echo(conn, h, p):
            return {"n": h["n"]}, p[::-1]

        async def fail(conn, h, p):
            raise RequestError("no")
        b.host.set_handler("echo", echo)
        b.host.set_handler("fail", fail)
        conn = await a.host.connect(b.host.peer_id, [b.addr])
        big = os.urandom(2_000_000)
        h, p = await conn.request({"t": "echo", "n": 7}, big, timeout=30)
        assert h["n"] == 7 and p == big[::-1]
        with pytest.raises(RequestError):
            await conn.request({"t": "fail"})
        with pytest.raises(RequestError):
            await conn.request({"t": "desconocido"})
        # Llamadas simultáneas en los dos sentidos: una sola conexión
        await asyncio.gather(a.host.connect(b.host.peer_id), b.host.connect(a.host.peer_id))
        await asyncio.sleep(0.2)
        assert len(a.host.connections) == 1 and len(b.host.connections) == 1
        await stop_all([a, b])
    run(main())


def test_limite_de_subida():
    async def main():
        a, b = Node(), Node()
        a.host.upload.set_rate(400_000)   # 400 KB/s
        await a.start()
        await b.start()
        got = asyncio.Event()

        async def sink(conn, h, p):
            got.set()
        b.host.set_handler("blob", sink)
        conn = await a.host.connect(b.host.peer_id, [b.addr])
        t0 = time.monotonic()
        conn.send({"t": "blob"}, os.urandom(1_200_000), bulk=True)
        await got.wait()
        assert time.monotonic() - t0 > 1.8
        await stop_all([a, b])
    run(main())


# ── DHT y pubsub ─────────────────────────────────────────────────────────────

def test_dht_proveedores_y_registros():
    async def main():
        nodes = await network(12)
        key = dht_key(b"sala")
        await nodes[3].dht.provide(key)
        provs = await nodes[10].dht.find_providers(key)
        assert nodes[3].host.peer_id in [p for p, _ in provs]

        nodes_validator = lambda k, r: r.get("ok") is True
        for n in nodes:
            n.dht.validators["test"] = nodes_validator
        rkey = dht_key(b"registro")
        assert await nodes[2].dht.put(rkey, {"ns": "test", "ok": True, "seq": 1}) > 0
        rec = await nodes[8].dht.get(rkey)
        assert rec and rec["seq"] == 1
        with pytest.raises(ValueError):
            await nodes[2].dht.put(rkey, {"ns": "test", "ok": False, "seq": 2})
        await stop_all(nodes)
    run(main())


def test_pubsub_llega_a_todos_y_filtra_invalidos():
    async def main():
        nodes = await network(10)
        got = {i: [] for i in range(len(nodes))}
        for i, n in enumerate(nodes):
            n.ps.set_validator("t/", lambda m: ps.REJECT if m.data == b"malo" else ps.ACCEPT)
            n.ps.subscribe("t/x", lambda m, i=i: got[i].append(m.data))
        await asyncio.sleep(2.5)
        kp = KeyPair()
        nodes[4].ps.publish("t/x", b"bueno", kp)
        await asyncio.sleep(1.5)
        assert all(v == [b"bueno"] for v in got.values())
        # Un mensaje con firma falsa no se entrega ni se reenvía
        msg = ps.Message("t/x", kp.public, 99, int(time.time() * 1000), b"falso", b"\0" * 64,
                         nodes[1].host.peer_id)
        nodes[2].ps.handle_message(msg)
        await asyncio.sleep(0.5)
        assert all(b"falso" not in v for v in got.values())
        await stop_all(nodes)
    run(main())


# ── Relay ────────────────────────────────────────────────────────────────────

def test_relay_y_nodo_detras_de_nat():
    async def main():
        relay = Node()
        await relay.start()
        nat = Node(listen=False)
        await nat.start()
        other = Node()
        await other.start()
        await nat.host.connect(relay.host.peer_id, [relay.addr])
        await other.host.connect(relay.host.peer_id, [relay.addr])
        assert await nat.rc.reserve(relay.host.peer_id)
        assert nat.host.relay_addrs == [f"relay:{b32(relay.host.peer_id)}"]

        async def echo(conn, h, p):
            return {}, p
        nat.host.set_handler("echo", echo)
        conn = await other.host.connect(nat.host.peer_id, nat.host.relay_addrs)
        assert conn.relayed
        data = os.urandom(3_000_000)
        _, back = await conn.request({"t": "echo"}, data, timeout=60)
        assert back == data
        # El relay no acumula datos: la ventana de créditos lo limita
        assert all(c.inflight[k] <= 2 * 512 * 1024 for c in relay.relay.circuits.values()
                   for k in c.inflight)
        await stop_all([relay, nat, other])
    run(main(), timeout=90)


# ── Directorio de salas ──────────────────────────────────────────────────────

def _fields(node_id):
    return {"title": "Sala de prueba", "cat": "tech", "node": b64(node_id), "addrs": [],
            "rends": [], "viewers": 3, "live": True}


def test_anuncio_firmado_con_prueba_de_trabajo():
    room = KeyPair()
    ann = dirmod.build_announcement(room, _fields(KeyPair().public), seq=1)
    assert dirmod.validate_announcement(ann) is None
    trucado = dict(ann, title="Otra cosa")
    assert dirmod.validate_announcement(trucado) in ("prueba de trabajo", "firma")
    sin_pow = dict(ann, pow=ann["pow"] + 1)
    assert dirmod.validate_announcement(sin_pow) is not None
    viejo = dirmod.build_announcement(room, _fields(KeyPair().public), seq=2)
    viejo["ts"] -= 3600 * 1000
    assert dirmod.validate_announcement(viejo) is not None


def test_directorio_propaga_y_sincroniza():
    async def main():
        nodes = await network(6)
        dirs = [dirmod.Directory(n.host, n.ps, n.dht) for n in nodes]
        for d in dirs:
            d.start()
        await asyncio.sleep(2.5)
        room = KeyPair()
        await dirs[2].publish(room, _fields(nodes[2].host.peer_id), seq=1, to_dht=True)
        await asyncio.sleep(1.5)
        assert all(len(d.list()) == 1 for d in dirs)
        # Un nodo nuevo recibe la lista al conectar (dir.sync), sin esperar al latido
        late = Node()
        await late.start()
        dlate = dirmod.Directory(late.host, late.ps, late.dht)
        dlate.start()
        await late.host.connect(nodes[0].host.peer_id, [nodes[0].addr])
        await asyncio.sleep(1.0)
        assert [r["title"] for r in dlate.list()] == ["Sala de prueba"]
        # Fin de emisión: desaparece de todas las listas
        await dirs[2].publish(room, dict(_fields(nodes[2].host.peer_id), live=False), seq=2)
        await asyncio.sleep(1.5)
        assert all(len(d.list()) == 0 for d in dirs)
        # Búsqueda por ID en la DHT
        info = await dirs[5].lookup(room.public)
        assert info is not None
        await stop_all(nodes + [late])
    run(main(), timeout=90)


# ── Chat y moderación ────────────────────────────────────────────────────────

def test_chat_moderacion_y_ritmo():
    async def main():
        nodes = await network(4)
        room = KeyPair()
        chats = [Chat(n.host, n.ps, KeyPair()) for n in nodes]
        events = {i: [] for i in range(4)}
        for i, c in enumerate(chats):
            c.listeners.append(lambda r, ev, d, i=i: events[i].append((ev, d)))
            c.start()
        chats[0].join(room.public, owner_key=room)
        for c in chats[1:]:
            c.join(room.public)
        await asyncio.sleep(3)
        assert chats[1].send(room.public, "hola")
        await asyncio.sleep(1)
        texts = [d["text"] for ev, d in events[3] if ev == "message"]
        assert texts == ["hola"]
        # El dueño banea al usuario 1: sus mensajes ya no llegan a nadie
        spammer = b64(chats[1].user_key.public)
        chats[0].ban(room.public, spammer)
        await asyncio.sleep(1)
        assert chats[3].room(room.public).is_banned(spammer)
        chats[1].room(room.public).bans.clear()     # aunque su cliente lo ignore
        chats[1].send(room.public, "spam")
        await asyncio.sleep(1)
        assert "spam" not in [d["text"] for ev, d in events[3] if ev == "message"]
        # Un moderador nombrado por el dueño puede borrar mensajes
        mod = b64(chats[2].user_key.public)
        chats[0].set_moderation(room.public, {mod}, chats[0].room(room.public).bans)
        await asyncio.sleep(1)
        assert chats[2].can_moderate(room.public)
        chats[2].delete(room.public, "abc")
        await asyncio.sleep(1)
        assert ("delete", {"id": "abc"}) in events[3]
        # Límite de ritmo: más de 5 mensajes en 10 s no se reenvían
        for i in range(10):
            chats[3].room(room.public).rate.clear()
            chats[3].send(room.public, f"m{i}")
        await asyncio.sleep(1)
        recibidos = [d["text"] for ev, d in events[1] if ev == "message" and d["text"].startswith("m")]
        assert 0 < len(recibidos) <= 5
        await stop_all(nodes)
    run(main(), timeout=90)


# ── Listas de bloqueo ────────────────────────────────────────────────────────

def test_lista_de_bloqueo_firmada(tmp_path):
    signer = KeyPair()
    bad_room = KeyPair()
    data = {"name": "Comunidad", "rooms": [bad_room.id_text], "keywords": ["prohibido"]}
    data["sig"] = b64(signer.sign(wire.canonical(data)))
    path = tmp_path / "lista.json"
    path.write_text(json.dumps(data))
    s = Settings()
    s.blocklists = [f"{path}#{signer.id_text}"]
    bl = Blocklist(s)
    assert bl.refresh() == []
    assert bl.room_blocked({"room": b64(bad_room.public), "title": "x"})
    assert bl.room_blocked({"room": b64(KeyPair().public), "title": "Algo PROHIBIDO"})
    assert not bl.room_blocked({"room": b64(KeyPair().public), "title": "normal"})
    # Lista alterada: la firma no cuadra y se descarta
    data["rooms"] = []
    path.write_text(json.dumps(data))
    assert bl.refresh(force=True)
    s.hide_nsfw = True
    assert bl.room_blocked({"room": b64(KeyPair().public), "title": "y", "nsfw": True})
    assert bl.should_relay({"room": b64(KeyPair().public), "title": "y", "nsfw": True})
