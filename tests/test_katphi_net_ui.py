"""Test de la ventana de Katphi Net (Qt offscreen) con un segundo usuario real:
crear la bóveda desde la pantalla de bloqueo, chatear, recibir un archivo,
explorar la bóveda y bloquearla."""

import json
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BROWSER = os.environ.get("KATPHI_BROWSER_DIR", os.path.join(os.path.dirname(ROOT), "katphi-browser"))

import pytest  # noqa: E402

if not os.path.isfile(os.path.join(BROWSER, "base_panel.py")):
    pytest.skip("katphi-browser no encontrado (define KATPHI_BROWSER_DIR)", allow_module_level=True)
sys.path.insert(0, BROWSER)
pytest.importorskip("PySide6.QtWidgets")


def test_ventana_katphi_net(tmp_path, monkeypatch):
    import plugins
    if ROOT not in list(plugins.__path__):
        plugins.__path__.append(ROOT)
    from PySide6.QtCore import QEventLoop
    from PySide6.QtWidgets import QApplication
    from plugins.katphi_tv.core import config as tvconfig
    from plugins.katphi_tv.core import node as nodemod
    from plugins.katphi_tv.core.config import Settings
    from plugins.katphi_tv.core.identity import b32
    from plugins.katphi_tv.core.node import NodeThread, TVNode
    from plugins.katphi_tv.ui import icons
    from plugins.katphi_tv.ui.app import KatphiNetWindow
    from plugins.katphi_tv.ui.bridge import NodeBridge
    from plugins.katphi_tv.ui.messages import MessageWidget

    def st(boot=None):
        return Settings(network="clear", listen_host="127.0.0.1", listen_port=0, upnp=False,
                        lan_discovery=False, bootstrap=[boot] if boot else [], dns_seeds=[],
                        announce_loopback=True, rtmp_port=0, low_quality=False)

    app = QApplication.instance() or QApplication([])

    def pump(sec, cond=None):
        t0 = time.time()
        while time.time() - t0 < sec:
            app.processEvents(QEventLoop.AllEvents, 30)
            time.sleep(0.01)
            if cond is not None and cond():
                return True
        return cond() if cond is not None else True

    # Ningún icono es un emoji: todos son SVG de trazo
    assert all(icons.pixmap(n, "#ffffff").width() > 0 for n in icons.names())

    beto = NodeThread(lambda: TVNode(tmp_path / "beto", st(), enable_rtmp=False, enable_http=False))
    beto.start()
    B = beto.node
    br = None
    win = None
    try:
        beto.call(B.vault_create, "contraseña beto", 256).result(20)
        beto.call(B.set_nickname, "Beto").result()
        ana_dir = tmp_path / "ana"
        ana_dir.mkdir()
        s = st(f"127.0.0.1:{B.host.listen_port}")
        s._path = ana_dir / "settings.json"
        s.save()
        monkeypatch.setattr(tvconfig, "default_data_dir", lambda: ana_dir)
        monkeypatch.setattr(nodemod, "default_data_dir", lambda: ana_dir)
        br = NodeBridge()
        br.start()
        assert pump(20, lambda: br.ready)
        win = KatphiNetWindow(br, lambda *a: None)
        win.resize(1100, 700)
        win.show()
        pump(1)

        # Mensajes sin bóveda → pantalla de creación
        win.show_page("chat")
        assert pump(5, lambda: win.stack.currentWidget() is win.lock)
        lock = win.lock
        assert lock.pass2.isVisible()
        lock.pass1.setText("corta")
        lock._submit()
        assert "8 caracteres" in lock.error.text()
        lock.pass1.setText("contraseña de ana")
        lock.pass2.setText("contraseña de ana")
        lock.size.setValue(1)
        lock._submit()
        assert pump(15, lambda: win.stack.currentWidget() is win.pages["chat"])

        A = br.node
        ua, ub = b32(A.user_key.public), b32(B.user_key.public)
        assert pump(10, lambda: A.host.connections)
        br.thread.call(A.messenger.publish_locator).result(10)
        beto.call(B.messenger.publish_locator).result(10)
        beto.call(B.add_contact, ua, "Ana").result(10)

        # Beto escribe: aparece la conversación como solicitud
        beto.call(B.send_message, "dm:" + ua, "hola Ana, soy Beto").result(10)
        page = win.pages["chat"]
        assert pump(15, lambda: "dm:" + ub in page.items)
        conv = page.convs["dm:" + ub]
        assert conv["request"] is True
        page.open_conv("dm:" + ub)
        assert pump(5, lambda: page.chat.conv and page.chat.list.count() == 1)
        assert page.chat.banner.isVisible()
        page.chat._accept()
        assert pump(5, lambda: not page.chat.banner.isVisible())

        # Ana responde desde el cuadro de texto
        page.chat.input.setPlainText("hola Beto, te leo")
        page.chat._send()
        assert pump(15, lambda: any(m["text"] == "hola Beto, te leo"
                                    for m in B.messages("dm:" + ua)))
        assert pump(10, lambda: page.chat.list.count() == 2)
        w = page.chat.list.itemWidget(page.chat.list.item(1))
        assert isinstance(w, MessageWidget) and w.msg["out"]
        # La burbuja cabe en su fila (no se corta)
        item = page.chat.list.item(1)
        assert w.bubble.height() <= item.sizeHint().height()

        # Beto envía un archivo pequeño: se descarga solo a la bóveda de Ana
        f = beto.call(B.vault.import_bytes, b"datos del archivo" * 50, "plan.txt").result()
        beto.call(B.send_file, "dm:" + ua, f.fid, None, "el plan").result(15)
        assert pump(25, lambda: any((m.get("file") or {}).get("vault_id")
                                    for m in A.messages("dm:" + ub)))

        # La bóveda muestra el archivo recibido en /Recibidos/...
        win.show_page("vault")
        vp = win.pages["vault"]
        assert pump(5, lambda: any(e.get("folder_name") == "Recibidos" for e in vp.files))
        vp._go("/Recibidos/Beto")
        assert pump(5, lambda: any(e.get("name") == "plan.txt" for e in vp.files))
        src = tmp_path / "local.txt"
        src.write_text("archivo local")
        vp._go("/")
        vp._do_import([str(src)])
        assert pump(10, lambda: any(e.get("name") == "local.txt" for e in vp.files))
        assert "de 1.0 GB" in vp.usage.text()

        # Transferencias
        win.show_page("transfer")
        tp = win.pages["transfer"]
        assert pump(5, lambda: tp.rows)

        # Grupo creado desde la API aparece en la lista
        br.thread.call(A.create_group, "Pruebas", [ub], "group", "").result(15)
        win.show_page("chat")
        assert pump(10, lambda: any(c.get("title") == "Pruebas" for c in page.convs.values()))

        # Bloquear: vuelve la pantalla de bóveda
        win._lock_vault()
        assert pump(10, lambda: win.stack.currentWidget() is win.lock)
        assert not win.lock.pass2.isVisible()
        win.lock.pass1.setText("mala")
        win.lock._submit()
        assert pump(10, lambda: "incorrecta" in win.lock.error.text())
        win.lock.pass1.setText("contraseña de ana")
        win.lock._submit()
        assert pump(15, lambda: win.stack.currentWidget() is win.pages["chat"])
        assert pump(5, lambda: "dm:" + ub in page.items)
    finally:
        if win is not None:
            win.close()
        if br is not None:
            br.stop()
        beto.stop()
