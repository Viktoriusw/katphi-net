"""Tests de la ingesta de Katphi TV: AMF0, códecs, fMP4 y RTMP → CMAF con ffmpeg."""

import asyncio
import os
import shutil
import struct
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from katphi_tv.core.media import amf, fmp4  # noqa: E402
from katphi_tv.core.media.codecs import (  # noqa: E402
    h264_dimensions, make_audio_config, parse_video)
from katphi_tv.core.media.rtmp import RtmpServer  # noqa: E402
from katphi_tv.core.media.segmenter import Segmenter  # noqa: E402
from katphi_tv.core.media.transcoder import FlvReader  # noqa: E402
from katphi_tv.core.identity import KeyPair  # noqa: E402
from katphi_tv.core.stream.piece import InitRecord, Piece, swarm_id  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg no instalado")


def test_amf0_ida_y_vuelta():
    vals = ["connect", 1.0, {"app": "live", "n": None, "ok": True}, [1.0, "x"], None]
    assert amf.decode_all(amf.encode(*vals)) == vals


def test_dimensiones_sps_h264():
    # SPS de x264: 1280x720 y 1920x1080 (este con recorte de 1088 a 1080)
    sps720 = bytes.fromhex("6764001facd9405005bb0110000003001000000303c0f1831960")
    sps1080 = bytes.fromhex("67640028acd940780227e5c044000003000400000300f03c60c658")
    assert h264_dimensions(sps720) == (1280, 720)
    assert h264_dimensions(sps1080) == (1920, 1080)


def test_config_aac():
    cfg = make_audio_config("mp4a", bytes([0x11, 0x90]))     # AAC-LC 48 kHz estéreo
    assert (cfg.sample_rate, cfg.channels, cfg.codec_string) == (48000, 2, "mp4a.40.2")


def test_enhanced_rtmp_hevc():
    record = bytes([1, 1, 0x60, 0, 0, 0, 0x90, 0, 0, 0, 0, 0, 93]) + b"\0" * 10
    kind, cfg = parse_video(0, bytes([0x80 | (1 << 4) | 0]) + b"hvc1" + record)
    assert kind == "config" and cfg.fourcc == "hvc1" and cfg.codec_string.startswith("hvc1.1.6.L93")
    kind, s = parse_video(40, bytes([0x80 | (1 << 4) | 1]) + b"hvc1" + b"\0\0\x05" + b"DATA")
    assert kind == "sample" and s.key and s.cts == 5 and s.data == b"DATA"


def test_fragmento_offsets_de_datos():
    frag = fmp4.fragment(1, [(1, 0, [(3000, fmp4.FLAG_SYNC, 0, b"AAAA")]),
                             (2, 0, [(1024, fmp4.FLAG_SYNC, 0, b"BB")])])
    moof_len = struct.unpack(">I", frag[:4])[0]
    assert frag[moof_len + 4:moof_len + 8] == b"mdat"
    assert frag[moof_len + 8:] == b"AAAABB"


def test_trozo_firmado():
    room = KeyPair()
    sid = swarm_id(room.public, "src")
    from katphi_tv.core.media.segmenter import PieceInfo
    p = Piece(PieceInfo(5, 1, 0, 1, 2000, 500, 0), b"datos").sign(room, sid)
    assert p.verify(room.public, sid)
    assert not p.verify(room.public, swarm_id(room.public, "low"))
    assert not Piece(p.info, b"otros", p.sig).verify(room.public, sid)
    p2 = Piece.from_header(p.header(), p.data)
    assert p2.verify(room.public, sid)
    rec = InitRecord(0, b"init", "avc1.64001f").sign(room, sid)
    assert rec.verify(room.public, sid)
    assert not InitRecord(0, b"init", "avc1.42001f", rec.sig).verify(room.public, sid)


