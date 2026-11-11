"""Privacidad de Katphi TV frente a otros usuarios.

- Un emisor malicioso firma lo que quiera: nada que no sea el MP4 de Katphi puede
  llegar al reproductor, porque una lista de reproducción haría que este saliera
  fuera de Tor y revelase la IP del espectador (test de regresión de esa fuga).
- Nadie puede relacionar a un espectador entre salas por lo que publica.
"""
import asyncio
import ctypes
import json
import os
import socket
import stat
import struct
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402

import tornet  # noqa: E402
from faketor import FakeTor  # noqa: E402
from katnet.config import Settings  # noqa: E402
from katnet.identity import KeyPair, b32, b64, parse_key  # noqa: E402
from katnet.peerstore import Peerstore  # noqa: E402
from katnet_tv.core.blocklist import Blocklist  # noqa: E402
from katnet_tv.core.media import fmp4  # noqa: E402
from katnet_tv.core.media.segmenter import PieceInfo  # noqa: E402
from katnet_tv.core.media.validate import MediaRejected, validate_init, validate_piece  # noqa: E402
from katnet_tv.core.stream.piece import InitRecord, Piece  # noqa: E402
from mediafixtures import track, valid_init, valid_piece  # noqa: E402
from nodes import TVNode  # noqa: E402

LIBMPV = "libmpv.so.2" if sys.platform.startswith("linux") else None
PLAYLISTS = {
    "m3u": "#EXTM3U\n#EXTINF:-1,x\n{}/m3u.mp4\n",
    "hls": "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\n{}/hls.ts\n#EXT-X-ENDLIST\n",
    "pls": "[playlist]\nNumberOfEntries=1\nFile1={}/pls.mp4\n",
    "url": "{}/txt.mp4\n",
}


def rejected(fn, *args):
    with pytest.raises(MediaRejected):
        fn(*args)


# ── Validador ────────────────────────────────────────────────────────────────

def test_acepta_lo_que_escribe_el_segmentador():
    audio_aac = track("mp4a", "audio", b"\x11\x90", sample_rate=48000, channels=2)
    audio_opus = track("Opus", "audio", b"OpusHead\x01\x02\x38\x01\x80\xbb\0\0\0\0\0", channels=2)
    for fourcc in ("avc1", "hvc1", "av01", "vp09"):
        validate_init(valid_init(track(fourcc, width=1280, height=720), audio_aac),
                      f"{fourcc}.1,mp4a.40.2")
    validate_init(valid_init(track("avc1"), audio_opus), "avc1.64001e,opus")
    validate_init(valid_init(track("avc1")), "avc1.64001e")
    validate_init(valid_init(None, audio_aac), "mp4a.40.2")
    validate_piece(valid_piece(3, os.urandom(4000)))
    validate_piece(fmp4.fragment(1, [(1, 0, [(9, fmp4.FLAG_SYNC, 0, b"abc"), (9, fmp4.FLAG_NON_SYNC, -3, b"de")])]))


@pytest.mark.parametrize("name", PLAYLISTS)
def test_rechaza_listas_de_reproduccion(name):
    data = PLAYLISTS[name].format("http://198.51.100.1").encode()
    rejected(validate_init, data, "avc1")
    rejected(validate_piece, data)


def test_rechaza_cualquier_otra_cosa():
    good, piece = valid_init(), valid_piece()
    rejected(validate_init, b"", "avc1")
    rejected(validate_init, good + b"\n", "avc1")                   # basura al final
    rejected(validate_init, b"#EXTM3U\n" + good, "avc1")            # basura delante
    rejected(validate_init, good + fmp4.box(b"free"), "avc1")       # caja de más
    rejected(validate_init, good.replace(b"iso6cmfc", b"qt  cmfc"), "avc1")
    rejected(validate_init, good.replace(b"avc1", b"mp4v", 1), "avc1")
    rejected(validate_init, good, "<script>")
    rejected(validate_init, good, "avc1,mp4a.40.2,opus")
    rejected(validate_piece, piece + b"\n")
    rejected(validate_piece, piece[:-1])
    rejected(validate_piece, fmp4.box(b"mdat", b"x") + piece)
    rejected(validate_piece, piece + piece)
    # Tamaños especiales de caja: 0 (hasta el final) y 1 (64 bits)
    rejected(validate_piece, struct.pack(">I", 0) + piece[4:])
    rejected(validate_piece, struct.pack(">I", 1) + piece[4:])


