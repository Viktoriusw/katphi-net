"""
Codificación de mensajes del protocolo.

Un mensaje es (tipo, cabecera, carga):

    [u32 longitud de la cabecera][cabecera JSON UTF-8][carga binaria]

La cabecera lleva siempre ``t`` (tipo, p. ej. ``kad.find_node``). Las
peticiones llevan ``id``; las respuestas, ``re`` con el id de la petición.
Los campos binarios de la cabecera van en base64url (identity.b64).
"""
from __future__ import annotations

from katnet._tr import tr
import json
import struct
from typing import Any, Dict, Tuple

MAX_HEADER = 1 << 20
_U32 = struct.Struct(">I")


class ProtocolError(Exception):
    pass


def encode(header: Dict[str, Any], payload: bytes = b"") -> bytes:
    raw = json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_HEADER:
        raise ProtocolError(tr("cabecera demasiado grande"))
    return _U32.pack(len(raw)) + raw + payload


def decode(data: bytes) -> Tuple[Dict[str, Any], bytes]:
    if len(data) < 4:
        raise ProtocolError(tr("mensaje truncado"))
    (hlen,) = _U32.unpack_from(data)
    if hlen > MAX_HEADER or 4 + hlen > len(data):
        raise ProtocolError(tr("cabecera no válida"))
    try:
        header = json.loads(data[4:4 + hlen].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ProtocolError(tr("cabecera no válida: {e}", e=e)) from None
    if not isinstance(header, dict) or not isinstance(header.get("t"), str):
        raise ProtocolError(tr("mensaje sin tipo"))
    return header, bytes(data[4 + hlen:])


def canonical(obj: Any) -> bytes:
    """JSON canónico (claves ordenadas, sin espacios) para firmar."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


# ── Direcciones ──────────────────────────────────────────────────────────────
# "tcp:1.2.3.4:4710", "tcp:[2001:db8::1]:4710" o "relay:<id del relay en b32>"

def tcp_addr(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"tcp:{host}:{port}"


def parse_tcp_addr(addr: str) -> Tuple[str, int]:
    if not addr.startswith("tcp:"):
        raise ValueError(addr)
    rest = addr[4:]
    host, _, port = rest.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(addr)
    host = host.strip("[]")
    port_i = int(port)
    if not 0 < port_i < 65536:
        raise ValueError(addr)
    return host, port_i


def is_relay_addr(addr: str) -> bool:
    return addr.startswith("relay:")


# "onion:<56 caracteres>.onion:<puerto>": servicio onion v3 (red Tor)

def onion_addr(host: str, port: int) -> str:
    return f"onion:{host}:{port}"


def parse_onion_addr(addr: str) -> Tuple[str, int]:
    from .tor import is_onion
    if not addr.startswith("onion:"):
        raise ValueError(addr)
    host, _, port = addr[6:].rpartition(":")
    if not is_onion(host) or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(addr)
    return host, int(port)


def is_onion_addr(addr: str) -> bool:
    try:
        parse_onion_addr(addr)
        return True
    except ValueError:
        return False
