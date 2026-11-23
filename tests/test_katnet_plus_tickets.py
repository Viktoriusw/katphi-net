"""Tickets de Katphi Net Plus con firma ciega (F5): el servidor firma sin ver la
clave, los tickets se guardan en el nodo y los clientes oficiales rechazan lo
que necesita Plus si no lleva un ticket válido."""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from katnet import plus_ticket as pt  # noqa: E402
from katnet.config import Settings  # noqa: E402
from katnet.identity import KeyPair, b32, b64  # noqa: E402
from katnet.plus import FREE_MAX_FILE_BYTES, PlusRequired, PlusUnverified  # noqa: E402
from katnet_chat.core.messenger import private_group_ok, private_proof_body  # noqa: E402
from katnet_files.core.files import offer_allowed  # noqa: E402
from katnet_tv.core.directory import build_announcement  # noqa: E402
from katnet_tv.core.media.validate import init_video_height  # noqa: E402
from mediafixtures import track, valid_init  # noqa: E402
from nodes import make_node  # noqa: E402
from plus_tickets import TicketServer, install  # noqa: E402


@pytest.fixture
def server(monkeypatch):
    return install(monkeypatch, TicketServer())


def settings(**kw):
    return Settings(network="clear", listen_host="127.0.0.1", listen_port=0, upnp=False,
                    lan_discovery=False, bootstrap=[], dns_seeds=[], rtmp_port=0,
                    low_quality=False, upload_kbps=0, **kw)


def node(path):
    return make_node(path, settings(files_dir=str(path) + "_dl"), enable_rtmp=False, enable_http=False)


# ── Criptografía ─────────────────────────────────────────────────────────

def test_ticket_ciego_ida_y_vuelta(server):
    key, other = KeyPair().public, KeyPair().public
    t = server.issue(key)
    assert pt.ticket_valid(t, key)
    assert not pt.ticket_valid(t, other)
    # Caducado y aún no válido
    assert not pt.ticket_valid(t, key, at=server.cert["na"] + pt.SKEW_S + 1)
    assert not pt.ticket_valid(t, key, at=server.cert["nb"] - pt.SKEW_S - 1)
    # Margen: válido ahora pero no dentro de 3 días
    assert not pt.ticket_valid(t, key, margin=pt.VALIDITY_S)
    # Certificado alterado (más validez) o firmado por otra clave maestra
    longer = dict(t, cert=dict(t["cert"], na=t["cert"]["na"] + 86400))
    assert not pt.ticket_valid(longer, key)
    assert not pt.ticket_valid(t, key, master_keys=[b64(KeyPair().public)])
    # Firma de otra clave
    assert not pt.ticket_valid(dict(t, s=server.issue(other)["s"]), key)
    assert not pt.ticket_valid(None, key) and not pt.ticket_valid({"v": 1}, key)


def test_el_servidor_no_ve_la_clave(server):
    key = KeyPair().public
    server.issue(key)
    server.issue(key)
    n = int.from_bytes(pt.unb64(server.cert["n"]), "big")
    first, second = (int.from_bytes(pt.unb64(b), "big") for b in server.seen)
    # Cada petición va cegada con un factor distinto y ninguna es el hash de la clave
    assert first != second
    assert pt.fdh(n, server.cert["kid"], key) not in (first, second)


def test_desde_otro_certificado_no_vale(server, monkeypatch):
    key = KeyPair().public
    t = server.issue(key)
    otro = TicketServer(kid="2026-11-12", master=server.master)
    # Misma clave RSA, otro día: la firma no sirve con el otro certificado (el kid va en el hash)
    assert not pt.ticket_valid(dict(t, cert=otro.cert), key)


# ── Nodo ─────────────────────────────────────────────────────────────────

