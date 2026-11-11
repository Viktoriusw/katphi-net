"""Tests de la ventana de Katphi Net (Qt offscreen) con los plugins cargados
como en el navegador y un segundo usuario real:

- Katphi Chat + Katphi Files: crear la bóveda desde la pantalla de bloqueo,
  chatear, recibir un archivo, explorar la bóveda y bloquearla.
- Katphi Files solo: recibir una oferta directa y guardarla en la carpeta.
- Instalar y quitar plugins con la ventana abierta (un solo nodo).
"""

import json
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402

import qtplugins as qp  # noqa: E402

if not qp.have_browser():
    pytest.skip("katphi-browser no encontrado (define KATPHI_BROWSER_DIR)", allow_module_level=True)
qp.setup_paths()
pytest.importorskip("PySide6.QtWidgets")

from katnet.config import Settings  # noqa: E402
from katnet.identity import b32  # noqa: E402
from katnet.node import NodeThread  # noqa: E402
from nodes import make_node  # noqa: E402

pump = qp.pump


def st(boot=None, **kw):
    return Settings(network="clear", listen_host="127.0.0.1", listen_port=0, upnp=False,
                    lan_discovery=False, bootstrap=[boot] if boot else [], dns_seeds=[],
                    announce_loopback=True, rtmp_port=0, low_quality=False, **kw)


def ana_data(tmp_path, monkeypatch, boot_port, **kw):
    d = tmp_path / "ana"
    d.mkdir()
    (d / "settings.json").write_text(json.dumps(dict(
        network="clear", listen_host="127.0.0.1", listen_port=0, upnp=False, lan_discovery=False,
        bootstrap=[f"127.0.0.1:{boot_port}"], dns_seeds=[], announce_loopback=True, rtmp_port=0,
        low_quality=False, **kw)))
    qp.use_data_dir(monkeypatch, d)
    return d


def test_ventana_chat_y_files(tmp_path, monkeypatch):
    from katnet.ui import icons
    from katnet_chat.ui.messages import MessageWidget

    qp.app()
    # Ningún icono es un emoji: todos son SVG de trazo
    assert all(icons.pixmap(n, "#ffffff").width() > 0 for n in icons.names())

    beto = NodeThread(lambda: make_node(tmp_path / "beto", st(), tv=False, files=False,
                                        enable_rtmp=False, enable_http=False))
    beto.start()
    B = beto.node
    plugins = []
    try:
        beto.call(B.vault_create, "contraseña beto", 256).result(20)
        beto.call(B.set_nickname, "Beto").result()
        ana_data(tmp_path, monkeypatch, B.host.listen_port)
        browser = qp.fake_browser()
        _m1, chat = qp.load_plugin("katphi_chat", browser)
        plugins.append(chat)
        _m2, files = qp.load_plugin("katphi_files", browser)
        plugins.append(files)
        assert chat.runtime is files.runtime            # un solo nodo y una ventana
        br = chat.bridge
        assert pump(20, lambda: br.ready)
        assert pump(5, lambda: br.features == ["chat", "files"])
        chat.get_sidebar_action().trigger()
        win = chat.runtime.window
        win.resize(1100, 700)
        assert list(win.pages) == ["chat", "vault", "files", "search", "network", "settings"]
        assert list(win.pages["settings"].sections) == ["general", "vault", "files", "network"]
        pump(1)

        # Mensajes sin bóveda → pantalla de creación
        gate = win.pages["chat"]
        assert win.stack.currentWidget() is gate
        assert pump(5, lambda: gate.currentWidget() is gate.lock)
        lock = gate.lock
        assert lock.pass2.isVisible()
        lock.pass1.setText("corta")
        lock._submit()
        assert "8 caracteres" in lock.error.text()
        lock.pass1.setText("contraseña de ana")
        lock.pass2.setText("contraseña de ana")
        lock.size.setValue(1)
        lock._submit()
        assert pump(15, lambda: gate.currentWidget() is gate.inner)
        lock_btn = win.rail_widgets["vault_lock"]
        assert pump(5, lambda: lock_btn.isVisible())

        A = br.node
        ua, ub = b32(A.user_key.public), b32(B.user_key.public)
        assert pump(10, lambda: A.host.connections)
        br.thread.call(A.users.publish_locator).result(10)
        beto.call(B.users.publish_locator).result(10)
        beto.call(B.add_contact, ua, "Ana").result(10)

        # Beto escribe: aparece la conversación como solicitud
        beto.call(B.send_message, "dm:" + ua, "hola Ana, soy Beto").result(10)
        page = gate.inner
        assert page.chat.attach_btn.isVisibleTo(page.chat) or not page.chat.conv
        assert pump(15, lambda: "dm:" + ub in page.items)
        conv = page.convs["dm:" + ub]
        assert conv["request"] is True
        page.open_conv("dm:" + ub)
        assert pump(5, lambda: page.chat.conv and page.chat.list.count() == 1)
        assert page.chat.banner.isVisible()
        assert page.chat.attach_btn.isVisible()          # Katphi Files instalado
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

        # Beto (sin Katphi Files) no puede adjuntar; con él, sí
        with pytest.raises(RuntimeError, match="Katphi Files"):
            beto.call(B.send_file, "dm:" + ua, None, __file__, "").result(10)
        from katnet_files.core.service import FilesFeature
        beto.call(B.add_feature, FilesFeature).result(10)
        f = beto.call(B.vault.import_bytes, b"datos del archivo" * 50, "plan.txt").result()
        beto.call(B.send_file, "dm:" + ua, f.fid, None, "el plan").result(15)
        assert pump(25, lambda: any((m.get("file") or {}).get("vault_id")
                                    for m in A.messages("dm:" + ub)))

        # La bóveda muestra el archivo recibido en /Recibidos/...
        win.show_page("vault")
        vp = win.pages["vault"].inner
        assert pump(5, lambda: any(e.get("folder_name") == "Recibidos" for e in vp.files))
        vp._go("/Recibidos/Beto")
        assert pump(5, lambda: any(e.get("name") == "plan.txt" for e in vp.files))
        src = tmp_path / "local.txt"
        src.write_text("archivo local")
        vp._go("/")
        vp._do_import([str(src)])
        assert pump(10, lambda: any(e.get("name") == "local.txt" for e in vp.files))
        assert "de 1.0 GB" in vp.usage.text()

        # Archivos: la descarga terminada aparece en Transferencias
        win.show_page("files")
        fp = win.pages["files"]
        fp.show_tab("transfers")
        assert pump(5, lambda: fp.rows)

        # Grupo creado desde la API aparece en la lista
        br.thread.call(A.create_group, "Pruebas", [ub], "group", "").result(15)
        win.show_page("chat")
        assert pump(10, lambda: any(c.get("title") == "Pruebas" for c in page.convs.values()))

        # Bloquear desde la barra lateral: vuelve la pantalla de bóveda
        lock_btn.click()
        assert pump(10, lambda: gate.currentWidget() is gate.lock)
        assert pump(5, lambda: not lock_btn.isVisible())
        assert not lock.pass2.isVisible()
        lock.pass1.setText("mala")
        lock._submit()
        assert pump(10, lambda: "incorrecta" in lock.error.text())
        lock.pass1.setText("contraseña de ana")
        lock._submit()
        assert pump(15, lambda: gate.currentWidget() is gate.inner)
        assert pump(5, lambda: "dm:" + ub in page.items)

        # Se desinstala Katphi Files con la ventana abierta: el adjuntar desaparece
        files.shutdown()
        plugins.remove(files)
        assert list(win.pages) == ["chat", "vault", "search", "network", "settings"]
        assert pump(5, lambda: br.features == ["chat"])
        assert not page.chat.attach_btn.isVisible()
    finally:
        rt = plugins[0].runtime if plugins else None
        for p in plugins:
            p.shutdown()
        assert rt is None or rt.window is None
        assert not hasattr(sys, "_katnet_runtime")
        beto.stop()


