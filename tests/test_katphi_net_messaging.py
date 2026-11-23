"""Tests de extremo a extremo de la mensajería y el intercambio de archivos de
Katphi Net con varios nodos (red directa en 127.0.0.1)."""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from katnet.config import Settings  # noqa: E402
from katnet.identity import b32, b64  # noqa: E402
from nodes import TVNode  # noqa: E402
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


async def make(tmp, name, boot=None, nick=None, **kw):
    n = TVNode(tmp / name, settings(boot, **kw), enable_rtmp=False, enable_http=False)
    await n.start()
    if not n.vault.exists():
        await n.vault_create(PASS, 256)
    elif not n.vault.unlocked:
        await n.vault_unlock(PASS)
    n.set_nickname(nick or name)
    return n


def uid(n):
    return b32(n.user_key.public)


def last(n, conv):
    msgs = n.messages(conv)
    return msgs[-1] if msgs else None


def texts(n, conv):
    return [m["text"] for m in n.messages(conv) if not m.get("system")]


def test_mensajeria_completa(tmp_path):
    async def main():
        boot = TVNode(tmp_path / "boot", settings(), enable_rtmp=False, enable_http=False)
        await boot.start()
        baddr = f"127.0.0.1:{boot.host.listen_port}"
        a = await make(tmp_path, "ana", baddr)
        b = await make(tmp_path, "beto", baddr)
        c = await make(tmp_path, "carla", baddr)
        nodes = [boot, a, b, c]
        try:
            for n in (a, b, c):
                assert await until(lambda n=n: n.host.connections, 10)
                assert await n.messenger.publish_locator() > 0

            # ── Mensaje directo, entrega y lectura ──
            await a.add_contact(uid(b), "Beto")
            conv_ab = "dm:" + uid(b)
            msg = await a.send_message(conv_ab, "hola Beto")
            conv_ba = "dm:" + uid(a)
            assert await until(lambda: texts(b, conv_ba) == ["hola Beto"], 15)
            assert b.conversations()[0]["request"] is True       # aún no es contacto
            assert await until(lambda: last(a, conv_ab)["status"] == "delivered", 15)
            b.accept_request(conv_ba)
            b.mark_read(conv_ba)
            assert await until(lambda: last(a, conv_ab)["status"] == "read", 15)
            await b.send_message(conv_ba, "hola Ana", reply=msg["id"])
            assert await until(lambda: texts(a, conv_ab)[-1] == "hola Ana", 15)
            assert last(a, conv_ab)["reply"] == msg["id"]
            # Editar y borrar
            await a.edit_message(conv_ab, msg["id"], "hola Beto (editado)")
            assert await until(lambda: b.messages(conv_ba)[0]["text"] == "hola Beto (editado)", 15)
            await a.delete_message(conv_ab, msg["id"])
            assert await until(lambda: b.messages(conv_ba)[0].get("deleted"), 15)

            # ── Usuario desconectado: buzón en la DHT ──
            await a.add_contact(uid(c), "Carla")
            await c.stop()
            nodes.remove(c)
            m2 = await a.send_message("dm:" + uid(c), "mensaje mientras no estabas")
            assert await until(lambda: a.messenger.store.get_msg(m2["id"])["status"] == "sent", 30)
            c = await make(tmp_path, "carla", baddr)
            nodes.append(c)
            assert await until(lambda: c.host.connections, 10)
            await c.messenger.check_mailboxes()
            assert await until(lambda: texts(c, "dm:" + uid(a)) == ["mensaje mientras no estabas"], 20)
            await c.messenger.publish_locator()

            # ── Grupo, expulsión con rotación de clave ──
            await b.add_contact(uid(c))
            g = await a.create_group("Equipo", [uid(b), uid(c)])
            gconv = g["id"]
            gid = gconv[2:]
            assert await until(lambda: any(cv["id"] == gconv for cv in b.conversations()), 20)
            assert await until(lambda: any(cv["id"] == gconv for cv in c.conversations()), 20)
            assert b.group_info(gid)["name"] == "Equipo"
            await asyncio.sleep(2)
            await b.send_message(gconv, "hola equipo")
            assert await until(lambda: "hola equipo" in texts(a, gconv), 20)
            assert await until(lambda: "hola equipo" in texts(c, gconv), 20)
            old_epoch = a.group_info(gid)["epoch"]
            await a.group_remove(gid, uid(c))
            assert a.group_info(gid)["epoch"] == old_epoch + 1
            assert await until(lambda: gid not in c.messenger.groups, 20)
            assert await until(lambda: b.group_info(gid)["epoch"] == old_epoch + 1, 20)
            await asyncio.sleep(1)
            await a.send_message(gconv, "solo para los que siguen")
            assert await until(lambda: "solo para los que siguen" in texts(b, gconv), 20)
            await asyncio.sleep(2)
            assert "solo para los que siguen" not in texts(c, gconv)

            # ── Enlace de invitación ──
            link = a.invite_link(gid)
            assert link.startswith("kn-g-")
            await c.join_link(link)
            assert await until(lambda: gid in c.messenger.groups, 25)
            assert any(m["user_id"] == uid(c) for m in a.group_info(gid)["members"])

            # ── Canal: solo publican los administradores ──
            ch = await a.create_group("Anuncios", [uid(b)], kind="channel")
            chid = ch["id"][2:]
            assert await until(lambda: chid in b.messenger.groups, 20)
            with pytest.raises(PermissionError):
                await b.send_message(ch["id"], "no debería poder")
            await a.group_set_role(chid, uid(b), "admin")
            assert await until(lambda: b.group_info(chid)["my_role"] == "admin", 20)
        finally:
            for n in nodes:
                await n.stop()
    asyncio.run(asyncio.wait_for(main(), 240))