def test_rechaza_dref_con_url_externa():
    """Una referencia externa haría buscar las muestras en otro servidor."""
    good = valid_init()
    self_contained = struct.pack(">I4sI", 12, b"url ", 1)
    assert self_contained in good
    rejected(validate_init, good.replace(self_contained, struct.pack(">I4sI", 12, b"url ", 0)), "avc1")


# ── Fuga de IP: de extremo a extremo con nodos reales ────────────────────────

class Attacker:
    """Servidor del atacante: anota quién llega a conectarle (solo loopback)."""

    def __init__(self):
        self.hits = []
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.2", 0))
        self.srv.listen(16)
        self.url = f"http://127.0.0.2:{self.srv.getsockname()[1]}"
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            try:
                self.hits.append(conn.recv(4096).decode("latin-1").split("\r\n")[0])
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            finally:
                conn.close()

    def close(self):
        self.srv.close()


class Mpv:
    """libmpv con las opciones del plugin (solo cambia la salida de vídeo y audio)."""

    def __init__(self):
        self.lib = ctypes.CDLL(LIBMPV)
        self.lib.mpv_create.restype = ctypes.c_void_p
        self.lib.mpv_set_option_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        self.lib.mpv_initialize.argtypes = [ctypes.c_void_p]
        self.lib.mpv_command.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p)]
        self.lib.mpv_terminate_destroy.argtypes = [ctypes.c_void_p]
        self.h = self.lib.mpv_create()
        for k, v in {"vo": "null", "ao": "null", "keep-open": "no", "idle": "yes", "config": "no",
                     "terminal": "no", "ytdl": "no"}.items():
            self.lib.mpv_set_option_string(self.h, k.encode(), v.encode())
        assert self.lib.mpv_initialize(self.h) >= 0

    def load(self, url):
        self.lib.mpv_command(self.h, (ctypes.c_char_p * 3)(b"loadfile", url.encode(), None))

    def close(self):
        self.lib.mpv_terminate_destroy(self.h)


def have_libmpv():
    if not LIBMPV:
        return False
    try:
        ctypes.CDLL(LIBMPV)
        return True
    except OSError:
        return False


async def until(cond, timeout=30, step=0.2):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        await asyncio.sleep(step)
    return cond()


def forge_broadcast(st, rid, init_data, piece_data):
    """Emisor modificado: firma con su clave de sala lo que se le antoje."""
    bc = st.broadcasts[rid]
    key = bc.room.key
    bc.src = st.swarms.open(key.public, "src", key)
    bc.src.set_init(InitRecord(0, init_data, "avc1.42e01e").sign(key, bc.src.sid))
    bc.renditions["src"] = {"r": "src", "codecs": "avc1.42e01e", "w": 640, "h": 360, "kbps": 500}
    bc.state, bc.started_ms = "live", int(time.time() * 1000)
    bc._announce_task = st.host.spawn(bc._announce_loop())

    async def feed():
        pn = 0
        while True:
            p = Piece(PieceInfo(pn, pn, 0, 1, pn * 500, 500, 0), piece_data)
            bc.src.add_local_piece(p.sign(key, bc.src.sid))
            pn += 1
            await asyncio.sleep(0.5)
    return asyncio.ensure_future(feed())


def http_get(url):
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return r.status, r.read(4096)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:
        return None, b""


async def check_attack(st, vw, atk, init_data, piece_data, wait=40):
    """El espectador abre la sala. Nada debe salir de Tor ni llegar al reproductor."""
    room = st.create_room("Sala con trampa", "tech")
    rid = room["room_id"]
    await st.start_broadcast(rid)
    feeder = forge_broadcast(st, rid, init_data, piece_data)
    player = None
    try:
        assert await until(lambda: any(r["room_id"] == rid for r in vw.list_rooms()), wait), "sala no anunciada"
        watched = await vw.watch(rid)
        url = watched["url"]
        if have_libmpv():
            player = Mpv()
            player.load(url)
        # El flujo se pide también sin libmpv: nunca debe devolver esos bytes
        body = await asyncio.get_running_loop().run_in_executor(None, http_get, url)
        assert await until(lambda: rid in vw.rejected, wait), "la sala no se ha bloqueado"
        await asyncio.sleep(2)
        assert atk.hits == [], atk.hits
        assert b"EXTM3U" not in body[1]
        # Queda fuera: sin lista, sin reenvío, sin poder volver a entrar
        assert not any(r["room_id"] == rid for r in vw.list_rooms())
        assert rid not in vw.watching
        assert rid in vw.status()["rejected_rooms"]
        with pytest.raises(RuntimeError):
            await vw.watch(rid)
        status, data = await asyncio.get_running_loop().run_in_executor(None, http_get, url)
        assert status != 200 and data == b""
        assert atk.hits == [], atk.hits
    finally:
        feeder.cancel()
        if player:
            player.close()


