"""Grupos públicos de Katphi Chat: directorio, entrada abierta, vetos y
grupos privados solo con Katphi Net Plus."""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from katnet.config import Settings  # noqa: E402
from katnet.identity import KeyPair, b32, b64  # noqa: E402
from katnet.plus import PlusRequired, PlusUnverified  # noqa: E402
from katnet_chat.core.groupdir import build_announcement, validate_announcement  # noqa: E402
from nodes import make_node  # noqa: E402
from plus_tickets import TicketServer, install  # noqa: E402

PASS = "contraseña de prueba"


def settings(boot=None, **kw):
    return Settings(network="clear", listen_host="127.0.0.1", listen_port=0, upnp=False,
                    lan_discovery=False, bootstrap=[boot] if boot else [], dns_seeds=[],
                    announce_loopback=True, rtmp_port=0, low_quality=False, upload_kbps=0, **kw)


async def until(cond, timeout=30, step=0.2):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        try:
            if cond():
                return True
        except Exception:
            pass
        await asyncio.sleep(step)
    return cond()


async def start(tmp, name, boot=None):
    n = make_node(tmp / name, settings(boot, files_dir=str(tmp / f"dl_{name}")),
                  enable_rtmp=False, enable_http=False, tv=False)
    await n.start()
    n.set_nickname(name)
    await n.vault_create(PASS, 256)
    if boot:
        assert await until(lambda: n.host.connections, 10)
    await n.users.publish_locator()
    return n


def uid(n):
    return b32(n.user_key.public)


def test_anuncio_firmado_y_validado():
    k = KeyPair()
    gid = b32(os.urandom(16))
    ann = build_announcement(k, {"gid": gid, "name": "Cocina", "about": "", "kind": "group",
                                 "members": 3, "nick": "ana"}, 1)
    assert validate_announcement(ann) is None
    bad = dict(ann, name="Otra cosa")
    assert validate_announcement(bad) in ("prueba de trabajo", "firma")
    assert validate_announcement(dict(ann, kind="spam")) is not None


def test_grupo_publico_de_punta_a_punta(tmp_path, monkeypatch):
    server = install(monkeypatch, TicketServer())

    async def main():
        boot = await start(tmp_path, "boot")
        addr = boot.node_address()
        ana = await start(tmp_path, "ana", addr)
        beto = await start(tmp_path, "beto", addr)
        carla = await start(tmp_path, "carla", addr)
        try:
            # Sin Plus: un grupo es público por defecto y privado no se puede
            with pytest.raises(PlusRequired):
                await ana.create_group("Secreto", [], public=False)
            conv = await ana.create_group("Club de lectura", [], about="Libros")
            gid = conv["gid"]
            assert ana.group_info(gid)["public"] is True

            # Aparece en el directorio de los demás
            assert await until(lambda: any(g["gid"] == gid for g in beto.public_groups()), 30)
            g = next(g for g in beto.public_groups("lectura") if g["gid"] == gid)
            assert g["name"] == "Club de lectura" and g["admin"] == uid(ana) and not g["joined"]
            assert beto.public_groups("cocina") == []

            # Entrar sin invitación: el administrador acepta solo
            await beto.join_public(gid)
            assert await until(lambda: gid in beto.feature("chat").messenger.groups, 40)
            assert await until(lambda: len(ana.group_info(gid)["members"]) == 2, 20)

            # Mensajes entre miembros
            await ana.send_message("g:" + gid, "hola grupo")
            msgs = lambda: beto.feature("chat").messenger.messages("g:" + gid)  # noqa: E731
            assert await until(lambda: any(m.get("text") == "hola grupo" for m in msgs()), 30)

            # Expulsado = vetado: no puede volver a entrar solo
            await ana.group_remove(gid, uid(beto))
            assert await until(lambda: gid not in beto.feature("chat").messenger.groups, 30)
            await beto.join_public(gid)
            await asyncio.sleep(5)
            assert gid not in beto.feature("chat").messenger.groups
            assert ana.group_info(gid)["banned"] == 1

            # Hacer privado un grupo necesita Plus; con Plus sale del directorio
            with pytest.raises(PlusRequired):
                await ana.group_update(gid, public=False)
            ana.set_plus(True)
            with pytest.raises(PlusUnverified):          # Plus sin ticket firmado
                await ana.group_update(gid, public=False)
            ana.add_plus_tickets({b64(ana.user_key.public): server.issue(ana.user_key.public)})
            await ana.group_update(gid, public=False)
            assert await until(lambda: all(g["gid"] != gid for g in carla.public_groups()), 30)

            # Con Plus el grupo nuevo es privado por defecto y no se anuncia
            priv = await ana.create_group("Privado", [])
            assert ana.group_info(priv["gid"])["public"] is False
            await asyncio.sleep(2)
            assert all(g["gid"] != priv["gid"] for g in carla.public_groups())

            # Un grupo privado con prueba de Plus: el invitado lo acepta
            con_carla = await ana.create_group("Con Carla", [uid(carla)])
            assert await until(lambda: con_carla["gid"] in carla.feature("chat").messenger.groups, 40)
        finally:
            for n in (carla, beto, ana, boot):
                await n.stop()

    asyncio.run(asyncio.wait_for(main(), 240))


def test_perfiles_y_buscador(tmp_path):
    async def main():
        boot = await start(tmp_path, "boot")
        addr = boot.node_address()
        ana = await start(tmp_path, "ana", addr)
        beto = await start(tmp_path, "beto", addr)
        try:
            # Por defecto nadie aparece en el buscador
            await asyncio.sleep(1)
            assert beto.search("ana", ("users",))["users"] == []

            ana.update_settings({"discoverable": True, "bio": "me gusta leer"})
            assert await until(lambda: beto.search("an", ("users",))["users"], 30)
            u = beto.search("an", ("users",))["users"][0]
            assert u["user_id"] == uid(ana) and u["nick"] == "ana" and u["bio"] == "me gusta leer"
            assert u["tag"] == uid(ana)[:4].upper()
            # Por el principio del ID también se encuentra; uno mismo no sale
            assert beto.search(uid(ana)[:6], ("users",))["users"][0]["user_id"] == uid(ana)
            assert ana.search("ana", ("users",))["users"] == []
            assert ana.status()["discoverable"] is True and ana.status()["user_tag"] == u["tag"]

            # Cambiar el nick: el ID sigue igual y el buscador ve el nuevo
            await asyncio.sleep(11)          # intervalo mínimo entre perfiles
            ana.set_nickname("anita")
            assert await until(lambda: [x for x in beto.search("anita", ("users",))["users"]
                                        if x["user_id"] == uid(ana)], 30)

            # Búsqueda combinada: grupos públicos + usuarios (sin TV, rooms = None)
            conv = await ana.create_group("Anita y amigos", [])
            assert await until(lambda: beto.search("anita")["groups"], 30)
            res = beto.search("anita")
            assert res["groups"][0]["gid"] == conv["gid"] and res["rooms"] is None

            # Dejar de ser visible: se retira del buscador de los demás
            ana.update_settings({"discoverable": False})
            assert await until(lambda: not beto.search("anita", ("users",))["users"], 30)
        finally:
            for n in (beto, ana, boot):
                await n.stop()

    asyncio.run(asyncio.wait_for(main(), 180))
