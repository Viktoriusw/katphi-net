"""
Tickets de Katphi Net Plus con firma ciega.

Un ticket demuestra a los demás nodos que una clave de Katphi Net (la del
usuario o la de una sala de TV) pertenece a alguien con Katphi Net Plus, sin
que el servidor de Katphi sepa qué clave ha firmado:

1. El servidor publica cada día una clave RSA nueva, certificada con su clave
   maestra Ed25519 (``MASTER_KEYS``, fija en el código). El certificado dice
   desde cuándo y hasta cuándo valen los tickets de ese día (3 días).
2. El plugin "ciega" la clave que quiere certificar (multiplica su hash por un
   número al azar elevado al exponente público) y la manda al servidor con su
   sesión de Katphi.
3. El servidor comprueba que la cuenta tiene Plus y firma lo que recibe, sin
   poder ver la clave original.
4. El plugin quita el factor al azar y obtiene una firma RSA normal sobre el
   hash de su clave: el ticket. Cualquiera puede comprobarlo con el certificado.

El hash es de dominio completo (RSA-FDH): SHA-256 en modo contador hasta 32
bytes más que el módulo, reducido módulo n. Incluye el identificador de la
clave diaria, así que una firma no sirve con otro certificado.

Formato del ticket: ``{"v": 1, "cert": {...}, "s": <firma>}``. La clave a la
que se refiere no va dentro: la pone el contexto (la sala, el dueño del grupo,
quien envía el archivo).
"""
from __future__ import annotations

from katnet._tr import tr
import hashlib
import secrets
import time
from dataclasses import dataclass
from math import gcd
from typing import Dict, Iterable, Optional, Tuple

from .identity import b64, unb64, verify
from .wire import canonical

DOMAIN = b"katnet-plus-ticket/v1"
CERT_DOMAIN = DOMAIN + b"/cert\0"

# Claves públicas maestras del servidor de Katphi (Ed25519, base64 url).
# Varias para poder rotarlas sin romper los tickets en circulación.
MASTER_KEYS = [
    "_YZRa5F5O2Vadbr6HyIukWNpnQ5AEatYLjL_epm5KkE",      # 2026-11-11
]

E = 65537
MIN_BITS = 2048
MAX_BITS = 4096
VALIDITY_S = 3 * 24 * 3600          # lo que vale un ticket como mucho
RENEW_BEFORE_S = 60 * 3600          # se renueva si le quedan menos de 60 h (cada día)
SKEW_S = 10 * 60                    # tolerancia de reloj


def _size(n: int) -> int:
    return (n.bit_length() + 7) // 8


def _i2b(x: int, n: int) -> bytes:
    return x.to_bytes(_size(n), "big")


def _b2i(b: bytes) -> int:
    return int.from_bytes(b, "big")


def fdh(n: int, kid: str, key: bytes) -> int:
    """Hash de dominio completo de ``key`` para la clave diaria ``kid``."""
    want = _size(n) + 32
    seed = DOMAIN + b"\0" + kid.encode("utf-8") + b"\0" + key
    out = b""
    counter = 0
    while len(out) < want:
        out += hashlib.sha256(seed + counter.to_bytes(4, "big")).digest()
        counter += 1
    return _b2i(out[:want]) % n


def cert_body(cert: dict) -> bytes:
    return CERT_DOMAIN + canonical({k: v for k, v in cert.items() if k != "sig"})


_cert_cache: Dict[tuple, Optional[Tuple[int, int]]] = {}


def cert_numbers(cert, master_keys: Optional[Iterable[str]] = None) -> Optional[Tuple[int, int]]:
    """(n, e) si el certificado de la clave diaria es auténtico, o None."""
    keys = tuple(MASTER_KEYS if master_keys is None else master_keys)
    try:
        if not isinstance(cert, dict) or cert.get("v") != 1:
            return None
        kid, nb, na, e = cert["kid"], cert["nb"], cert["na"], cert["e"]
        if not isinstance(kid, str) or not 0 < len(kid) <= 32:
            return None
        if not isinstance(nb, int) or not isinstance(na, int) or not 0 < na - nb <= VALIDITY_S:
            return None
        n = _b2i(unb64(cert["n"]))
        if e != E or not MIN_BITS <= n.bit_length() <= MAX_BITS or n % 2 == 0:
            return None
        sig = unb64(cert["sig"])
        body = cert_body(cert)
    except Exception:
        return None
    cache_key = (keys, body, sig)
    if cache_key in _cert_cache:
        return _cert_cache[cache_key]
    ok = False
    for m in keys:
        try:
            if verify(unb64(m), sig, body):
                ok = True
                break
        except Exception:
            continue
    result = (n, e) if ok else None
    if len(_cert_cache) > 256:
        _cert_cache.clear()
    _cert_cache[cache_key] = result
    return result


def ticket_valid(ticket, key: bytes, at: Optional[float] = None, margin: float = 0,
                 master_keys: Optional[Iterable[str]] = None) -> bool:
    """¿Es ``ticket`` un ticket Plus auténtico para ``key``, válido en el
    instante ``at`` (segundos; ahora si es None) y durante ``margin`` segundos más?"""
    if not isinstance(ticket, dict) or ticket.get("v") != 1 or not isinstance(key, bytes):
        return False
    cert = ticket.get("cert")
    ne = cert_numbers(cert, master_keys)
    if ne is None:
        return False
    n, e = ne
    at = time.time() if at is None else float(at)
    if not cert["nb"] - SKEW_S <= at or at + margin >= cert["na"] + SKEW_S:
        return False
    try:
        s = _b2i(unb64(ticket["s"]))
    except Exception:
        return False
    if not 0 < s < n:
        return False
    return pow(s, e, n) == fdh(n, cert["kid"], key)


def expires_at(ticket) -> int:
    try:
        return int(ticket["cert"]["na"])
    except Exception:
        return 0


@dataclass
class Blinding:
    """Lo que hay que guardar entre pedir la firma y recibirla."""
    key: bytes
    cert: dict
    r: int


def blind(cert: dict, key: bytes, master_keys: Optional[Iterable[str]] = None) -> Tuple[str, Blinding]:
    """Ciega ``key`` para la clave diaria de ``cert``: (mensaje para el servidor, estado)."""
    ne = cert_numbers(cert, master_keys)
    if ne is None:
        raise ValueError(tr("certificado de Katphi Net Plus no válido"))
    n, e = ne
    h = fdh(n, cert["kid"], key)
    while True:
        r = secrets.randbelow(n - 3) + 2
        if gcd(r, n) == 1:
            break
    blinded = (h * pow(r, e, n)) % n
    return b64(_i2b(blinded, n)), Blinding(key, cert, r)


def unblind(state: Blinding, blind_sig: str,
            master_keys: Optional[Iterable[str]] = None) -> dict:
    """Quita el factor al azar de la firma del servidor y comprueba el ticket."""
    ne = cert_numbers(state.cert, master_keys)
    if ne is None:
        raise ValueError(tr("certificado de Katphi Net Plus no válido"))
    n, _e = ne
    s1 = _b2i(unb64(blind_sig))
    if not 0 < s1 < n:
        raise ValueError(tr("firma del servidor fuera de rango"))
    s = (s1 * pow(state.r, -1, n)) % n
    ticket = {"v": 1, "cert": state.cert, "s": b64(_i2b(s, n))}
    if not ticket_valid(ticket, state.key, at=state.cert["nb"], master_keys=master_keys):
        raise ValueError(tr("el servidor ha devuelto una firma que no corresponde"))
    return ticket