def clear(boot=None):
    return Settings(network="clear", listen_host="127.0.0.1", listen_port=0, upnp=False,
                    lan_discovery=False, bootstrap=[boot] if boot else [], dns_seeds=[],
                    announce_loopback=True, rtmp_port=0, low_quality=False)


@pytest.mark.parametrize("poison", ["init", "piece"])
def test_emisor_malicioso_no_saca_al_espectador_de_tor(tmp_path, poison):
    async def main():
        atk = Attacker()
        evil = PLAYLISTS["m3u"].format(atk.url).encode()
        boot = TVNode(tmp_path / "b", clear(), enable_rtmp=False, enable_http=False)
        await boot.start()
        addr = f"127.0.0.1:{boot.host.listen_port}"
        st = TVNode(tmp_path / "s", clear(addr), enable_rtmp=False, enable_http=False)
        vw = TVNode(tmp_path / "v", clear(addr), enable_rtmp=False)
        await st.start()
        await vw.start()
        try:
            await check_attack(st, vw, atk, evil if poison == "init" else valid_init(),
                               valid_piece() if poison == "init" else evil)
        finally:
            for n in (vw, st, boot):
                await n.stop()
            atk.close()
    asyncio.run(asyncio.wait_for(main(), 120))


def tor_cfg(boot=None, **kw):
    return Settings(network="tor", bootstrap=[boot] if boot else [], use_default_bootstrap=False, upnp=False,
                    lan_discovery=False, rtmp_port=0, low_quality=False, upload_kbps=0, **kw)


def test_emisor_malicioso_con_tor_simulado(tmp_path):
    async def main():
        atk = Attacker()
        fake = FakeTor()
        await fake.start()
        ctl = {"tor_control": fake.control}
        st = TVNode(tmp_path / "s", tor_cfg(**ctl), enable_rtmp=False, enable_http=False)
        vw = TVNode(tmp_path / "v", tor_cfg(**ctl), enable_rtmp=False)
        try:
            await st.start()
            await vw.start()
            assert await until(lambda: st.host.onion_addr and vw.host.onion_addr, 15)
            await vw.connect_peer(st.node_address())
            await check_attack(st, vw, atk, PLAYLISTS["hls"].format(atk.url).encode(), valid_piece())
            assert fake.clearnet_attempts == []
        finally:
            await vw.stop()
            await st.stop()
            await fake.stop()
            atk.close()
    asyncio.run(asyncio.wait_for(main(), 120))


@pytest.mark.skipif(not tornet.available() or os.environ.get("KATPHI_SKIP_TORNET") == "1",
                    reason="tor/tor-gencert no instalados")
def test_emisor_malicioso_en_red_tor_privada_real(tmp_path):
    net = tornet.TorTestNet(tmp_path / "net", authorities=3, relays=3)
    net.start()
    try:
        assert net.wait_consensus(150), "la red Tor de pruebas no formó consenso"

        async def main():
            atk = Attacker()
            cfg = {"tor_config": net.client_config()}
            st = TVNode(tmp_path / "s", tor_cfg(**cfg), enable_rtmp=False, enable_http=False)
            vw = TVNode(tmp_path / "v", tor_cfg(**cfg), enable_rtmp=False)
            try:
                await st.start()
                await vw.start()
                assert await until(lambda: st.host.onion_addr and vw.host.onion_addr, 120)
                async def link():
                    for _ in range(12):
                        try:
                            return await vw.connect_peer(st.node_address())
                        except ConnectionError:
                            await asyncio.sleep(5)
                    raise AssertionError("no se pudo conectar por onion")
                await link()
                await check_attack(st, vw, atk, PLAYLISTS["m3u"].format(atk.url).encode(),
                                   valid_piece(), wait=120)
            finally:
                await vw.stop()
                await st.stop()
                atk.close()
        asyncio.run(asyncio.wait_for(main(), 420))
    finally:
        net.stop()


