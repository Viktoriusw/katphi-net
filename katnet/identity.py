"""
Identidades criptográficas de Katphi Net.

Todo en la red se identifica por una clave pública Ed25519 de 32 bytes:

- ID de nodo: la clave del nodo (cifra y autentica las conexiones).
- ID de sala: la clave de la sala. Solo quien tiene la privada puede anunciar
  la sala, firmar sus segmentos de vídeo y su lista de moderación.
- ID de usuario: la clave con la que se firman los mensajes de chat.

Para mostrarlas se codifican en base32 sin relleno y en minúsculas.
"""
from __future__ import annotations

from katnet._tr import tr
import base64
import hashlib
import os
from pathlib import Path
from typing import Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey, Ed25519PublicKey)

KEY_LEN = 32
SIG_LEN = 64


def b32(data: bytes) -> str:
    return base64.b32encode(data).decode("ascii").rstrip("=").lower()


def unb32(text: str) -> bytes:
    text = text.strip().upper()
    text += "=" * (-len(text) % 8)
    return base64.b32decode(text)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def unb64(text: str) -> bytes:
    text += "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text)


def short_id(key: bytes) -> str:
    return b32(key)[:8]


def parse_key(text: str) -> bytes:
    """Clave pública desde base32 (como la muestra la UI) o base64url."""
    text = (text or "").strip()
    for decode in (unb32, unb64):
        try:
            key = decode(text)
        except Exception:
            continue
        if len(key) == KEY_LEN:
            return key
    raise ValueError(tr("ID no válido"))


def verify(public_key: bytes, signature: bytes, data: bytes) -> bool:
    if len(public_key) != KEY_LEN or len(signature) != SIG_LEN:
        return False
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, data)
        return True
    except (InvalidSignature, ValueError):
        return False


def dht_key(data: bytes) -> bytes:
    """Clave de 256 bits en el espacio de Kademlia."""
    return hashlib.sha256(data).digest()


class KeyPair:
    __slots__ = ("_private", "public")

    def __init__(self, private: Optional[Ed25519PrivateKey] = None):
        self._private = private or Ed25519PrivateKey.generate()
        self.public = self._private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)

    @classmethod
    def from_seed(cls, seed: bytes) -> "KeyPair":
        return cls(Ed25519PrivateKey.from_private_bytes(seed))

    def seed(self) -> bytes:
        return self._private.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
            serialization.NoEncryption())

    def sign(self, data: bytes) -> bytes:
        return self._private.sign(data)

    @property
    def id_text(self) -> str:
        return b32(self.public)

    @classmethod
    def load_or_create(cls, path: Path) -> "KeyPair":
        """Clave persistente en un fichero de 32 bytes con permisos 0600."""
        path = Path(path)
        if path.exists():
            seed = path.read_bytes()
            if len(seed) == KEY_LEN:
                return cls.from_seed(seed)
        kp = cls()
        write_secret(path, kp.seed())
        return kp


def write_secret(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)
