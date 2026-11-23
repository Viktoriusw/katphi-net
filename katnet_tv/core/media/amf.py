"""AMF0: el formato de los comandos RTMP (connect, publish, onMetaData...)."""
from __future__ import annotations

from katnet._tr import tr
import struct
from typing import Any, List, Tuple

NUMBER, BOOLEAN, STRING, OBJECT, NULL, UNDEFINED = 0, 1, 2, 3, 5, 6
ECMA_ARRAY, OBJECT_END, STRICT_ARRAY, DATE, LONG_STRING = 8, 9, 10, 11, 12


class Undefined:
    def __repr__(self):
        return "undefined"


UNDEF = Undefined()


class AmfError(Exception):
    pass


def _read_str(data: bytes, pos: int, long: bool = False) -> Tuple[str, int]:
    if long:
        (n,) = struct.unpack_from(">I", data, pos)
        pos += 4
    else:
        (n,) = struct.unpack_from(">H", data, pos)
        pos += 2
    if pos + n > len(data):
        raise AmfError(tr("cadena truncada"))
    return data[pos:pos + n].decode("utf-8", "replace"), pos + n


def _read_props(data: bytes, pos: int) -> Tuple[dict, int]:
    obj = {}
    while pos + 3 <= len(data):
        if data[pos:pos + 3] == b"\x00\x00\x09":
            return obj, pos + 3
        key, pos = _read_str(data, pos)
        obj[key], pos = read_value(data, pos)
    return obj, pos     # algunos clientes omiten el fin de objeto


def read_value(data: bytes, pos: int) -> Tuple[Any, int]:
    if pos >= len(data):
        raise AmfError(tr("fin de datos"))
    marker = data[pos]
    pos += 1
    if marker == NUMBER:
        return struct.unpack_from(">d", data, pos)[0], pos + 8
    if marker == BOOLEAN:
        return data[pos] != 0, pos + 1
    if marker == STRING:
        return _read_str(data, pos)
    if marker == LONG_STRING:
        return _read_str(data, pos, long=True)
    if marker == OBJECT:
        return _read_props(data, pos)
    if marker == ECMA_ARRAY:
        return _read_props(data, pos + 4)
    if marker == STRICT_ARRAY:
        (n,) = struct.unpack_from(">I", data, pos)
        pos += 4
        out = []
        for _ in range(min(n, 100000)):
            v, pos = read_value(data, pos)
            out.append(v)
        return out, pos
    if marker == NULL:
        return None, pos
    if marker == UNDEFINED:
        return UNDEF, pos
    if marker == DATE:
        return struct.unpack_from(">d", data, pos)[0], pos + 10
    raise AmfError(tr("tipo AMF0 no soportado: {marker}", marker=marker))


def decode_all(data: bytes) -> List[Any]:
    out, pos = [], 0
    while pos < len(data):
        v, pos = read_value(data, pos)
        out.append(v)
    return out


def _write_str(s: str) -> bytes:
    raw = s.encode("utf-8")
    if len(raw) > 0xFFFF:
        return bytes([LONG_STRING]) + struct.pack(">I", len(raw)) + raw
    return bytes([STRING]) + struct.pack(">H", len(raw)) + raw


def write_value(v: Any) -> bytes:
    if v is None:
        return bytes([NULL])
    if v is UNDEF:
        return bytes([UNDEFINED])
    if isinstance(v, bool):
        return bytes([BOOLEAN, 1 if v else 0])
    if isinstance(v, (int, float)):
        return bytes([NUMBER]) + struct.pack(">d", float(v))
    if isinstance(v, str):
        return _write_str(v)
    if isinstance(v, dict):
        out = bytearray([OBJECT])
        for k, val in v.items():
            raw = str(k).encode("utf-8")
            out += struct.pack(">H", len(raw)) + raw + write_value(val)
        out += b"\x00\x00\x09"
        return bytes(out)
    if isinstance(v, (list, tuple)):
        out = bytearray([STRICT_ARRAY]) + struct.pack(">I", len(v))
        for val in v:
            out += write_value(val)
        return bytes(out)
    raise AmfError(tr("no se puede codificar {value}", value=type(v)))


def encode(*values: Any) -> bytes:
    return b"".join(write_value(v) for v in values)
