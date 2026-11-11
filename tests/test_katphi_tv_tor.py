"""Tests de la red Tor de Katphi TV: ningún usuario conoce la IP de otro.

- Con un Tor simulado (rápido): todo el tráfico va a direcciones .onion y no
  queda ninguna IP en directorio, DHT, peerstore ni conexiones.
- Con una red Tor privada real (autoridades y relays locales): un directo
  completo de OBS a los espectadores a través de servicios onion.
"""

import asyncio
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402

import tornet  # noqa: E402
from faketor import FakeTor  # noqa: E402
from katnet.config import Settings  # noqa: E402
from katnet.discovery import parse_bootstrap  # noqa: E402
from katnet.identity import b32  # noqa: E402
from nodes import TVNode  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg no instalado")


def tor_settings(boot=None, **tor):
    return Settings(network="tor", bootstrap=[boot] if boot else [], use_default_bootstrap=False, upnp=False,
                    lan_discovery=False, rtmp_port=0, low_quality=False, upload_kbps=0, **tor)


async def until(cond, timeout=30, step=0.25):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        await asyncio.sleep(step)
    return cond()


def boot_entry(node: TVNode) -> str:
    return f"{b32(node.host.peer_id)}@{node.host.onion_addr[len('onion:'):]}"


async def obs(info, seconds):
    return await asyncio.create_subprocess_exec(
        FFMPEG, "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=426x240:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", "500k", "-g", "50", "-c:a", "aac",
        "-f", "flv", f"{info['rtmp_url']}/{info['stream_key']}")


def assert_no_ips(nodes):
    """Ninguna IP en ningún sitio: solo direcciones onion."""
    for n in nodes:
        assert n.host.listen_host == "127.0.0.1"
        assert all(a.startswith("onion:") for a in n.host.listen_addrs())
        for info in n.peerstore.peers.values():
            assert all(a.startswith("onion:") for a in info.addrs), info.addrs
        for c in n.host.connections.values():
            assert c.remote == ""
            assert all(a.startswith("onion:") for a in c.info.get("listen", []))
        for r in n.directory.rooms.values():
            assert all(a.startswith("onion:") for a in r.ann.get("addrs", []))
        for provs in n.dht.providers.values():
            for addrs, _exp in provs.values():
                assert all(a.startswith("onion:") for a in addrs), addrs
        assert n.host.public_ip is None


def test_bootstrap_onion():
    pid, addr = parse_bootstrap("a" * 56 + ".onion:47100")
    assert pid is None and addr == "onion:" + "a" * 56 + ".onion:47100"


def test_id_de_nodo_efimero_en_tor(tmp_path):
    a = TVNode(tmp_path, tor_settings(), enable_rtmp=False, enable_http=False)
    b = TVNode(tmp_path, tor_settings(), enable_rtmp=False, enable_http=False)
    assert a.host.peer_id != b.host.peer_id
    assert a.user_key.public == b.user_key.public      # la identidad de chat sí se conserva
    c = TVNode(tmp_path, tor_settings(persistent_identity=True), enable_rtmp=False, enable_http=False)
    d = TVNode(tmp_path, tor_settings(persistent_identity=True), enable_rtmp=False, enable_http=False)
    assert c.host.peer_id == d.host.peer_id


@needs_ffmpeg
def test_tor_simulado_directo_sin_ips(tmp_path):
    async def main():
        fake = FakeTor()
        await fake.start()
        ctl = {"tor_control": fake.control}
        boot = TVNode(tmp_path / "boot", tor_settings(persistent_identity=True, **ctl),
                      enable_rtmp=False, enable_http=False)
        await boot.start()
        nodes = [boot]
        try:
            assert await until(lambda: boot.host.onion_addr is not None, 10)
            entry = boot_entry(boot)
            streamer = TVNode(tmp_path / "st", tor_settings(entry, **ctl))
            await streamer.start()
            viewers = []
            for i in range(4):
                v = TVNode(tmp_path / f"v{i}", tor_settings(entry, **ctl), enable_rtmp=False)
                await v.start()
                viewers.append(v)
            nodes += [streamer] + viewers
            assert await until(lambda: all(n.host.onion_addr and n.host.connections
                                           for n in nodes), 20)
            room = streamer.create_room("Directo por Tor", "talk")
            rid = room["room_id"]
            info = await streamer.start_broadcast(rid)
            proc = await obs(info, 30)
            assert await until(lambda: all(any(r["room_id"] == rid for r in v.list_rooms())
                                           for v in viewers), 20)
            for v in viewers:
                await v.watch(rid)

            def swarm(v):
                return list(v.watching[rid].values())[0]
            assert await until(lambda: all(len(swarm(v).store) >= 6 for v in viewers), 40)
            viewers[0].send_chat(rid, "hola por Tor")
            assert await until(lambda: any(m["text"] == "hola por Tor"
                                           for m in viewers[3].chat_history(rid)), 10)
            url = viewers[2].http.live_url(rid, "src")
            out = tmp_path / "tor.mp4"
            rec = await asyncio.create_subprocess_exec(
                FFMPEG, "-loglevel", "error", "-y", "-i", url, "-t", "4", "-c", "copy", str(out))
            assert await asyncio.wait_for(rec.wait(), 40) == 0
            r = subprocess.run([FFMPEG, "-v", "error", "-i", str(out), "-f", "null", "-"],
                               capture_output=True, text=True)
            assert r.returncode == 0 and not r.stderr.strip(), r.stderr
            assert fake.clearnet_attempts == []
            assert fake.connections > 0
            assert_no_ips(nodes)
            st = viewers[0].status()
            assert st["network"] == "tor" and st["tor"]["state"] == "ready"
            proc.kill()
            await proc.wait()
        finally:
            for n in nodes:
                await n.stop()
            await fake.stop()
    asyncio.run(asyncio.wait_for(main(), 150))


