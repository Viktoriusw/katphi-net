"""
Sobres cifrados de extremo a extremo para mensajes.

Mensaje directo (``KM1``): cifrado para la clave X25519 del destinatario con
una clave efímera (solo el destinatario puede abrirlo) y firmado dentro con
la clave Ed25519 del remitente. La firma cubre también la clave del
destinatario, así que un sobre no se puede reenviar a otro como si fuera
para él. Quien transporta o almacena el sobre (otros nodos, el buzón en la
DHT) no ve remitente, contenido ni tamaño exacto (relleno a tramos).

Mensaje de grupo (``KG1``): cifrado con la clave simétrica de la época
actual del grupo y firmado por el remitente.
"""
from __future__ import annotations

from katnet._tr import tr
import hashlib
import json
import secrets
import struct
from typing import Optional, Tuple

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .identity import KeyPair, b64, unb64, verify

MAGIC_DM = b"KM1"
MAGIC_GROUP = b"KG1"
MAX_ENVELOPE = 64 * 1024


class EnvelopeError(Exception):
    pass


def x25519_from_seed(seed: bytes) -> X25519PrivateKey:
    """Clave X25519 de cifrado derivada de la semilla Ed25519 del usuario."""
    raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b"katphi-net x25519").derive(seed)
    return X25519PrivateKey.from_private_bytes(raw)


def x_pub(priv: X25519PrivateKey) -> bytes:
    return priv.public_key().public_bytes(serialization.Encoding.Raw,
                                          serialization.PublicFormat.Raw)


def _pad(data: bytes) -> bytes:
    """Relleno a tramos (256, 512, 1 K, 2 K... ) para no revelar el tamaño."""
    n = len(data) + 4
    size = 256
    while size < n:
        size *= 2
    return struct.pack(">I", len(data)) + data + b"\0" * (size - n)


def _unpad(data: bytes) -> bytes:
    (n,) = struct.unpack(">I", data[:4])
    if n > len(data) - 4:
        raise EnvelopeError(tr("relleno no válido"))
    return data[4:4 + n]


def _inner(sender: KeyPair, body: dict, bind: bytes) -> bytes:
    payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sig = sender.sign(b"katphi-net msg\0" + bind + payload)
    return _pad(sender.public + sig + payload)


def _open_inner(data: bytes, bind: bytes) -> Tuple[bytes, dict]:
    data = _unpad(data)
    if len(data) < 96:
        raise EnvelopeError(tr("sobre demasiado corto"))
    sender, sig, payload = data[:32], data[32:96], data[96:]
    if not verify(sender, sig, b"katphi-net msg\0" + bind + payload):
        raise EnvelopeError(tr("firma del remitente no válida"))
    try:
        body = json.loads(payload.decode("utf-8"))
    except Exception:
        raise EnvelopeError(tr("contenido no válido")) from None
    if not isinstance(body, dict):
        raise EnvelopeError(tr("contenido no válido"))
    return sender, body


def seal(recipient_x: bytes, sender: KeyPair, body: dict) -> bytes:
    eph = X25519PrivateKey.generate()
    eph_pub = x_pub(eph)
    shared = eph.exchange(X25519PublicKey.from_public_bytes(recipient_x))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=eph_pub + recipient_x,
               info=b"katphi-net dm").derive(shared)
    inner = _inner(sender, body, recipient_x)
    env = MAGIC_DM + eph_pub + ChaCha20Poly1305(key).encrypt(b"\0" * 12, inner, MAGIC_DM)
    if len(env) > MAX_ENVELOPE:
        raise EnvelopeError(tr("mensaje demasiado grande"))
    return env


def open_sealed(envelope: bytes, my_x: X25519PrivateKey) -> Tuple[bytes, dict]:
    """Devuelve (clave Ed25519 del remitente, cuerpo)."""
    if not envelope.startswith(MAGIC_DM) or len(envelope) < 3 + 32 + 16:
        raise EnvelopeError(tr("no es un mensaje directo"))
    eph_pub = envelope[3:35]
    mine = x_pub(my_x)
    shared = my_x.exchange(X25519PublicKey.from_public_bytes(eph_pub))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=eph_pub + mine,
               info=b"katphi-net dm").derive(shared)
    try:
        inner = ChaCha20Poly1305(key).decrypt(b"\0" * 12, envelope[35:], MAGIC_DM)
    except Exception:
        raise EnvelopeError(tr("no es para mí o está dañado")) from None
    return _open_inner(inner, mine)


def group_tag(group_id: str, key: bytes) -> str:
    """Identificador público de la época de un grupo (no revela el grupo ni
    se puede calcular sin la clave: quien sale del grupo no lo conoce)."""
    return hashlib.sha256(b"katphi-net group\0" + group_id.encode() + key).hexdigest()[:32]


def seal_group(group_id: str, key: bytes, sender: KeyPair, body: dict) -> bytes:
    tag = bytes.fromhex(group_tag(group_id, key))
    nonce = secrets.token_bytes(12)
    inner = _inner(sender, body, tag)
    env = MAGIC_GROUP + tag + nonce + ChaCha20Poly1305(key).encrypt(nonce, inner, MAGIC_GROUP + tag)
    if len(env) > MAX_ENVELOPE:
        raise EnvelopeError(tr("mensaje demasiado grande"))
    return env


def envelope_group_tag(envelope: bytes) -> Optional[str]:
    if envelope.startswith(MAGIC_GROUP) and len(envelope) > 3 + 16 + 12 + 16:
        return envelope[3:19].hex()
    return None


def open_group(envelope: bytes, key: bytes) -> Tuple[bytes, dict]:
    tag = envelope[3:19]
    try:
        inner = ChaCha20Poly1305(key).decrypt(envelope[19:31], envelope[31:], MAGIC_GROUP + tag)
    except Exception:
        raise EnvelopeError(tr("clave de grupo incorrecta o sobre dañado")) from None
    return _open_inner(inner, tag)


def envelope_id(envelope: bytes) -> str:
    return hashlib.sha256(envelope).hexdigest()[:32]
