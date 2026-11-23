"""
Lectura de las etiquetas FLV de audio/vídeo que llegan por RTMP.

Vídeo: H.264 clásico (codec id 7) y Enhanced RTMP (FourCC avc1, hvc1, av01, vp09).
Audio: AAC clásico (formato 10) y Enhanced RTMP (FourCC mp4a, Opus).

Cada etiqueta produce o bien una configuración del códec (el registro que va
en la caja avcC/hvcC/av1C/vpcC/esds/dOps del MP4) o bien una muestra.
"""
from __future__ import annotations

from katnet._tr import tr
import struct
from dataclasses import dataclass
from typing import Optional, Tuple

AAC_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
             16000, 12000, 11025, 8000, 7350]


@dataclass
class TrackConfig:
    kind: str           # "video" | "audio"
    fourcc: str         # avc1 hvc1 av01 vp09 | mp4a Opus
    record: bytes       # registro de configuración del códec
    width: int = 0
    height: int = 0
    sample_rate: int = 0
    channels: int = 0
    codec_string: str = ""

    def same_as(self, other: Optional["TrackConfig"]) -> bool:
        return bool(other) and other.fourcc == self.fourcc and other.record == self.record


@dataclass
class Sample:
    kind: str
    dts: int            # ms
    cts: int            # desfase de composición en ms
    key: bool
    data: bytes


def _si24(b: bytes) -> int:
    v = int.from_bytes(b, "big")
    return v - (1 << 24) if v & 0x800000 else v


# ── Vídeo ─────────────────────────────────────────────────────────────────────

def parse_video(ts: int, body: bytes):
    """Devuelve ("config", TrackConfig) | ("sample", Sample) | None."""
    if len(body) < 2:
        return None
    b0 = body[0]
    if b0 & 0x80:   # Enhanced RTMP
        frame_type = (b0 >> 4) & 0x07
        pkt = b0 & 0x0F
        if len(body) < 5:
            return None
        fourcc = body[1:5].decode("latin-1")
        data = body[5:]
        if pkt == 0:    # SequenceStart
            return "config", make_video_config(fourcc, data)
        if pkt == 1:    # CodedFrames (con desfase de composición en avc1/hvc1)
            cts = 0
            if fourcc in ("avc1", "hvc1"):
                cts, data = _si24(data[:3]), data[3:]
            return "sample", Sample("video", ts, cts, frame_type == 1, data)
        if pkt == 3:    # CodedFramesX (sin desfase)
            return "sample", Sample("video", ts, 0, frame_type == 1, data)
        return None
    frame_type = b0 >> 4
    codec = b0 & 0x0F
    if codec != 7 or len(body) < 5:
        return None
    pkt = body[1]
    cts = _si24(body[2:5])
    data = body[5:]
    if pkt == 0:
        return "config", make_video_config("avc1", data)
    if pkt == 1:
        return "sample", Sample("video", ts, cts, frame_type == 1, data)
    return None


def make_video_config(fourcc: str, record: bytes) -> TrackConfig:
    cfg = TrackConfig("video", fourcc, bytes(record))
    try:
        if fourcc == "avc1":
            cfg.codec_string = "avc1.%02x%02x%02x" % (record[1], record[2], record[3])
            sps = _avcc_first_sps(record)
            if sps:
                cfg.width, cfg.height = h264_dimensions(sps)
        elif fourcc == "hvc1":
            cfg.codec_string = hevc_codec_string(record)
        elif fourcc == "av01":
            cfg.codec_string = av1_codec_string(record)
        elif fourcc == "vp09":
            cfg.codec_string = "vp09.%02d.%02d.%02d" % (record[0], record[1], record[2] >> 4)
    except Exception:
        pass
    if not cfg.codec_string:
        cfg.codec_string = fourcc
    return cfg


def _avcc_first_sps(record: bytes) -> Optional[bytes]:
    if len(record) < 8:
        return None
    n = record[5] & 0x1F
    if n < 1:
        return None
    (ln,) = struct.unpack_from(">H", record, 6)
    return record[8:8 + ln]


def hevc_codec_string(rec: bytes) -> str:
    profile_space = rec[1] >> 6
    tier = (rec[1] >> 5) & 1
    profile_idc = rec[1] & 0x1F
    compat = struct.unpack_from(">I", rec, 2)[0]
    rev = int("{:032b}".format(compat)[::-1], 2)
    constraints = rec[6:12]
    level = rec[12]
    space = ["", "A", "B", "C"][profile_space]
    cons = list(constraints)
    while cons and cons[-1] == 0:
        cons.pop()
    out = f"hvc1.{space}{profile_idc}.{rev:X}.{'H' if tier else 'L'}{level}"
    if cons:
        out += "." + ".".join(f"{c:X}" for c in cons)
    return out