def _ingest(tmp_path, extra_args, seconds=6):
    """Emite con ffmpeg por RTMP y devuelve (inits, trozos)."""
    async def main():
        inits, pieces = [], []
        done = asyncio.Event()

        def auth(app, key):
            if key != "clave":
                return None
            return Segmenter(inits.append, lambda i, d: pieces.append((i, d)), on_end=done.set)
        srv = RtmpServer(auth, port=0)
        await srv.start()
        # Una clave incorrecta se rechaza
        bad = await asyncio.create_subprocess_exec(
            FFMPEG, "-loglevel", "quiet", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10",
            "-t", "1", "-c:v", "libx264", "-f", "flv", f"rtmp://127.0.0.1:{srv.port}/live/mala")
        assert await asyncio.wait_for(bad.wait(), 20) != 0
        proc = await asyncio.create_subprocess_exec(
            FFMPEG, "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
            *extra_args, "-f", "flv", f"rtmp://127.0.0.1:{srv.port}/live/clave")
        assert await asyncio.wait_for(proc.wait(), seconds + 20) == 0
        await asyncio.wait_for(done.wait(), 10)
        await srv.stop()
        return inits, pieces
    return asyncio.run(main())


def _decodes(path):
    r = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-f", "null", "-"],
                       capture_output=True, text=True)
    return r.returncode == 0 and not r.stderr.strip()


@needs_ffmpeg
def test_rtmp_a_cmaf_h264_aac(tmp_path):
    inits, pieces = _ingest(tmp_path, ["-c:v", "libx264", "-preset", "veryfast", "-g", "60",
                                       "-bf", "2", "-c:a", "aac"])
    assert len(inits) == 1
    init = inits[0]
    assert init.codecs.startswith("avc1.") and init.codecs.endswith("mp4a.40.2")
    assert (init.video.width, init.video.height) == (640, 360)
    # Segmentos de 2 s (GOP de 60 a 30 fps) en trozos de ~500 ms
    assert pieces[0][0].segment_start
    assert [i.pn for i, _ in pieces] == list(range(len(pieces)))
    starts = [i for i, _ in pieces if i.segment_start]
    assert len(starts) >= 2
    assert all(i.dur <= 600 for i, _ in pieces[:-1])
    out = tmp_path / "todo.mp4"
    out.write_bytes(init.data + b"".join(d for _, d in pieces))
    assert _decodes(out)
    # Entrar a mitad: init + desde el segundo inicio de segmento
    mid = tmp_path / "mitad.mp4"
    k = starts[1].pn
    mid.write_bytes(init.data + b"".join(d for i, d in pieces if i.pn >= k))
    assert _decodes(mid)


@needs_ffmpeg
def test_rtmp_enhanced_hevc(tmp_path):
    enc = subprocess.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    if "libx265" not in enc:
        pytest.skip("ffmpeg sin libx265")
    inits, pieces = _ingest(tmp_path, ["-c:v", "libx265", "-preset", "ultrafast", "-g", "60",
                                       "-c:a", "aac"], seconds=4)
    if not inits or not inits[0].codecs.startswith("hvc1"):
        pytest.skip("este ffmpeg no envía HEVC por Enhanced RTMP")
    out = tmp_path / "hevc.mp4"
    out.write_bytes(inits[0].data + b"".join(d for _, d in pieces))
    assert _decodes(out)


def test_lector_flv():
    seen = []

    class Sink:
        def on_audio(self, ts, body): seen.append(("a", ts, body))
        def on_video(self, ts, body): seen.append(("v", ts, body))
        def on_metadata(self, meta): seen.append(("m", meta))

    def tag(t, ts, body):
        return (bytes([t]) + len(body).to_bytes(3, "big") + (ts & 0xFFFFFF).to_bytes(3, "big")
                + bytes([ts >> 24]) + b"\0\0\0" + body + struct.pack(">I", 11 + len(body)))
    data = (b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00" + tag(9, 0, b"\x17\x00\x00\x00\x00")
            + tag(8, 0x01000005, b"\xaf\x01ab") + tag(18, 0, amf.encode("onMetaData", {"width": 2.0})))
    r = FlvReader(Sink())
    for i in range(0, len(data), 7):      # llega troceado
        r.feed(data[i:i + 7])
    assert seen[0] == ("v", 0, b"\x17\x00\x00\x00\x00")
    assert seen[1] == ("a", 0x01000005, b"\xaf\x01ab")
    assert seen[2] == ("m", {"width": 2.0})
