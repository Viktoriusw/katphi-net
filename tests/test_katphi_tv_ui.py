"""Test de la interfaz de Katphi TV (Qt offscreen): el plugin se carga como lo
hace el gestor de plugins, se crea una sala, se emite con ffmpeg y el
reproductor nativo (QtMultimedia) muestra el directo de forma continua."""

import json
import os
import shutil
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402

import qtplugins as qp  # noqa: E402

# Los plugins usan clases del navegador (base_panel, plugins.plugin_base, ui.core):
# hace falta una copia de katphi-browser. Por defecto, junto a este repositorio.
if not qp.have_browser():
    pytest.skip("katphi-browser no encontrado (define KATPHI_BROWSER_DIR)", allow_module_level=True)
qp.setup_paths()
pytest.importorskip("PySide6.QtWidgets")
try:
    from PySide6.QtMultimedia import QMediaPlayer  # noqa: E402,F401
except Exception:   # pragma: no cover
    pytest.skip("QtMultimedia no disponible", allow_module_level=True)

FFMPEG = shutil.which("ffmpeg")


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg no instalado")
def test_plugin_emitir_y_ver(tmp_path, monkeypatch):
    data = tmp_path / "Katphi" / "katnet"
    data.mkdir(parents=True)
    (data / "settings.json").write_text(json.dumps({
        "network": "clear", "bootstrap": [], "dns_seeds": [], "upnp": False, "lan_discovery": False,
        "listen_port": 0, "rtmp_port": 0, "low_quality": False}))
    qp.use_data_dir(monkeypatch, data)
    # Este test cuenta fotogramas de QMediaPlayer; libmpv se prueba aparte
    monkeypatch.setenv("KATNET_PLAYER", "qt")
    qp.app()

    def wait(cond, timeout=30):
        return qp.pump(timeout, cond)

    browser = qp.fake_browser()
    browser.show()
    # Solo Katphi TV instalado: la ventana tiene TV, Red y Ajustes
    mod, plugin = qp.load_plugin("katphi_tv", browser)
    ff = None
    try:
        # Igual que MainWindow._try_register_plugin_sidebar: sin panel, el botón abre la ventana
        plugin.get_sidebar_action().trigger()
        window = plugin.runtime.window
        assert window is not None and window.isVisible()
        assert wait(lambda: plugin.bridge.ready, 20)
        assert list(window.pages) == ["tv", "search", "network", "settings"]
        assert window.stack.currentWidget() is window.pages["tv"]
        assert wait(lambda: plugin.bridge.features == ["tv"], 5)
        settings = window.pages["settings"]
        assert list(settings.sections) == ["general", "tv_content", "tv_broadcast", "network"]

        res = {}
        plugin.bridge.call("create_room", "Sala de la UI", "gaming", "es", False, [],
                           on_done=lambda r: res.setdefault("room", r))
        assert wait(lambda: "room" in res)
        rid = res["room"]["room_id"]
        panel = window.pages["tv"]
        panel._refresh_own()
        assert wait(lambda: panel.own_box.count() == 1)
        assert panel.stream_key.text() == res["room"]["stream_key"]
        assert panel.rtmp_url.text().startswith("rtmp://127.0.0.1:")
        panel._toggle_broadcast()
        assert wait(lambda: rid in (plugin.bridge.last_status.get("broadcasts") or {}), 10)

        ff = subprocess.Popen([FFMPEG, "-loglevel", "error", "-re", "-f", "lavfi", "-i",
                               "testsrc2=size=640x360:rate=30", "-f", "lavfi", "-i",
                               "sine=frequency=440:sample_rate=48000", "-t", "40", "-c:v", "libx264",
                               "-preset", "veryfast", "-g", "60", "-c:a", "aac", "-f", "flv",
                               f"{panel.rtmp_url.text()}/{panel.stream_key.text()}"])
        assert wait(lambda: panel.rooms_list.count() == 1, 25)
        assert "Sala de la UI" in panel.rooms_list.item(0).text()

        # Enlace para espectadores (Emitir) y dirección del nodo (Red)
        assert wait(lambda: panel.share_link.text().startswith("ktv1/" + rid + "/"), 10)
        net = window.pages["network"]
        window.show_page("network")
        assert wait(lambda: net.my_addr.text() == plugin.bridge.last_status["node_address"] != "", 5)
        window.show_page("tv")
        # Otro equipo sin nodos de arranque entra con ese enlace
        from katnet.config import Settings
        from katnet.node import NodeThread
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from nodes import make_node
        other = NodeThread(lambda: make_node(
            tmp_path / "otro", Settings(network="clear", listen_host="127.0.0.1", listen_port=0,
                                        upnp=False, lan_discovery=False, bootstrap=[], dns_seeds=[],
                                        announce_loopback=True),
            chat=False, files=False, enable_rtmp=False, enable_http=False))
        other.start()
        try:
            assert other.call(other.node.list_rooms).result(5) == []
            joined = other.call(other.node.join_room_link, panel.share_link.text()).result(30)
            assert joined["found"] and joined["title"] == "Sala de la UI"
        finally:
            other.stop()

        plugin.open_player(rid, "Sala de la UI", True)
        win = plugin.players[rid]
        frames, statuses = [0], []
        win.player.videoSink().videoFrameChanged.connect(
            lambda _f: frames.__setitem__(0, frames[0] + 1))
        win.player.mediaStatusChanged.connect(lambda st: statuses.append(st))
        # Más de 6 s de vídeo seguido: varios segmentos, sin "fin del medio"
        assert wait(lambda: frames[0] > 200 or win._decoder_missing, 45), \
            (frames[0], statuses, win.player.errorString())
        if win._decoder_missing:
            # QtMultimedia sin H.264 (como en los builds oficiales): se explica
            # qué instalar en vez de reintentar sin fin
            assert "decodificador" in win.state_lbl.text()
        else:
            assert QMediaPlayer.EndOfMedia not in statuses
            assert win.player.duration() > 3600 * 1000

        plugin.bridge.call("send_chat", rid, "hola desde la interfaz")
        assert wait(lambda: win.chat.count() > 0, 10)
        assert "hola desde la interfaz" in win.chat.item(win.chat.count() - 1).text()
        win._open_tab()
        assert browser.opened and "/watch/" in browser.opened[0]
        win.close()
        assert rid not in plugin.players
    finally:
        if ff:
            ff.kill()
        rt = plugin.runtime
        plugin.shutdown()
        assert rt.window is None and not hasattr(sys, "_katnet_runtime")
        assert plugin.players == {}