def test_nodo_pide_guarda_y_renueva_tickets(tmp_path, server):
    n = node(tmp_path / "n")
    tv = n.feature("tv")
    room = tv.create_room("Mi sala")
    room_key = tv.rooms[room["room_id"]].key.public
    assert n.plus_ticket_needs() == []                       # sin Plus no se pide nada
    n.set_plus(True)
    needs = n.plus_ticket_needs()
    assert set(needs) == {b64(n.user_key.public), b64(room_key)}
    assert n.status()["plus_verified"] is False

    tickets = {k: server.issue(pt.unb64(k)) for k in needs}
    tickets[b64(KeyPair().public)] = server.issue(KeyPair().public)   # clave ajena: se ignora
    assert n.add_plus_tickets(tickets) == 2
    assert n.plus_ticket_needs() == []
    assert n.plus_ticket(room_key) is not None and n.status()["plus_verified"] is True
    assert (tmp_path / "n" / "plus_tickets.json").stat().st_mode & 0o077 == 0

    # Se guardan en disco
    n2 = node(tmp_path / "n")
    assert n2.plus_ticket(n2.user_key.public) is not None

    # Un ticket que caduca en menos de 60 h se vuelve a pedir
    old = TicketServer(nb=int(time.time()) - 2 * 86400, master=server.master)
    n2.add_plus_tickets({b64(n2.user_key.public): old.issue(n2.user_key.public)})
    n2.set_plus(True)
    assert b64(n2.user_key.public) in n2.plus_ticket_needs()


# ── Chat: grupos privados ────────────────────────────────────────────────

def _private_state(gid, owner: KeyPair, ticket, at_ms=None):
    at = int(time.time() * 1000) if at_ms is None else at_ms
    return {"group": gid, "public": False,
            "plus": {"k": b64(owner.public), "t": ticket, "at": at,
                     "gs": b64(owner.sign(private_proof_body(gid, at)))}}


def test_prueba_de_grupo_privado(server):
    owner = KeyPair()
    gid = b32(os.urandom(16))
    ticket = server.issue(owner.public)
    assert private_group_ok({"group": gid})                         # anterior a la 1.2
    assert private_group_ok({"group": gid, "public": True})
    assert not private_group_ok({"group": gid, "public": False})    # privado sin prueba
    assert private_group_ok(_private_state(gid, owner, ticket))
    # La prueba no se puede copiar a otro grupo
    st = _private_state(gid, owner, ticket)
    st["group"] = b32(os.urandom(16))
    assert not private_group_ok(st)
    # Ticket de otra persona o fuera de su validez, o fechada en el futuro
    assert not private_group_ok(_private_state(gid, owner, server.issue(KeyPair().public)))
    late = (server.cert["na"] + pt.SKEW_S + 60) * 1000
    assert not private_group_ok(_private_state(gid, owner, ticket, at_ms=late))
    assert not private_group_ok(_private_state(gid, owner, ticket, at_ms=int((time.time() + 3600) * 1000)))


def test_crear_grupo_privado_exige_ticket(tmp_path, server):
    async def main():
        n = node(tmp_path / "n")
        await n.start()
        try:
            await n.vault_create("clave-de-prueba-larga", 256)
            m = n.feature("chat").messenger
            with pytest.raises(PlusRequired):
                await n.create_group("Secreto", [], public=False)
            n.set_plus(True)
            with pytest.raises(PlusUnverified):
                await n.create_group("Secreto", [], public=False)
            n.add_plus_tickets({b64(n.user_key.public): server.issue(n.user_key.public)})
            conv = await n.create_group("Secreto", [], public=False)
            state = m.groups[conv["gid"]]["state"]
            assert state["public"] is False and private_group_ok(state)
        finally:
            await n.stop()

    asyncio.run(asyncio.wait_for(main(), 60))


# ── Files: archivos de más de 100 MB ─────────────────────────────────────

def test_ofertas_grandes_necesitan_ticket(tmp_path, server):
    sender = KeyPair()
    big = {"xfer": "x", "token": "t", "size": FREE_MAX_FILE_BYTES + 1}
    assert offer_allowed({"size": 10}, b64(sender.public))
    assert not offer_allowed(big, b64(sender.public))
    assert offer_allowed(dict(big, plus=server.issue(sender.public)), b64(sender.public))
    assert not offer_allowed(dict(big, plus=server.issue(KeyPair().public)), b64(sender.public))

    n = node(tmp_path / "n")
    files = n.feature("files").files
    path = tmp_path / "grande.bin"
    with open(path, "wb") as f:
        f.truncate(FREE_MAX_FILE_BYTES + 1)

    async def main():
        n.set_plus(True)
        with pytest.raises(PlusUnverified):
            await files.offer_from_path(str(path))
        n.add_plus_tickets({b64(n.user_key.public): server.issue(n.user_key.public)})
        offer = await files.offer_from_path(str(path))
        assert offer_allowed(offer, b64(n.user_key.public))

    asyncio.run(main())