def av1_codec_string(rec: bytes) -> str:
    profile = rec[1] >> 5
    level = rec[1] & 0x1F
    tier = "H" if rec[2] & 0x80 else "M"
    high_bd = (rec[2] >> 6) & 1
    twelve = (rec[2] >> 5) & 1
    depth = 12 if (high_bd and twelve) else (10 if high_bd else 8)
    return f"av01.{profile}.{level:02d}{tier}.{depth:02d}"


class _Bits:
    def __init__(self, data: bytes, rbsp: bool = True):
        self.pos = 0
        if not rbsp:
            self.data = bytes(data)
            return
        # quitar bytes de prevención de emulación (00 00 03)
        out = bytearray()
        zeros = 0
        for b in data:
            if zeros >= 2 and b == 3:
                zeros = 0
                continue
            out.append(b)
            zeros = zeros + 1 if b == 0 else 0
        self.data = bytes(out)

    def u(self, n: int) -> int:
        v = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]
            v = (v << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def ue(self) -> int:
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError(tr("exp-golomb no válido"))
        return (1 << zeros) - 1 + self.u(zeros)

    def se(self) -> int:
        v = self.ue()
        return (v + 1) // 2 if v & 1 else -(v // 2)


def h264_dimensions(sps: bytes) -> Tuple[int, int]:
    r = _Bits(sps[1:])
    profile = r.u(8)
    r.u(16)
    r.ue()
    chroma = 1
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        chroma = r.ue()
        if chroma == 3:
            r.u(1)
        r.ue()
        r.ue()
        r.u(1)
        if r.u(1):
            for i in range(8 if chroma != 3 else 12):
                if r.u(1):
                    last, nxt = 8, 8
                    for _ in range(16 if i < 6 else 64):
                        if nxt:
                            nxt = (last + r.se() + 256) % 256
                        last = nxt or last
    r.ue()                      # log2_max_frame_num
    poc = r.ue()
    if poc == 0:
        r.ue()
    elif poc == 1:
        r.u(1)
        r.se()
        r.se()
        for _ in range(r.ue()):
            r.se()
    r.ue()
    r.u(1)
    w_mbs = r.ue() + 1
    h_map = r.ue() + 1
    frame_mbs_only = r.u(1)
    if not frame_mbs_only:
        r.u(1)
    r.u(1)
    width = w_mbs * 16
    height = (2 - frame_mbs_only) * h_map * 16
    if r.u(1):
        cl, cr, ct, cb = r.ue(), r.ue(), r.ue(), r.ue()
        sub_w = 1 if chroma == 3 else 2
        sub_h = 2 if chroma == 1 else 1
        width -= (cl + cr) * (sub_w if chroma else 1)
        height -= (ct + cb) * (sub_h if chroma else 1) * (2 - frame_mbs_only)
    return width, height


# ── Audio ─────────────────────────────────────────────────────────────────────

def parse_audio(ts: int, body: bytes):
    if len(body) < 2:
        return None
    fmt = body[0] >> 4
    if fmt == 9:    # Enhanced RTMP
        pkt = body[0] & 0x0F
        if len(body) < 5:
            return None
        fourcc = body[1:5].decode("latin-1")
        data = body[5:]
        if pkt == 0:
            return "config", make_audio_config(fourcc, data)
        if pkt == 1:
            return "sample", Sample("audio", ts, 0, True, data)
        return None
    if fmt != 10:
        return None
    if body[1] == 0:
        return "config", make_audio_config("mp4a", body[2:])
    return "sample", Sample("audio", ts, 0, True, body[2:])


def make_audio_config(fourcc: str, record: bytes) -> TrackConfig:
    cfg = TrackConfig("audio", fourcc, bytes(record))
    if fourcc == "mp4a":
        r = _Bits(record, rbsp=False) if len(record) >= 2 else None
        if r:
            aot = r.u(5)
            if aot == 31:
                aot = 32 + r.u(6)
            idx = r.u(4)
            rate = r.u(24) if idx == 15 else (AAC_RATES[idx] if idx < len(AAC_RATES) else 44100)
            cfg.channels = r.u(4) or 2
            cfg.sample_rate = rate
            cfg.codec_string = f"mp4a.40.{aot}"
    elif fourcc == "Opus":
        # OpusHead: "OpusHead" ver canales preskip(le16) tasa(le32) ganancia(le16) familia
        if record[:8] == b"OpusHead" and len(record) >= 19:
            cfg.channels = record[9]
        cfg.sample_rate = 48000
        cfg.codec_string = "opus"
    return cfg


def audio_frame_ms(cfg: TrackConfig) -> float:
    if cfg.fourcc == "mp4a" and cfg.sample_rate:
        return 1024 * 1000 / cfg.sample_rate
    return 20.0