# ── Nadie relaciona a un espectador entre salas ──────────────────────────────

def test_claves_de_sala_no_relacionables(tmp_path):
    from katnet_tv.core.roomchat import room_user_key
    me, other = KeyPair(), KeyPair()
    a, b = KeyPair().public, KeyPair().public
    ka, kb = room_user_key(me, a), room_user_key(me, b)
    assert ka.public != kb.public and me.public not in (ka.public, kb.public)
    assert room_user_key(me, a).public == ka.public         # estable: los baneos funcionan
    assert room_user_key(other, a).public != ka.public


def test_en_la_sala_nunca_viaja_la_clave_permanente(tmp_path):
    async def main():
        boot = TVNode(tmp_path / "b", clear(), enable_rtmp=False, enable_http=False)
        await boot.start()
        addr = f"127.0.0.1:{boot.host.listen_port}"
        owner = TVNode(tmp_path / "o", clear(addr), enable_rtmp=False, enable_http=False)
        viewer = TVNode(tmp_path / "v", clear(addr), enable_rtmp=False, enable_http=False)
        spy = TVNode(tmp_path / "x", clear(addr), enable_rtmp=False, enable_http=False)
        nodes = [boot, owner, viewer, spy]
        for n in nodes[1:]:
            await n.start()
        seen = []
        orig = spy.pubsub.handle_message

        def capture(msg):
            seen.append(msg)
            return orig(msg)
        spy.pubsub.handle_message = capture
        try:
            await until(lambda: all(n.host.connections for n in nodes), 15)
            rooms = [owner.create_room(f"Sala {i}", "tech") for i in range(2)]
            for r in rooms:
                await owner.start_broadcast(r["room_id"])
                for n in (viewer, spy):
                    n.chat.join(parse_key(r["room_id"]))
            ids = [parse_key(r["room_id"]) for r in rooms]
            await asyncio.sleep(4)          # presencia inicial de quien solo mira
            silent = {m.topic: b64(m.author) for m in seen
                      if json.loads(m.data).get("k") == "pres" and viewer.chat.is_mine(
                          viewer.chat.room(ids[0] if m.topic.endswith(b32(ids[0])) else ids[1]), b64(m.author))}
            assert len(silent) == 2 and len(set(silent.values())) == 2      # una clave por sala
            assert viewer.send_chat(rooms[0]["room_id"], "hola")
            assert viewer.send_chat(rooms[1]["room_id"], "hola")
            owner.chat.send(ids[0], "soy el dueño")
            await asyncio.sleep(1.5)

            permanent = {owner.user_key.public, viewer.user_key.public}
            assert seen and not any(m.author in permanent for m in seen)
            msgs = [(m, json.loads(m.data)) for m in seen]
            assert not any("own" in p for _, p in msgs if p.get("k") == "mods")
            texts = [(m, p) for m, p in msgs if p.get("k") == "msg" and p.get("x") == "hola"]
            assert len({b64(m.author) for m, _ in texts}) == 2
            # El apodo por defecto no delata la clave permanente y cambia con la sala
            nicks = {p["n"] for _, p in texts}
            assert len(nicks) == 2 and viewer.nick not in nicks
            # La secuencia de pubsub no delata que es el mismo nodo
            a, b = sorted({m.seq for m, _ in texts})
            assert abs(a - b) > 1 << 40
            # El dueño escribe con la clave de la sala y se le sigue reconociendo
            mine = [m for m, p in msgs if p.get("x") == "soy el dueño"]
            assert mine and mine[0].author == ids[0]
            hist = [h for h in spy.chat_history(rooms[0]["room_id"]) if h["text"] == "soy el dueño"]
            assert hist and hist[0]["owner"]
            # El emisor no se cuenta a sí mismo; el espectador silencioso sí cuenta
            assert owner.viewer_count(ids[0]) >= 1
        finally:
            for n in nodes:
                await n.stop()
    asyncio.run(asyncio.wait_for(main(), 60))


def test_el_baneo_sigue_funcionando_entre_sesiones(tmp_path):
    a = TVNode(tmp_path, clear(), enable_rtmp=False, enable_http=False)
    b = TVNode(tmp_path, clear(), enable_rtmp=False, enable_http=False)
    room = KeyPair().public
    assert a.user_key.public == b.user_key.public
    assert a.chat.key_for(room).public == b.chat.key_for(room).public


