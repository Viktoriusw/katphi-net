"""Servidor de tickets de Katphi Net Plus para los tests.

Hace lo mismo que /katnet/ticket del backend (app/katnet_tickets.py) con una
clave maestra y una clave diaria propias. ``install`` hace que el cliente
confíe en esa clave maestra en lugar de la real."""
import time
from functools import lru_cache

from cryptography.hazmat.primitives.asymmetric import rsa

from katnet import plus_ticket as pt
from katnet.identity import KeyPair, b64, unb64


@lru_cache(maxsize=1)
def _rsa_key():
    return rsa.generate_private_key(public_exponent=pt.E, key_size=2048)


class TicketServer:
    def __init__(self, nb=None, kid="2026-11-11", master=None):
        self.master = master or KeyPair()
        self.key = _rsa_key()
        n = self.key.public_key().public_numbers().n
        nb = int(time.time()) - 3600 if nb is None else int(nb)
        cert = {"v": 1, "kid": kid, "n": b64(n.to_bytes((n.bit_length() + 7) // 8, "big")),
                "e": pt.E, "nb": nb, "na": nb + pt.VALIDITY_S}
        cert["sig"] = b64(self.master.sign(pt.cert_body(cert)))
        self.cert = cert
        self.seen = []          # lo que recibe el "servidor" (claves cegadas)

    @property
    def master_pub(self) -> str:
        return b64(self.master.public)

    def sign_blinded(self, blinded: str) -> str:
        self.seen.append(blinded)
        priv = self.key.private_numbers()
        n = priv.public_numbers.n
        s = pow(int.from_bytes(unb64(blinded), "big"), priv.d, n)
        return b64(s.to_bytes((n.bit_length() + 7) // 8, "big"))

    def issue(self, key: bytes) -> dict:
        blinded, state = pt.blind(self.cert, key)
        return pt.unblind(state, self.sign_blinded(blinded))


def install(monkeypatch, server: TicketServer) -> TicketServer:
    monkeypatch.setattr(pt, "MASTER_KEYS", [server.master_pub])
    pt._cert_cache.clear()
    return server