@needs_ffmpeg
@pytest.mark.skipif(not tornet.available() or os.environ.get("KATPHI_SKIP_TORNET") == "1",
                    reason="tor/tor-gencert no instalados")
def test_red_tor_privada_real(tmp_path):
    """Directo completo a través de servicios onion de verdad (red Tor local)."""
    net = tornet.TorTestNet(tmp_path / "net", authorities=3, relays=3)
    net.start()
    try:
        assert net.wait_consensus(150), "la red Tor de pruebas no formó consenso"

        async def main():
            cfg = {"tor_config": net.client_config()}
            boot = TVNode(tmp_path / "boot", tor_settings(persistent_identity=True, **cfg),
                          enable_rtmp=False, enable_http=False)
            await boot.start()
            nodes = [boot]
            try:
                assert await until(lambda: boot.host.onion_addr is not None, 90), boot.tor.info()
                entry = boot_entry(boot)
                streamer = TVNode(tmp_path / "st", tor_settings(entry, **cfg))
                viewers = [TVNode(tmp_path / f"v{i}", tor_settings(entry, **cfg), enable_rtmp=False)
                           for i in range(2)]
                for n in [streamer] + viewers:
                    await n.start()
                nodes += [streamer] + viewers
                assert await until(lambda: all(n.host.connections for n in nodes), 120), \
                    [n.tor.info() for n in nodes]
                room = streamer.create_room("Directo por Tor real", "talk")
                rid = room["room_id"]
                info = await streamer.start_broadcast(rid)
                proc = await obs(info, 90)
                assert await until(lambda: all(any(r["room_id"] == rid for r in v.list_rooms())
                                               for v in viewers), 60)
                for v in viewers:
                    await v.watch(rid)

                def swarm(v):
                    return list(v.watching[rid].values())[0]
                assert await until(lambda: all(len(swarm(v).store) >= 8 for v in viewers), 120), \
                    [swarm(v).info() for v in viewers]
                url = viewers[1].http.live_url(rid, "src")
                out = tmp_path / "tor_real.mp4"
                rec = await asyncio.create_subprocess_exec(
                    FFMPEG, "-loglevel", "error", "-y", "-i", url, "-t", "4", "-c", "copy", str(out))
                assert await asyncio.wait_for(rec.wait(), 90) == 0
                r = subprocess.run([FFMPEG, "-v", "error", "-i", str(out), "-f", "null", "-"],
                                   capture_output=True, text=True)
                assert r.returncode == 0 and not r.stderr.strip(), r.stderr
                assert_no_ips(nodes)
                proc.kill()
                await proc.wait()
            finally:
                for n in nodes:
                    await n.stop()
        asyncio.run(asyncio.wait_for(main(), 420))
    finally:
        net.stop()


@needs_ffmpeg
def test_dos_equipos_sin_nodo_de_arranque(tmp_path):
    """El caso real: emisor y espectador en Tor sin ningún nodo de arranque
    configurado. Aislados no se ven; con el enlace de la sala (o la dirección
    del nodo) el espectador se conecta directamente y ve la sala."""
    async def main():
        fake = FakeTor()
        await fake.start()
        ctl = {"tor_control": fake.control}
        streamer = TVNode(tmp_path / "st", tor_settings(**ctl))
        viewer = TVNode(tmp_path / "v", tor_settings(**ctl), enable_rtmp=False)
        third = TVNode(tmp_path / "t", tor_settings(**ctl), enable_rtmp=False)
        nodes = [streamer, viewer, third]
        try:
            for n in nodes:
                await n.start()
            assert await until(lambda: all(n.host.onion_addr for n in nodes), 15)
            room = streamer.create_room("Sala sin arranque", "talk")
            rid = room["room_id"]
            info = await streamer.start_broadcast(rid)
            proc = await obs(info, 40)
            assert await until(lambda: streamer.broadcasts[rid].state == "live", 15)
            await asyncio.sleep(2)
            # Aislados: nadie encuentra la sala (lo que veía el usuario)
            assert viewer.list_rooms() == [] and not viewer.host.connections
            assert viewer.status()["connections"] == 0

            # El emisor comparte el enlace de la sala; el espectador lo abre
            link = streamer.room_link(rid)
            assert link.startswith("ktv1/") and rid in link and ".onion:" in link
            joined = await viewer.join_room_link(link)
            assert joined["room_id"] == rid and joined["found"]
            assert any(r["room_id"] == rid for r in viewer.list_rooms())
            await viewer.watch(rid)
            sw = list(viewer.watching[rid].values())[0]
            assert await until(lambda: len(sw.store) >= 6, 40), sw.info()

            # Conectar con un nodo por su dirección (página Red) y recordarlo
            addr = viewer.node_address()
            assert addr and addr.startswith(b32(viewer.host.peer_id) + "@")
            await third.connect_peer(addr, remember=True)
            assert addr in third.settings.bootstrap
            assert await until(lambda: any(r["room_id"] == rid for r in third.list_rooms()), 20)
            # Un enlace mal formado da un error claro
            with pytest.raises(ValueError):
                await viewer.join_room_link("ktv1/no-es-un-enlace")
            assert fake.clearnet_attempts == []
            assert_no_ips(nodes)
            proc.kill()
            await proc.wait()
        finally:
            for n in nodes:
                await n.stop()
            await fake.stop()
    asyncio.run(asyncio.wait_for(main(), 150))