# ── Listas de bloqueo por Tor ────────────────────────────────────────────────

class FakeSocks:
    """SOCKS5 mínimo: anota el destino y sirve una lista por HTTP."""

    def __init__(self, body: bytes):
        self.body = body
        self.requests = []
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.addr = self.srv.getsockname()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            try:
                self._serve(c)
            finally:
                c.close()

    def _serve(self, c):
        c.recv(16)
        c.sendall(b"\x05\x02")
        c.recv(300)
        c.sendall(b"\x01\x00")
        req = c.recv(300)
        n = req[4]
        host, port = req[5:5 + n].decode(), struct.unpack(">H", req[5 + n:7 + n])[0]
        c.sendall(b"\x05\x00\x00\x01\0\0\0\0\0\0")
        http = c.recv(4096).decode("latin-1")
        self.requests.append((host, port, http))
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(self.body) + self.body)


def test_listas_de_bloqueo_solo_por_tor():
    onion = "a" * 56 + ".onion"
    body = json.dumps({"name": "Comunidad", "keywords": ["prohibido"]}).encode()
    socks = FakeSocks(body)
    s = Settings()
    s.blocklists = [f"http://{onion}/lista.json"]
    current = {"socks": None}
    bl = Blocklist(s, tor_socks=lambda: current["socks"])
    # Mientras Tor no esté listo no se intenta nada
    assert not bl.pending() and bl.refresh() == [] and not bl.lists and socks.requests == []
    current["socks"] = socks.addr
    assert bl.pending()
    assert bl.refresh() == []
    host, port, http = socks.requests[0]
    assert (host, port) == (onion, 80)                      # Tor resuelve el nombre
    assert "katphi" not in http.lower()                     # no dice quién es
    assert bl.room_blocked({"room": "x", "title": "algo prohibido"})
    assert not bl.pending()
    # http a un servidor normal iría sin cifrar hasta la salida de Tor: no
    s.blocklists = ["http://example.com/lista.json"]
    errors = bl.refresh()
    assert errors and "https" in errors[0] and len(socks.requests) == 1
    assert not bl.pending()                                 # espera antes de reintentar
    socks.srv.close()


def test_listas_de_bloqueo_en_tor_no_usan_conexion_directa(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("descarga directa fuera de Tor")
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    s = Settings()
    s.blocklists = ["https://example.invalid/lista.json"]
    bl = Blocklist(s, tor_socks=lambda: None)
    assert bl.refresh() == []


# ── Lo que queda en disco ────────────────────────────────────────────────────

def test_en_tor_no_se_guardan_nodos_efimeros(tmp_path):
    path = tmp_path / "peers_tor.json"
    # Lo que dejó una versión anterior: se ignora al cargar y se borra al guardar
    old = {"peers": [{"id": b64(KeyPair().public), "addrs": ["onion:x"], "last_ok": 1.0}]}
    path.write_text(json.dumps(old))
    os.chmod(path, 0o664)
    ps = Peerstore(path, only_fixed=True)
    ps.load()
    assert not ps.peers
    eph, fixed = KeyPair().public, KeyPair().public
    ps.add_addrs(eph, ["onion:eph"])
    ps.add_addrs(fixed, ["onion:fix"])
    ps.get(fixed).caps = {"fix": True}
    ps.mark_ok(eph)
    ps.mark_ok(fixed)
    ps.save()
    saved = json.loads(path.read_text())["peers"]
    assert [p["addrs"] for p in saved] == [["onion:fix"]]
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    again = Peerstore(path, only_fixed=True)
    again.load()
    assert list(again.peers) == [fixed]
    again.save()                                            # sobrevive a más sesiones
    assert [p["addrs"] for p in json.loads(path.read_text())["peers"]] == [["onion:fix"]]


@pytest.mark.skipif(sys.platform == "win32", reason="permisos POSIX")
def test_carpeta_de_datos_solo_para_el_usuario(tmp_path):
    data = tmp_path / "datos"
    data.mkdir(mode=0o775)
    TVNode(data, clear(), enable_rtmp=False, enable_http=False)
    assert stat.S_IMODE(os.stat(data).st_mode) == 0o700
