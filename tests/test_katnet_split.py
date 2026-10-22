"""Tests de los tres productos por separado sobre el nodo común:
Katphi Files sin Katphi Chat, Katphi Chat sin Katphi Files, ambos juntos y
módulos que se unen al nodo ya en marcha (plugins cargados más tarde)."""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from katnet.config import Settings  # noqa: E402
from katnet.identity import b32  # noqa: E402
from katnet_files.core.service import FilesFeature  # noqa: E402
from nodes import make_node  # noqa: E402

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


def uid(n):
    return b32(n.user_key.public)


async def start(tmp, name, boot=None, **feats):
    kw = {k: feats.pop(k) for k in list(feats) if k not in ("tv", "chat", "files")}
    n = make_node(tmp / name, settings(boot, files_dir=str(tmp / f"dl_{name}"), **kw),
                  enable_rtmp=False, enable_http=False, **feats)
    await n.start()
    n.set_nickname(name)
    if n.has_feature("chat"):
        await n.vault_create(PASS, 256)
    assert await until(lambda: n.host.connections, 10)
    await n.users.publish_locator()
    return n


def test_files_sin_chat_y_con_boveda(tmp_path):
    async def main():
        boot = make_node(tmp_path / "boot", settings(), tv=False, chat=False, files=False)
        await boot.start()
        baddr = f"127.0.0.1:{boot.host.listen_port}"
        # Ana y Beto solo tienen Katphi Files; Carla tiene Chat + Files
        a = await start(tmp_path, "ana", baddr, tv=False, chat=False)
        b = await start(tmp_path, "beto", baddr, tv=False, chat=False)
        c = await start(tmp_path, "carla", baddr, tv=False)
        nodes = [boot, a, b, c]
        try:
            assert a.status()["features"] == ["files"]
            assert not hasattr(a, "vault_info")          # sin Katphi Chat no hay bóveda
            src = tmp_path / "informe.pdf"
            data = os.urandom(2 * 1024 * 1024 + 777)
            src.write_bytes(data)

            # ── Oferta directa a la carpeta de descargas ──
            sent = await a.send_files(uid(b), paths=[str(src)], note="el informe")
            assert sent[0]["state"] == "delivered"
            assert await until(lambda: b.file_offers(), 10)
            offer = b.file_offers()[0]
            assert offer["name"] == "informe.pdf" and offer["nick"] == "ana"
            assert offer["note"] == "el informe" and offer["from"] == uid(a)
            t = b.accept_offer(offer["id"])
            assert t["target"] == "folder"
            assert await until(lambda: b.files.transfers[t["xfer"]].r["state"] == "done", 30)
            path = b.files.transfers[t["xfer"]].r["path"]
            assert path.startswith(str(tmp_path / "dl_beto"))
            assert open(path, "rb").read() == data
            assert await b.open_received(t["xfer"]) == path
            # Un segundo archivo con el mismo nombre no pisa el anterior
            await a.send_files(uid(b), paths=[str(src)])
            assert await until(lambda: len(b.file_offers()) == 2, 10)
            new = next(o for o in b.file_offers() if o["state"] == "new")
            t2 = b.accept_offer(new["id"])
            assert await until(lambda: b.files.transfers[t2["xfer"]].r["state"] == "done", 30)
            assert b.files.transfers[t2["xfer"]].r["path"].endswith("informe (2).pdf")
            # Beto bloquea a Ana: sus ofertas desaparecen y no vuelven
            b.block_sender(uid(a))
            assert b.file_offers() == []
            await a.send_files(uid(b), paths=[str(src)])
            await asyncio.sleep(1)
            assert b.file_offers() == []

            # ── Con Katphi Chat, la oferta se puede guardar en la bóveda ──
            await a.send_files(uid(c), paths=[str(src)])
            assert await until(lambda: c.file_offers(), 10)
            t3 = c.accept_offer(c.file_offers()[0]["id"], target="vault")
            assert await until(lambda: c.files.transfers[t3["xfer"]].r["state"] == "done", 30)
            fid = c.files.transfers[t3["xfer"]].r["vault_id"]
            assert b"".join(c.vault.iter_chunks(fid)) == data
            assert c.vault.get(fid).folder.startswith("/Recibidos")
            # Con la bóveda cerrada no se puede elegir como destino
            c.vault_lock()
            await a.send_files(uid(c), paths=[str(src)])
            assert await until(lambda: any(o["state"] == "new" for o in c.file_offers()), 10)
            new = next(o for o in c.file_offers() if o["state"] == "new")
            with pytest.raises(Exception):
                c.accept_offer(new["id"], target="vault")

            # ── Un mensaje de chat a quien no tiene Katphi Chat se queda en su buzón ──
            await c.vault_unlock(PASS)
            await c.add_contact(uid(a))
            m = await c.send_message("dm:" + uid(a), "hola")
            assert await until(lambda: c.messenger.store.get_msg(m["id"])["status"] == "sent", 20)
            assert c.messenger.store.get_msg(m["id"])["status"] != "delivered"
        finally:
            for n in nodes:
                await n.stop()
    asyncio.run(asyncio.wait_for(main(), 180))


def test_chat_sin_files_y_modulos_en_caliente(tmp_path):
    async def main():
        boot = make_node(tmp_path / "boot", settings(), tv=False, chat=False, files=False)
        await boot.start()
        baddr = f"127.0.0.1:{boot.host.listen_port}"
        a = await start(tmp_path, "ana", baddr, tv=False, files=False)
        b = await start(tmp_path, "beto", baddr, tv=False, files=False)
        nodes = [boot, a, b]
        try:
            await a.add_contact(uid(b))
            conv = "dm:" + uid(b)
            await a.send_message(conv, "sin archivos")
            assert await until(lambda: b.messages("dm:" + uid(a)), 15)
            b.accept_request("dm:" + uid(a))
            with pytest.raises(RuntimeError, match="Katphi Files"):
                await a.send_file(conv, path=__file__)

            # Se instala Katphi Files con el nodo en marcha: se engancha al chat
            for n in (a, b):
                await n.add_feature(FilesFeature)
                assert n.status()["features"] == ["chat", "files"]
            src = tmp_path / "foto.jpg"
            src.write_bytes(b"\xff\xd8" + os.urandom(5000))
            await a.send_file(conv, path=str(src))

            def got():
                msgs = b.messages("dm:" + uid(a))
                return msgs[-1].get("file", {}).get("vault_id")
            assert await until(got, 30)        # pequeño: se descarga solo a la bóveda

            # Y se desinstala Katphi Chat: Files sigue funcionando solo
            await b.remove_feature("chat")
            assert b.status()["features"] == ["files"]
            assert b.files.messenger is None and b.files.vault is None
            await a.send_files(uid(b), paths=[str(src)])
            assert await until(lambda: b.file_offers(), 10)
        finally:
            for n in nodes:
                await n.stop()
    asyncio.run(asyncio.wait_for(main(), 120))