def test_intercambio_de_archivos(tmp_path, monkeypatch):
    server = install(monkeypatch, TicketServer())

    async def main():
        boot = TVNode(tmp_path / "boot", settings(), enable_rtmp=False, enable_http=False)
        await boot.start()
        baddr = f"127.0.0.1:{boot.host.listen_port}"
        a = await make(tmp_path, "ana", baddr, auto_download_mb=1)
        b = await make(tmp_path, "beto", baddr, auto_download_mb=1)
        nodes = [boot, a, b]
        try:
            for n in (a, b):
                assert await until(lambda n=n: n.host.connections, 10)
                await n.messenger.publish_locator()
            await a.add_contact(uid(b))
            await b.add_contact(uid(a))
            conv_ab, conv_ba = "dm:" + uid(b), "dm:" + uid(a)
            # Pequeño desde la bóveda: se descarga solo y queda cifrado en la bóveda de Beto
            small = a.vault.import_bytes("contenido pequeño ".encode() * 100, "nota.txt")
            await a.send_file(conv_ab, fid=small.fid, caption="te paso la nota")

            def got_small():
                m = last(b, conv_ba)
                return m and m.get("file", {}).get("vault_id")
            assert await until(got_small, 30)
            fid_b = last(b, conv_ba)["file"]["vault_id"]
            assert b"".join(b.vault.iter_chunks(fid_b)) == "contenido pequeño ".encode() * 100
            f = b.vault.get(fid_b)
            assert f.folder.startswith("/Recibidos") and f.source["nick"] == "ana"
            # Grande desde el disco: descarga manual, pausa y reanudación
            big = tmp_path / "video.bin"
            data = os.urandom(3 * 1024 * 1024 + 4321)
            big.write_bytes(data)
            await a.send_file(conv_ab, path=str(big))
            assert await until(lambda: last(b, conv_ba)["file"]["name"] == "video.bin", 20)
            m = last(b, conv_ba)
            assert not m["file"].get("vault_id")
            t = b.download_file(conv_ba, m["id"])
            xfer = t["xfer"]
            b.transfer_pause(xfer)
            await asyncio.sleep(0.5)
            b.transfer_resume(xfer)
            assert await until(lambda: last(b, conv_ba)["file"].get("vault_id"), 60)
            fid_big = last(b, conv_ba)["file"]["vault_id"]
            out = b.vault.export_file(fid_big, str(tmp_path / "copia.bin"))
            assert open(out, "rb").read() == data
            assert any(x["direction"] == "out" for x in a.transfers())
            # Sin cuota suficiente la descarga falla con un error claro
            huge = tmp_path / "enorme.bin"
            with open(huge, "wb") as fh:
                fh.truncate(400 * 1024 * 1024)
            a.set_plus(True)        # más de 100 MB: solo con Katphi Net Plus (y su ticket)
            a.add_plus_tickets({b64(a.user_key.public): server.issue(a.user_key.public)})
            await a.send_file(conv_ab, path=str(huge))
            assert await until(lambda: last(b, conv_ba)["file"]["name"] == "enorme.bin", 30)
            t = b.download_file(conv_ba, last(b, conv_ba)["id"])
            assert await until(lambda: b.files.transfers[t["xfer"]].r["state"] == "error", 20)
            assert "no cabe" in b.files.transfers[t["xfer"]].r["error"]
            # Un token falso no da acceso a nada
            from katnet.host import RequestError
            conn = await b.messenger.connect_user(a.messenger.me)
            with pytest.raises(RequestError):
                await conn.request({"t": "file.chunk", "xfer": xfer, "token": "falso", "i": 0})
        finally:
            for n in nodes:
                await n.stop()
    asyncio.run(asyncio.wait_for(main(), 180))
