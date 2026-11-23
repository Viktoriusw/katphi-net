"""
Trozos de vídeo e inits firmados con la clave de la sala.

Cualquier nodo que reciba un trozo comprueba la firma antes de guardarlo o
reenviarlo: un nodo intermedio no puede alterar ni inventar vídeo.
"""
from __future__ import annotations

from katnet._tr import tr
import hashlib
import struct
from dataclasses import dataclass

from katnet.identity import KeyPair, b64, unb64, verify
from ..media.segmenter import PieceInfo

_PIECE = struct.Struct(">QIHBqII")


def swarm_id(room: bytes, rendition: str) -> bytes:
    return hashlib.sha256(b"ktv-swarm\0" + room + rendition.encode("utf-8")).digest()[:16]


@dataclass
class Piece:
    info: PieceInfo
    data: bytes
    sig: bytes = b""

    @property
    def pn(self) -> int:
        return self.info.pn

    def signed_bytes(self, sid: bytes) -> bytes:
        i = self.info
        return (b"ktv-piece\0" + sid + _PIECE.pack(i.pn, i.seg, i.part, i.flags, i.dts, i.dur, i.iv)
                + hashlib.sha256(self.data).digest())

    def sign(self, room_key: KeyPair, sid: bytes) -> "Piece":
        self.sig = room_key.sign(self.signed_bytes(sid))
        return self

    def verify(self, room: bytes, sid: bytes) -> bool:
        return verify(room, self.sig, self.signed_bytes(sid))

    def header(self) -> dict:
        i = self.info
        return {"pn": i.pn, "seg": i.seg, "part": i.part, "fl": i.flags, "dts": i.dts,
                "dur": i.dur, "iv": i.iv, "sig": b64(self.sig)}

    @classmethod
    def from_header(cls, h: dict, data: bytes) -> "Piece":
        info = PieceInfo(int(h["pn"]), int(h["seg"]), int(h["part"]), int(h["fl"]),
                         int(h["dts"]), int(h["dur"]), int(h["iv"]))
        if info.pn < 0 or info.dur < 0 or info.dur > 60000:
            raise ValueError(tr("trozo no válido"))
        return cls(info, data, unb64(h["sig"]))


@dataclass
class InitRecord:
    iv: int
    data: bytes
    codecs: str
    sig: bytes = b""

    def signed_bytes(self, sid: bytes) -> bytes:
        return (b"ktv-init\0" + sid + struct.pack(">I", self.iv)
                + hashlib.sha256(self.data).digest() + self.codecs.encode("utf-8"))

    def sign(self, room_key: KeyPair, sid: bytes) -> "InitRecord":
        self.sig = room_key.sign(self.signed_bytes(sid))
        return self

    def verify(self, room: bytes, sid: bytes) -> bool:
        return verify(room, self.sig, self.signed_bytes(sid))

    def header(self) -> dict:
        return {"iv": self.iv, "codecs": self.codecs, "sig": b64(self.sig)}

    @classmethod
    def from_header(cls, h: dict, data: bytes) -> "InitRecord":
        return cls(int(h["iv"]), data, str(h.get("codecs", ""))[:200], unb64(h["sig"]))