def test_files_solo_y_tv_en_caliente(tmp_path, monkeypatch):
    qp.app()
    beto = NodeThread(lambda: make_node(tmp_path / "beto", st(), tv=False, chat=False,
                                        enable_rtmp=False, enable_http=False))
    beto.start()
    B = beto.node
    plugins = []
    try:
        beto.call(B.set_nickname, "Beto").result()
        dl = tmp_path / "descargas"
        ana_data(tmp_path, monkeypatch, B.host.listen_port, files_dir=str(dl))
        browser = qp.fake_browser()
        _m, files = qp.load_plugin("katphi_files", browser)
        plugins.append(files)
        br = files.bridge
        assert pump(20, lambda: br.ready)
        files.get_sidebar_action().trigger()
        win = files.runtime.window
        assert list(win.pages) == ["files", "search", "network", "settings"]
        assert list(win.pages["settings"].sections) == ["general", "files", "network"]
        fp = win.pages["files"]
        assert win.stack.currentWidget() is fp

        A = br.node
        ua = b32(A.user_key.public)
        assert pump(10, lambda: A.host.connections)
        br.thread.call(A.users.publish_locator).result(10)
        beto.call(B.users.publish_locator).result(10)
        src = tmp_path / "foto.png"
        src.write_bytes(os.urandom(300_000))
        beto.call(B.send_files, ua, [str(src)], None, "para ti").result(15)
        assert pump(15, lambda: fp.offer_rows)
        row = fp.offers.itemWidget(fp.offers.item(0))
        assert row.o["nick"] == "Beto" and "para ti" in row.meta.text()
        assert row.accept.isVisibleTo(row) and not row.to_vault.isVisibleTo(row)   # sin Katphi Chat
        assert fp.tab_buttons["in"].text() == "Recibidos (1)"
        row._accept("folder")
        assert pump(20, lambda: (dl / "foto.png").exists())
        assert (dl / "foto.png").read_bytes() == src.read_bytes()
        assert pump(5, lambda: fp.tab_buttons["in"].text() == "Recibidos")

        # Se instala Katphi TV con todo en marcha: mismo nodo, página nueva
        node_before = br.node
        _m2, tv = qp.load_plugin("katphi_tv", browser)
        plugins.append(tv)
        assert tv.runtime is files.runtime
        assert list(win.pages) == ["tv", "files", "search", "network", "settings"]
        assert pump(10, lambda: br.features == ["files", "tv"])
        assert br.node is node_before
        res = {}
        br.call("create_room", "Sala", "other", "es", False, [], on_done=lambda r: res.setdefault("r", r))
        assert pump(10, lambda: "r" in res)
        # Y se quita Katphi Files: la TV sigue funcionando
        files.shutdown()
        plugins.remove(files)
        assert list(win.pages) == ["tv", "search", "network", "settings"]
        assert pump(10, lambda: br.features == ["tv"])
        assert br.node is node_before
    finally:
        for p in plugins:
            p.shutdown()
        assert not hasattr(sys, "_katnet_runtime")
        beto.stop()
