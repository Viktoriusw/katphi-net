"""
Base común de los tres plugins de Katphi Net para el navegador.

Cada plugin (Katphi TV, Katphi Chat, Katphi Files) es gratuito e
independiente: se instala y desinstala por separado. Las funciones extra
dependen de la licencia Katphi Net Plus (plus_watch.py). Al inicializarse se registra en
el runtime compartido (runtime.py) con su módulo, sus páginas y sus
ajustes, y añade su propio botón a la barra lateral del navegador, que
abre la ventana de Katphi Net en su página.
"""
from __future__ import annotations

from katnet._tr import tr
import logging
from typing import List

from PySide6.QtCore import QSize
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication

from plugins.plugin_base import PluginBase, PluginMetadata

from .runtime import PageSpec, RailSpec, SectionSpec, get_runtime

logger = logging.getLogger(__name__)


class KatnetPlugin(PluginBase):
    PLUGIN_ID = ""
    NAME = ""
    VERSION = "1.2.0"
    DESCRIPTION = ""
    TOOLTIP = ""
    ICON_PATH = ""
    ICON = ""
    TAGS: List[str] = []
    FEATURE = ""
    HOME_PAGE = ""

    def __init__(self):
        super().__init__()
        self.browser = None
        self.panel = None           # sin panel lateral: el botón abre la ventana
        self.sidebar_action = None
        self.runtime = None

    # ── Lo que aporta cada plugin ────────────────────────────────────────

    def feature_factory(self):
        raise NotImplementedError

    def pages(self) -> List[PageSpec]:
        return []

    def sections(self) -> List[SectionSpec]:
        return []

    def rail(self) -> List[RailSpec]:
        return []

    # ── PluginBase ───────────────────────────────────────────────────────

    def get_metadata(self) -> PluginMetadata:
        return PluginMetadata(
            id=self.PLUGIN_ID,
            name=self.NAME,
            version=self.VERSION,
            author="Katphi Team",
            description=self.DESCRIPTION,
            min_browser_version="3.5.0",
            dependencies=["cryptography"],
            permissions=["network_access", "ui_modification", "clipboard"],
            icon=self.ICON,
            tags=list(self.TAGS),
        )

    def initialize(self, browser_instance) -> bool:
        try:
            self.browser = browser_instance
            self.runtime = get_runtime()
            if self.runtime.open_url is None:
                self.runtime.open_url = self.open_url_in_tab
            self.runtime.register(self.PLUGIN_ID, self.FEATURE, self.feature_factory(),
                                  self.pages(), self.sections(), self.rail())
            from .plus_watch import ensure_watch
            ensure_watch(self.runtime)
            self.sidebar_action = self._make_action()
            app = QApplication.instance()
            if app is not None:
                app.aboutToQuit.connect(self._on_quit)
            logger.info(tr("[%s] Inicializado"), self.PLUGIN_ID)
            return True
        except Exception as e:
            logger.exception(tr("[%s] Error al inicializar: %s"), self.PLUGIN_ID, e)
            return False

    def _make_action(self) -> QAction:
        size = QSize(16, 16)
        color = "#A0A0A0"
        if self.browser is not None:
            strip = getattr(self.browser, "side_strip", None)
            if strip is not None:
                size = strip.iconSize()
            getter = getattr(self.browser, "_get_nav_icon_color", None)
            if callable(getter):
                color = getter()
        try:
            from ui.core.strip_icons import build_strip_icon
            icon = build_strip_icon(self.ICON_PATH, color, size)
        except Exception:
            icon = QIcon(self.ICON_PATH)
        action = QAction(icon, self.NAME, self.browser)
        action.setToolTip(self.TOOLTIP or self.NAME)
        # El navegador re-tiñe los iconos del sidebar con el tema usando esta ruta
        action.setProperty("strip_icon_path", self.ICON_PATH)
        action.triggered.connect(lambda _c=False: self.open_window(self.HOME_PAGE))
        return action

    def get_panel(self):
        return self.panel

    def get_sidebar_action(self):
        return self.sidebar_action

    def open_window(self, page: str = "") -> None:
        if self.runtime is not None:
            self.runtime.open(page or self.HOME_PAGE)

    def open_url_in_tab(self, url: str) -> None:
        tm = getattr(self.browser, "tab_manager", None)
        if tm is not None:
            tm.add_new_tab(url)

    @property
    def bridge(self):
        return self.runtime.bridge if self.runtime else None

    def _on_quit(self) -> None:
        self.shutdown()

    def shutdown(self) -> bool:
        try:
            self.close_extra()
            if self.runtime is not None:
                self.runtime.unregister(self.PLUGIN_ID)
                self.runtime = None
            b = self.browser
            if b is not None and self.sidebar_action is not None and hasattr(b, "side_strip"):
                b.side_strip.removeAction(self.sidebar_action)
            self.sidebar_action = None
            return True
        except Exception as e:
            logger.error(tr("[%s] Error al cerrar: %s"), self.PLUGIN_ID, e)
            return False

    def close_extra(self) -> None:
        """Ventanas propias del plugin (p. ej. reproductores) que cerrar al apagar."""
