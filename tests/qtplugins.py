"""Carga de los plugins de Katphi Net como lo hace el gestor de plugins del
navegador, con un MainWindow mínimo. Para los tests de interfaz."""
import importlib.util
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BROWSER = os.environ.get("KATPHI_BROWSER_DIR", os.path.join(os.path.dirname(ROOT), "katphi-browser"))


def have_browser() -> bool:
    return os.path.isfile(os.path.join(BROWSER, "base_panel.py"))


def setup_paths() -> None:
    if BROWSER not in sys.path:
        sys.path.insert(0, BROWSER)
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)


def use_data_dir(monkeypatch, path) -> None:
    from katnet import config, node
    monkeypatch.setattr(config, "default_data_dir", lambda: path)
    monkeypatch.setattr(node, "default_data_dir", lambda: path)
    # Sin Plus: el navegador de los tests no debe depender de la sesión guardada
    # en este equipo (ni pedir tickets al servidor real)
    from katnet.ui import plus_watch
    monkeypatch.setattr(plus_watch, "browser_has_plus", lambda: False)


def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def pump(sec, cond=None):
    from PySide6.QtCore import QEventLoop
    a = app()
    t0 = time.time()
    while time.time() - t0 < sec:
        a.processEvents(QEventLoop.AllEvents, 30)
        time.sleep(0.01)
        if cond is not None and cond():
            return True
    return cond() if cond is not None else True


def fake_browser():
    from PySide6.QtWidgets import QMainWindow, QStackedWidget, QToolBar

    class FakeBrowser(QMainWindow):
        """Lo que los plugins usan de MainWindow."""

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

    return FakeBrowser()


def load_plugin(plugin_id: str, browser):
    """Igual que UnifiedPluginManager + MainWindow.on_plugin_loaded."""
    spec = importlib.util.spec_from_file_location(
        f"plugins.{plugin_id}.plugin", os.path.join(ROOT, "plugins", plugin_id, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert mod.initialize_plugin()
    plugin = mod.get_plugin_instance()
    assert plugin.initialize(browser)
    assert plugin.get_panel() is None
    browser.side_strip.addAction(plugin.get_sidebar_action())
    return mod, plugin
