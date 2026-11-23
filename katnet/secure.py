"""
Canal cifrado y autenticado entre dos nodos.

Funciona sobre cualquier ``Pipe`` (una conexión TCP o un circuito a través de
un relay). Handshake de tres mensajes, parecido a Noise XX:

    I → R   "KTV1I" eI
    R → I   "KTV1R" eR  AEAD(k_r2i, clave_estática_R ‖ firma_R(h))
    I → R               AEAD(k_i2r, clave_estática_I ‖ firma_I(h))

    ss = X25519(efímeras), h = SHA-256("KTV1" ‖ eI ‖ eR)
    k_i2r ‖ k_r2i = HKDF-SHA256(ss, salt=h)

Cada lado firma h con su clave Ed25519 de nodo, así que ambos quedan
autenticados y nadie en medio puede suplantarlos. Las claves efímeras dan
secreto hacia adelante.

Apertura simultánea (hole punching TCP): si los dos extremos envían "KTV1I",
sigue de iniciador el de clave efímera menor y el otro pasa a responder.

Tras el handshake, cada trama es ``[u32 longitud][ChaCha20-Poly1305]`` con un
contador como nonce por dirección.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import hashlib
import struct
from typing import Optional

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey, X25519PublicKey)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .identity import KEY_LEN, SIG_LEN, KeyPair, verify

MAGIC_INIT = b"KTV1I"
MAGIC_RESP = b"KTV1R"
MAX_FRAME = 256 * 1024
HANDSHAKE_TIMEOUT = 10.0
_U32 = struct.Struct(">I")
_TAG = 16


class HandshakeError(Exception):
    pass


class Pipe:
    """Flujo de bytes bidireccional. Lo implementan TCP y los circuitos relay."""

    relayed = False
    remote = ""            # "ip:puerto" observado (vacío si relay)
    local_port = 0

    async def readexactly(self, n: int) -> bytes:
        raise NotImplementedError

    def write(self, data: bytes) -> None:
        raise NotImplementedError

    async def drain(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class TcpPipe(Pipe):
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        peer = writer.get_extra_info("peername") or ("", 0)
        sock = writer.get_extra_info("sockname") or ("", 0)
        self.remote_host = peer[0]
        self.remote_port = peer[1]
        self.remote = f"{peer[0]}:{peer[1]}"
        self.local_port = sock[1] if len(sock) > 1 else 0

    async def readexactly(self, n: int) -> bytes:
        return await self.reader.readexactly(n)

    def write(self, data: bytes) -> None:
        self.writer.write(data)

    async def drain(self) -> None:
        await self.writer.drain()

    def close(self) -> None:
        try:
            self.writer.close()
        except Exception:
            pass


def _x25519_pub(priv: X25519PrivateKey) -> bytes:
    return priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _nonce(counter: int) -> bytes:
    return counter.to_bytes(12, "little")


class SecureChannel:
    def __init__(self, pipe: Pipe, send_key: bytes, recv_key: bytes,
                 remote_id: bytes, initiator: bool):
        self.pipe = pipe
        self._send = ChaCha20Poly1305(send_key)
        self._recv = ChaCha20Poly1305(recv_key)
        self._send_n = 1      # el nonce 0 lo gastó el handshake
        self._recv_n = 1
        self.remote_id = remote_id
        self.initiator = initiator

    async def write_frame(self, plaintext: bytes) -> None:
        if len(plaintext) > MAX_FRAME:
            raise ValueError(tr("trama demasiado grande"))
        ct = self._send.encrypt(_nonce(self._send_n), plaintext, None)
        self._send_n += 1
        self.pipe.write(_U32.pack(len(ct)) + ct)
        await self.pipe.drain()

    async def read_frame(self) -> bytes:
        (n,) = _U32.unpack(await self.pipe.readexactly(4))
        if n > MAX_FRAME + _TAG or n < _TAG:
            raise HandshakeError(tr("trama de tamaño no válido"))
        ct = await self.pipe.readexactly(n)
        pt = self._recv.decrypt(_nonce(self._recv_n), ct, None)
        self._recv_n += 1
        return pt

    def close(self) -> None:
        self.pipe.close()


def _derive(ss: bytes, e_init: bytes, e_resp: bytes):
    h = hashlib.sha256(b"KTV1" + e_init + e_resp).digest()
    okm = HKDF(algorithm=hashes.SHA256(), length=64, salt=h,
               info=b"ktv1 keys").derive(ss)
    return h, okm[:32], okm[32:]


async def _respond(pipe: Pipe, keypair: KeyPair, e_priv: X25519PrivateKey,
                   e_init: bytes, expected: Optional[bytes]) -> SecureChannel:
    e_resp = _x25519_pub(e_priv)
    ss = e_priv.exchange(X25519PublicKey.from_public_bytes(e_init))
    h, k_i2r, k_r2i = _derive(ss, e_init, e_resp)
    body = keypair.public + keypair.sign(b"ktv1-R" + h)
    pipe.write(MAGIC_RESP + e_resp + ChaCha20Poly1305(k_r2i).encrypt(_nonce(0), body, None))
    await pipe.drain()
    ct = await pipe.readexactly(KEY_LEN + SIG_LEN + _TAG)
    try:
        body = ChaCha20Poly1305(k_i2r).decrypt(_nonce(0), ct, None)
    except Exception:
        raise HandshakeError(tr("handshake corrupto")) from None
    remote, sig = body[:KEY_LEN], body[KEY_LEN:]
    if not verify(remote, sig, b"ktv1-I" + h):
        raise HandshakeError(tr("firma del iniciador no válida"))
    if remote == keypair.public:
        raise HandshakeError(tr("conexión con uno mismo"))
    if expected is not None and remote != expected:
        raise HandshakeError(tr("el nodo remoto no es el esperado"))
    return SecureChannel(pipe, k_r2i, k_i2r, remote, initiator=False)


async def _handshake_initiator(pipe: Pipe, keypair: KeyPair,
                               expected: Optional[bytes]) -> SecureChannel:
    e_priv = X25519PrivateKey.generate()
    e_init = _x25519_pub(e_priv)
    pipe.write(MAGIC_INIT + e_init)
    await pipe.drain()
    magic = await pipe.readexactly(5)
    if magic == MAGIC_INIT:
        # Apertura simultánea: los dos se creen iniciadores
        other = await pipe.readexactly(KEY_LEN)
        if other == e_init:
            raise HandshakeError(tr("conexión con uno mismo"))
        if e_init > other:
            return await _respond(pipe, keypair, e_priv, other, expected)
        magic = await pipe.readexactly(5)
    if magic != MAGIC_RESP:
        raise HandshakeError(tr("protocolo desconocido"))
    e_resp = await pipe.readexactly(KEY_LEN)
    ct = await pipe.readexactly(KEY_LEN + SIG_LEN + _TAG)
    ss = e_priv.exchange(X25519PublicKey.from_public_bytes(e_resp))
    h, k_i2r, k_r2i = _derive(ss, e_init, e_resp)
    try:
        body = ChaCha20Poly1305(k_r2i).decrypt(_nonce(0), ct, None)
    except Exception:
        raise HandshakeError(tr("handshake corrupto")) from None
    remote, sig = body[:KEY_LEN], body[KEY_LEN:]
    if not verify(remote, sig, b"ktv1-R" + h):
        raise HandshakeError(tr("firma del respondedor no válida"))
    if remote == keypair.public:
        raise HandshakeError(tr("conexión con uno mismo"))
    if expected is not None and remote != expected:
        raise HandshakeError(tr("el nodo remoto no es el esperado"))
    body = keypair.public + keypair.sign(b"ktv1-I" + h)
    pipe.write(ChaCha20Poly1305(k_i2r).encrypt(_nonce(0), body, None))
    await pipe.drain()
    return SecureChannel(pipe, k_i2r, k_r2i, remote, initiator=True)


async def _handshake_responder(pipe: Pipe, keypair: KeyPair,
                               expected: Optional[bytes]) -> SecureChannel:
    magic = await pipe.readexactly(5)
    if magic != MAGIC_INIT:
        raise HandshakeError(tr("protocolo desconocido"))
    e_init = await pipe.readexactly(KEY_LEN)
    return await _respond(pipe, keypair, X25519PrivateKey.generate(), e_init, expected)


async def handshake(pipe: Pipe, keypair: KeyPair, initiator: bool,
                    expected: Optional[bytes] = None,
                    timeout: float = HANDSHAKE_TIMEOUT) -> SecureChannel:
    fn = _handshake_initiator if initiator else _handshake_responder
    try:
        return await asyncio.wait_for(fn(pipe, keypair, expected), timeout)
    except (asyncio.IncompleteReadError, ConnectionError, OSError) as e:
        raise HandshakeError(tr("conexión cerrada durante el handshake: {e}", e=e)) from None
    except asyncio.TimeoutError:
        raise HandshakeError(tr("tiempo de handshake agotado")) from None
