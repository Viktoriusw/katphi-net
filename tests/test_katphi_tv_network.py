"""Tests de extremo a extremo de Katphi TV en una red local de nodos:
OBS (ffmpeg) → emisor → malla de espectadores → reproductor HTTP."""

import asyncio
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from katnet.config import Settings  # noqa: E402
from katnet.host import Host  # noqa: E402
from katnet.identity import KeyPair, b32  # noqa: E402
from katnet.kademlia import DHT  # noqa: E402
from katnet_tv.core.media.segmenter import PieceInfo  # noqa: E402
from nodes import TVNode  # noqa: E402
from mediafixtures import valid_init, valid_piece  # noqa: E402
from katnet_tv.core.stream.piece import InitRecord, Piece  # noqa: E402
from katnet_tv.core.stream.swarm import SwarmService  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg no instalado")


def settings(boot=None, upload=0):
    return Settings(network="clear", listen_host="127.0.0.1", listen_port=0, upnp=False,
                    lan_discovery=False,
                    bootstrap=[boot] if boot else [], dns_seeds=[], announce_loopback=True,
                    rtmp_port=0, low_quality=False, upload_kbps=upload)


async def until(cond, timeout=30, step=0.25):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        await asyncio.sleep(step)
    return cond()


async def obs(info, seconds):
    """ffmpeg emitiendo como lo haría OBS."""
    return await asyncio.create_subprocess_exec(
        FFMPEG, "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", "1200k", "-g", "60", "-c:a", "aac",
        "-f", "flv", f"{info['rtmp_url']}/{info['stream_key']}")


@needs_ffmpeg
def test_emision_completa_por_la_malla(tmp_path):
    async def main():
        boot = TVNode(tmp_path / "boot", settings(), enable_rtmp=False, enable_http=False)
        await boot.start()
        baddr = f"127.0.0.1:{boot.host.listen_port}"
        # Subida del emisor limitada: no puede servir a todos, la malla reparte
        streamer = TVNode(tmp_path / "st", settings(baddr, upload=4000))
        await streamer.start()
        viewers = []
        for i in range(7):
            v = TVNode(tmp_path / f"v{i}", settings(baddr), enable_rtmp=False)
            await v.start()
            viewers.append(v)
        # Un espectador detrás de NAT: no acepta conexiones, solo vía relay
        nat = TVNode(tmp_path / "nat", settings(baddr), enable_rtmp=False)
        nat.host.listen_enabled = False
        await nat.start()
        nodes = [boot, streamer, nat] + viewers
        try:
            boot.host.reachable = True
            boot.host.push_identify()
            assert await until(lambda: boot.host.get(nat.host.peer_id) is not None)
            await asyncio.sleep(0.5)
            assert await nat.relay_client.reserve(boot.host.peer_id)

            room = streamer.create_room("Directo de prueba", "tech")
            rid = room["room_id"]
            info = await streamer.start_broadcast(rid)
            proc = await obs(info, 35)
            everyone = viewers + [nat]
            assert await until(lambda: all(any(r["room_id"] == rid for r in v.list_rooms())
                                           for v in everyone), 20)
            for v in everyone:
                w = await v.watch(rid)
            assert w["found"] and w["rendition"] == "src"

            def swarm(v):
                return list(v.watching[rid].values())[0]
            assert await until(lambda: all(swarm(v).edge >= 8 and len(swarm(v).store) >= 6
                                           for v in everyone), 30)
            # El emisor no alimenta a todos: hay espectadores a 2 saltos
            dists = [swarm(v).dist for v in everyone]
            assert max(dists) >= 2, dists
            src = streamer.broadcasts[rid].src
            assert len(src.nbrs) < len(everyone)
            assert sum(swarm(v).stats["served"] + swarm(v).stats["pushed"] for v in viewers) > 0
            assert all(swarm(v).stats["bad"] == 0 for v in everyone)
            # Se puede llamar al nodo detrás de NAT a través del relay
            conn = await viewers[0].host.connect(nat.host.peer_id, nat.host.relay_addrs)
            assert conn.relayed or not conn.closed
            # Chat y espectadores
            viewers[1].send_chat(rid, "hola a todos")
            assert await until(lambda: any(m["text"] == "hola a todos"
                                           for m in nat.chat_history(rid)), 10)
            room_pub = streamer.rooms[rid].key.public
            assert await until(lambda: streamer.viewer_count(room_pub) >= len(everyone), 15)
            # Reproducción desde el servidor HTTP local del espectador detrás de NAT
            url = nat.http.live_url(rid, "src")
            out = tmp_path / "visto.mp4"
            rec = await asyncio.create_subprocess_exec(
                FFMPEG, "-loglevel", "error", "-y", "-i", url, "-t", "5", "-c", "copy", str(out))
            assert await asyncio.wait_for(rec.wait(), 40) == 0
            r = subprocess.run([FFMPEG, "-v", "error", "-i", str(out), "-f", "null", "-"],
                               capture_output=True, text=True)
            assert r.returncode == 0 and not r.stderr.strip(), r.stderr
            proc.kill()
            await proc.wait()
        finally:
            for n in nodes:
                await n.stop()
    asyncio.run(asyncio.wait_for(main(), 150))


def test_nodo_que_altera_el_video_queda_bloqueado():
    async def main():
        def mk():
            h = Host(KeyPair(), listen_host="127.0.0.1", announce_loopback=True)
            d = DHT(h)
            return h, SwarmService(h, d)
        (hs, ss), (hm, sm), (hv, sv) = mk(), mk(), mk()
        for h in (hs, hm, hv):
            await h.start()
        room = KeyPair()
        src = ss.open(room.public, "src", room)
        src.set_init(InitRecord(0, valid_init(), "avc1.64001e").sign(room, src.sid))
        await hm.connect(hs.peer_id, [f"tcp:127.0.0.1:{hs.listen_port}"])
        mid = sm.open(room.public, "src")
        assert await mid.join(hs.peer_id)
        for pn in range(6):
            info = PieceInfo(pn, pn // 4, pn % 4, 1 if pn % 4 == 0 else 0, pn * 500, 500, 0)
            src.add_local_piece(Piece(info, valid_piece(pn, os.urandom(2000))).sign(room, src.sid))
        assert await until(lambda: len(mid.store) == 6, 10)

        # El nodo intermedio empieza a servir vídeo alterado
        orig = mid.handle_request

        async def evil(conn, h):
            hdr, data = await orig(conn, h)
            return hdr, b"X" + data[1:]
        mid.handle_request = evil
        view = sv.open(room.public, "src")
        await hv.connect(hm.peer_id, [f"tcp:127.0.0.1:{hm.listen_port}"])
        assert await view.join(hm.peer_id)
        view.target_start = 0
        view.kick()
        assert await until(lambda: view.stats["bad"] > 0, 10)
        assert hv.peerstore.is_banned(hm.peer_id)
        assert hv.get(hm.peer_id) is None
        assert not view.store
        for h in (hs, hm, hv):
            await h.stop()
    asyncio.run(asyncio.wait_for(main(), 60))
