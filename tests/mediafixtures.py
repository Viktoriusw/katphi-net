"""Init y trozos con el formato real de fmp4.py (los únicos que acepta la red)."""
from katnet_tv.core.media import fmp4
from katnet_tv.core.media.codecs import TrackConfig


def track(fourcc="avc1", kind="video", record=b"\x01\x64\x00\x1e\xff\xe0\x00", **kw):
    return TrackConfig(kind=kind, fourcc=fourcc, record=record, **kw)


def valid_init(video=None, audio=None) -> bytes:
    if video is None and audio is None:
        video = track(width=640, height=360)
    return fmp4.init_segment(video, audio)


def valid_piece(pn: int = 0, payload: bytes = b"\0" * 64) -> bytes:
    half = len(payload) // 2
    return fmp4.fragment(pn + 1, [(fmp4.VIDEO_TRACK, pn * 45000, [(45000, fmp4.FLAG_SYNC, 0, payload[:half])]),
                                  (fmp4.AUDIO_TRACK, pn * 24000, [(24000, fmp4.FLAG_SYNC, 0, payload[half:])])])