# ── TV: emisiones de más de 720p ─────────────────────────────────────────

def test_alto_del_video_desde_el_init():
    assert init_video_height(valid_init(track(width=1920, height=1080))) == 1080
    assert init_video_height(valid_init(track(width=1280, height=720))) == 720
    assert init_video_height(valid_init(None, track(fourcc="mp4a", kind="audio", record=b"\x12\x10"))) == 0


def test_sala_hd_necesita_ticket(tmp_path, server):
    n = node(tmp_path / "n")
    tv = n.feature("tv")
    room = tv.create_room("Sala HD")
    key = tv.rooms[room["room_id"]].key
    n.set_plus(True)
    assert tv.max_broadcast_height(key.public) == 720           # Plus sin ticket de la sala
    n.add_plus_tickets({b64(key.public): server.issue(key.public)})
    assert tv.max_broadcast_height(key.public) is None

    # El espectador decide por el anuncio de la sala
    from katnet_tv.core.directory import RoomInfo
    assert tv.room_hd_allowed(key.public) is None              # anuncio desconocido
    plain = build_announcement(key, {"title": "Sala HD", "node": b64(b"n" * 32)}, 1)
    tv.directory.rooms[b32(key.public)] = RoomInfo(plain, time.time())
    assert tv.room_hd_allowed(key.public) is False
    signed = build_announcement(key, {"title": "Sala HD", "node": b64(b"n" * 32),
                                      "plus": n.plus_ticket(key.public)}, 2)
    tv.directory.rooms[b32(key.public)] = RoomInfo(signed, time.time())
    assert tv.room_hd_allowed(key.public) is True


# ── Navegador: pedir los tickets con la sesión de Katphi ─────────────────

def test_el_navegador_pide_los_tickets_cegados(server, monkeypatch):
    import types
    from types import SimpleNamespace

    from PySide6.QtCore import QObject

    from katnet.ui import plus_watch

    keys = [KeyPair().public for _ in range(10)]          # más de un lote (8 por petición)
    calls = []

    def make_request(method, endpoint, **kw):
        calls.append((method, endpoint))
        if endpoint == "/katnet/ticket/key":
            return SimpleNamespace(success=True, data={"cert": server.cert}, message="", status_code=200)
        body = kw["json"]
        assert body["kid"] == server.cert["kid"] and len(body["blinded"]) <= 8
        for b in body["blinded"]:                          # el servidor solo ve claves cegadas
            assert all(b != b64(k) for k in keys)
        return SimpleNamespace(success=True, message="", status_code=200,
                               data={"signatures": [server.sign_blinded(b) for b in body["blinded"]]})

    bi = SimpleNamespace(_make_request=make_request)
    monkeypatch.setitem(sys.modules, "backend_integration", types.SimpleNamespace(backend_integration=bi))

    class Bridge:
        ready = True
        delivered = None

        def call(self, method, *args, on_done=None, on_error=None):
            if method == "plus_ticket_needs":
                on_done([b64(k) for k in keys])
            elif method == "add_plus_tickets":
                Bridge.delivered = args[0]

    class Runtime(QObject):
        bridge = Bridge()

    fetcher = plus_watch.TicketFetcher(Runtime())
    fetcher._fetch([b64(k) for k in keys])                 # lo que hace el hilo
    assert [c[1] for c in calls].count("/katnet/ticket") == 2
    got = Bridge.delivered
    assert set(got) == {b64(k) for k in keys}
    assert all(pt.ticket_valid(got[b64(k)], k) for k in keys)

    # Si el servidor dice que no (cuenta sin Plus) se espera antes de reintentar
    def denied(method, endpoint, **kw):
        if endpoint == "/katnet/ticket/key":
            return SimpleNamespace(success=True, data={"cert": server.cert}, message="", status_code=200)
        return SimpleNamespace(success=False, data=None, message="sin Plus", status_code=403)
    bi._make_request = denied
    Bridge.delivered = None
    fetcher._fetch([b64(keys[0])])
    assert Bridge.delivered is None and fetcher.next_try > time.time() + 60
