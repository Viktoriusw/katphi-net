"""Test de la interfaz de Katphi TV (Qt offscreen): el plugin se carga como lo
hace el gestor de plugins, se crea una sala, se emite con ffmpeg y el
reproductor nativo (QtMultimedia) muestra el directo de forma continua."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# El plugin usa clases del navegador (base_panel, plugins.plugin_base, ui.core):
# hace falta una copia de katphi-browser. Por defecto, junto a este repositorio.
BROWSER = os.environ.get("KATPHI_BROWSER_DIR",
                         os.path.join(os.path.dirname(ROOT), "katphi-browser"))

import pytest  # noqa: E402

if not os.path.isfile(os.path.join(BROWSER, "base_panel.py")):
    pytest.skip("katphi-browser no encontrado (define KATPHI_BROWSER_DIR)", allow_module_level=True)
sys.path.insert(0, BROWSER)
pytest.importorskip("PySide6.QtWidgets")
try:
    from PySide6.QtMultimedia import QMediaPlayer  # noqa: E402,F401
except Exception:   # pragma: no cover
    pytest.skip("QtMultimedia no disponible", allow_module_level=True)

FFMPEG = shutil.which("ffmpeg")


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg no instalado")
def test_plugin_emitir_y_ver(tmp_path, monkeypatch):
    data = tmp_path / "Katphi" / "katphi_tv"
    data.mkdir(parents=True)
    (data / "settings.json").write_text(json.dumps({
        "network": "clear", "bootstrap": [], "dns_seeds": [], "upnp": False, "lan_discovery": False,
        "listen_port": 0, "rtmp_port": 0, "low_quality": False}))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    # El plugin se carga como plugins.katphi_tv, igual que en el navegador
    import plugins
    if ROOT not in list(plugins.__path__):
        plugins.__path__.append(ROOT)
    from plugins.katphi_tv.core import config as tvconfig
    monkeypatch.setattr(tvconfig, "default_data_dir", lambda: data)

    from PySide6.QtCore import QEventLoop
    from PySide6.QtWidgets import QApplication, QMainWindow, QStackedWidget, QToolBar
    app = QApplication.instance() or QApplication([])

    class FakeBrowser(QMainWindow):
        """Lo que el plugin usa de MainWindow."""

        def __init__(self):
            super().__init__()
            self.side_strip = QToolBar()
            self.advanced_panel_stack = QStackedWidget()
            self.setCentralWidget(self.advanced_panel_stack)
            self.opened = []
            outer = self

            class Tabs:
                def add_new_tab(self, url):
                    outer.opened.append(url)
            self.tab_manager = Tabs()

        def show_advanced_panel(self, w):
            if self.advanced_panel_stack.indexOf(w) < 0:
                self.advanced_panel_stack.addWidget(w)
            self.advanced_panel_stack.setCurrentWidget(w)
            self.advanced_panel_stack.show()

        def hide_advanced_panel(self):
            self.advanced_panel_stack.hide()

    def wait(cond, timeout=30):
        t0 = time.time()
        while time.time() - t0 < timeout:
            app.processEvents(QEventLoop.AllEvents, 50)
            if cond():
                return True
            time.sleep(0.02)
        return cond()

    browser = FakeBrowser()
    browser.show()
    spec = importlib.util.spec_from_file_location(
        "plugins.katphi_tv.plugin", os.path.join(ROOT, "katphi_tv", "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert mod.initialize_plugin()
    plugin = mod.get_plugin_instance()
    assert plugin.initialize(browser)
    ff = None
    try:
        # Igual que MainWindow._try_register_plugin_sidebar
        browser.advanced_panel_stack.addWidget(plugin.get_panel())
        browser.side_strip.addAction(plugin.get_sidebar_action())
        plugin.get_sidebar_action().trigger()
        assert browser.advanced_panel_stack.currentWidget() is plugin.panel
        assert wait(lambda: plugin.bridge.ready, 20)

        res = {}
        plugin.bridge.call("create_room", "Sala de la UI", "gaming", "es", False, [],
                           on_done=lambda r: res.setdefault("room", r))
        assert wait(lambda: "room" in res)
        rid = res["room"]["room_id"]
        panel = plugin.panel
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

        plugin.open_player(rid, "Sala de la UI", True)
        win = plugin.players[rid]
        frames, statuses = [0], []
        win.player.videoSink().videoFrameChanged.connect(
            lambda _f: frames.__setitem__(0, frames[0] + 1))
        win.player.mediaStatusChanged.connect(lambda st: statuses.append(st))
        # Más de 6 s de vídeo seguido: varios segmentos, sin "fin del medio"
        assert wait(lambda: frames[0] > 200, 45), (frames[0], statuses, win.player.errorString())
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
        plugin.shutdown()
        assert browser.advanced_panel_stack.indexOf(plugin.panel or browser) < 0
