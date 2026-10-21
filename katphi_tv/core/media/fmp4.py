"""
Escritura de MP4 fragmentado (CMAF).

- ``init_segment``: ftyp + moov con una pista por códec (sin muestras).
- ``fragment``: moof + mdat con las muestras de un trozo (piece).

Es lo que consumen tanto MSE en un navegador como FFmpeg (QtMultimedia,
mpv, VLC) leyendo un flujo progresivo: init y después fragmentos.
"""
from __future__ import annotations

import struct
from typing import List, Optional, Sequence, Tuple

from .codecs import TrackConfig

VIDEO_TIMESCALE = 90000
VIDEO_TRACK = 1
AUDIO_TRACK = 2

LIVE_DURATION_MS = 24 * 3600 * 1000
FLAG_SYNC = 0x02000000
FLAG_NON_SYNC = 0x01010000

_MATRIX = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)


def box(typ: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I", 8 + len(body)) + typ + body


def fullbox(typ: bytes, version: int, flags: int, *parts: bytes) -> bytes:
    return box(typ, struct.pack(">I", (version << 24) | flags), *parts)


def audio_timescale(cfg: TrackConfig) -> int:
    return 48000 if cfg.fourcc == "Opus" else (cfg.sample_rate or 48000)


def _visual_entry(cfg: TrackConfig) -> bytes:
    fourcc = cfg.fourcc.encode("latin-1")
    config_box = {
        "avc1": lambda r: box(b"avcC", r),
        "hvc1": lambda r: box(b"hvcC", r),
        "av01": lambda r: box(b"av1C", r),
        "vp09": lambda r: fullbox(b"vpcC", 1, 0, r),
    }[cfg.fourcc](cfg.record)
    w, h = cfg.width or 1280, cfg.height or 720
    body = (b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 16
            + struct.pack(">HHIIIH", w, h, 0x00480000, 0x00480000, 0, 1)
            + b"\0" * 32 + struct.pack(">Hh", 0x0018, -1) + config_box)
    return box(fourcc, body)


def _esds(asc: bytes) -> bytes:
    def desc(tag: int, payload: bytes) -> bytes:
        n = len(payload)
        size = bytes([0x80 | ((n >> 21) & 0x7F), 0x80 | ((n >> 14) & 0x7F),
                      0x80 | ((n >> 7) & 0x7F), n & 0x7F])
        return bytes([tag]) + size + payload
    dsi = desc(0x05, asc)
    dcd = desc(0x04, struct.pack(">BBIII", 0x40, 0x15, 0, 0, 0)[:13] + dsi)
    es = desc(0x03, struct.pack(">HB", AUDIO_TRACK, 0) + dcd + desc(0x06, b"\x02"))
    return fullbox(b"esds", 0, 0, es)


def _dops(opus_head: bytes, channels: int) -> bytes:
    if opus_head[:8] == b"OpusHead" and len(opus_head) >= 19:
        ch = opus_head[9]
        preskip, rate, gain = struct.unpack_from("<HIh", opus_head, 10)
        family = opus_head[18]
        extra = opus_head[19:19 + 2 + ch] if family else b""
    else:
        ch, preskip, rate, gain, family, extra = channels or 2, 312, 48000, 0, 0, b""
    return box(b"dOps", struct.pack(">BBHIhB", 0, ch, preskip, rate, gain, family) + extra)


def _audio_entry(cfg: TrackConfig) -> bytes:
    rate = audio_timescale(cfg)
    ch = cfg.channels or 2
    head = (b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 8
            + struct.pack(">HHHHI", ch, 16, 0, 0, (rate if rate < 65536 else 0) << 16))
    if cfg.fourcc == "Opus":
        return box(b"Opus", head + _dops(cfg.record, ch))
    return box(b"mp4a", head + _esds(cfg.record))


def _trak(track_id: int, cfg: TrackConfig, timescale: int) -> bytes:
    video = cfg.kind == "video"
    w, h = (cfg.width or 1280, cfg.height or 720) if video else (0, 0)
    tkhd = fullbox(b"tkhd", 0, 3, struct.pack(">IIIII", 0, 0, track_id, 0, LIVE_DURATION_MS),
                   b"\0" * 8,
                   struct.pack(">hhhH", 0, 0, 0 if video else 0x0100, 0), _MATRIX,
                   struct.pack(">II", w << 16, h << 16))
    mdhd = fullbox(b"mdhd", 1, 0, struct.pack(">QQIQHH", 0, 0, timescale,
                                              LIVE_DURATION_MS * timescale // 1000, 0x55C4, 0))
    hdlr = fullbox(b"hdlr", 0, 0, struct.pack(">I", 0), b"vide" if video else b"soun",
                   b"\0" * 12, (b"VideoHandler" if video else b"SoundHandler") + b"\0")
    media_header = (fullbox(b"vmhd", 0, 1, b"\0" * 8) if video
                    else fullbox(b"smhd", 0, 0, b"\0" * 4))
    dinf = box(b"dinf", fullbox(b"dref", 0, 0, struct.pack(">I", 1), fullbox(b"url ", 0, 1)))
    entry = _visual_entry(cfg) if video else _audio_entry(cfg)
    stbl = box(b"stbl",
               fullbox(b"stsd", 0, 0, struct.pack(">I", 1), entry),
               fullbox(b"stts", 0, 0, struct.pack(">I", 0)),
               fullbox(b"stsc", 0, 0, struct.pack(">I", 0)),
               fullbox(b"stsz", 0, 0, struct.pack(">II", 0, 0)),
               fullbox(b"stco", 0, 0, struct.pack(">I", 0)))
    minf = box(b"minf", media_header, dinf, stbl)
    return box(b"trak", tkhd, box(b"mdia", mdhd, hdlr, minf))


def init_segment(video: Optional[TrackConfig], audio: Optional[TrackConfig]) -> bytes:
    ftyp = box(b"ftyp", b"iso6", struct.pack(">I", 0), b"iso6cmfcisommp41")
    mvhd = fullbox(b"mvhd", 0, 0, struct.pack(">IIII", 0, 0, 1000, LIVE_DURATION_MS),
                   struct.pack(">IH", 0x00010000, 0x0100), b"\0" * 10, _MATRIX, b"\0" * 24,
                   struct.pack(">I", 3))
    traks, trexs = [], []
    if video:
        traks.append(_trak(VIDEO_TRACK, video, VIDEO_TIMESCALE))
        trexs.append(fullbox(b"trex", 0, 0, struct.pack(">IIIII", VIDEO_TRACK, 1, 0, 0, 0)))
    if audio:
        traks.append(_trak(AUDIO_TRACK, audio, audio_timescale(audio)))
        trexs.append(fullbox(b"trex", 0, 0, struct.pack(">IIIII", AUDIO_TRACK, 1, 0, 0, 0)))
    # Duración declarada de 24 h (mehd): para FFmpeg/QtMultimedia es un flujo
    # largo y no un fichero de 1 s, así que no da "fin del medio" en directo
    mehd = fullbox(b"mehd", 1, 0, struct.pack(">Q", LIVE_DURATION_MS))
    return ftyp + box(b"moov", mvhd, *traks, box(b"mvex", mehd, *trexs))


# (duración, flags, desfase de composición, datos) en la escala de la pista
FragSample = Tuple[int, int, int, bytes]


def fragment(sequence: int, tracks: Sequence[Tuple[int, int, List[FragSample]]]) -> bytes:
    """``tracks``: [(track_id, base_decode_time, muestras)] con al menos una muestra."""
    tracks = [t for t in tracks if t[2]]

    def build(offsets: List[int]) -> bytes:
        trafs = []
        for (track_id, base, samples), off in zip(tracks, offsets):
            entries = b"".join(struct.pack(">IIIi", d, len(data), f, c)
                               for d, f, c, data in samples)
            trafs.append(box(b"traf",
                             fullbox(b"tfhd", 0, 0x020000, struct.pack(">I", track_id)),
                             fullbox(b"tfdt", 1, 0, struct.pack(">Q", max(0, base))),
                             fullbox(b"trun", 1, 0x000F01,
                                     struct.pack(">Ii", len(samples), off), entries)))
        return box(b"moof", fullbox(b"mfhd", 0, 0, struct.pack(">I", sequence)), *trafs)

    moof_len = len(build([0] * len(tracks)))
    offsets, pos = [], moof_len + 8
    for _, _, samples in tracks:
        offsets.append(pos)
        pos += sum(len(s[3]) for s in samples)
    moof = build(offsets)
    mdat = box(b"mdat", b"".join(s[3] for _, _, samples in tracks for s in samples))
    return moof + mdat
