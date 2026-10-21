#!/usr/bin/env python3
"""
Katphi TV — televisión en directo P2P, sin servidor central.

El emisor usa OBS contra un servidor RTMP local; los espectadores reciben el
vídeo de otros espectadores a través de una malla P2P (DHT Kademlia,
GossipSub y relays). Todo el vídeo va firmado con la clave de la sala.

Arquitectura en ``core/`` (sin Qt, también usable sin interfaz con
``core/headless.py``) e interfaz en ``ui/``. Ver README.md.
"""
from __future__ import annotations

import logging
import os
import sys

from PySide6.QtCore import QSize
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication

from plugins.plugin_base import PluginBase, PluginMetadata

logger = logging.getLogger(__name__)

PLUGIN_ID = "katphi_tv"
PLUGIN_VERSION = "1.0.0"
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
ICON_PATH = os.path.join(PLUGIN_DIR, "assets", "tv.svg")


class KatphiTVPlugin(PluginBase):

    def __init__(self):
        super().__init__()
        self.browser = None
        self.bridge = None
        self.panel = None
        self.sidebar_action = None
        self.players = {}

    def get_metadata(self) -> PluginMetadata:
        return PluginMetadata(
            id=PLUGIN_ID,
            name="Katphi TV",
            version=PLUGIN_VERSION,
            author="Katphi Team",
            description="Televisión en directo P2P: emite con OBS y mira salas sin servidor central.",
            min_browser_version="3.5.0",
            dependencies=["cryptography"],
            permissions=["network_access", "ui_modification", "clipboard"],
            icon="assets/tv.svg",
            tags=["streaming", "p2p", "obs", "live"],
        )

    def initialize(self, browser_instance) -> bool:
        try:
            from .ui.bridge import NodeBridge
            from .ui.panel import KatphiTVPanel

            self.browser = browser_instance
            self.bridge = NodeBridge()
            self.panel = KatphiTVPanel(self.bridge, self.open_player)
            self.panel.set_close_callback(self._hide_panel)
            self.sidebar_action = self._make_action()
            app = QApplication.instance()
            if app is not None:
                app.aboutToQuit.connect(self._on_quit)
            self.bridge.start()
            logger.info("[KatphiTV] Inicializado")
            return True
        except Exception as e:
            logger.exception("[KatphiTV] Error al inicializar: %s", e)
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
            icon = build_strip_icon(ICON_PATH, color, size)
        except Exception:
            icon = QIcon(ICON_PATH)
        action = QAction(icon, "Katphi TV", self.browser)
        action.setToolTip("Katphi TV — directos P2P")
        # El navegador re-tiñe los iconos del sidebar con el tema usando esta ruta
        action.setProperty("strip_icon_path", ICON_PATH)
        action.triggered.connect(self.toggle_panel)
        return action

    # ── Interfaz con el navegador ────────────────────────────────────────

    def get_panel(self):
        return self.panel

    def get_sidebar_action(self):
        return self.sidebar_action

    def toggle_panel(self) -> None:
        b = self.browser
        if b is None or self.panel is None:
            return
        stack = getattr(b, "advanced_panel_stack", None)
        if stack is not None and stack.currentWidget() is self.panel and stack.isVisible():
            self._hide_panel()
        else:
            b.show_advanced_panel(self.panel)

    def _hide_panel(self) -> None:
        if self.browser is not None and hasattr(self.browser, "hide_advanced_panel"):
            self.browser.hide_advanced_panel()

    def open_url_in_tab(self, url: str) -> None:
        tm = getattr(self.browser, "tab_manager", None)
        if tm is not None:
            tm.add_new_tab(url)

    def open_player(self, room_id: str, title: str = "", own: bool = False) -> None:
        from .ui.player import PlayerWindow

        win = self.players.get(room_id)
        if win is not None:
            win.showNormal()
            win.raise_()
            win.activateWindow()
            return
        win = PlayerWindow(self.bridge, room_id, title, own=own, open_url=self.open_url_in_tab)
        win.closed.connect(lambda rid: self.players.pop(rid, None))
        self.players[room_id] = win
        win.show()
        win.start()

    # ── Ciclo de vida ────────────────────────────────────────────────────

    def _on_quit(self) -> None:
        self.shutdown()

    def shutdown(self) -> bool:
        try:
            for win in list(self.players.values()):
                win.close()
            self.players.clear()
            if self.bridge is not None:
                self.bridge.stop()
                self.bridge = None
            b = self.browser
            if b is not None and self.panel is not None:
                stack = getattr(b, "advanced_panel_stack", None)
                if stack is not None and stack.indexOf(self.panel) >= 0:
                    if stack.currentWidget() is self.panel and stack.isVisible():
                        self._hide_panel()
                    stack.removeWidget(self.panel)
                self.panel.deleteLater()
            if b is not None and self.sidebar_action is not None and hasattr(b, "side_strip"):
                b.side_strip.removeAction(self.sidebar_action)
            self.panel = None
            self.sidebar_action = None
            return True
        except Exception as e:
            logger.error("[KatphiTV] Error al cerrar: %s", e)
            return False


# ─── Interfaz del módulo (UnifiedPluginManager) ──────────────────────────────

_plugin_instance = None


def initialize_plugin() -> bool:
    global _plugin_instance
    try:
        _plugin_instance = KatphiTVPlugin()
        return True
    except Exception as e:
        logger.error("[katphi_tv] initialize_plugin: %s", e)
        return False


def get_plugin_instance():
    return _plugin_instance


def get_plugin_info() -> dict:
    return {
        "id": PLUGIN_ID,
        "name": "Katphi TV",
        "version": PLUGIN_VERSION,
        "premium": True,
        "available": _plugin_instance is not None,
    }


def shutdown_plugin() -> bool:
    global _plugin_instance
    if _plugin_instance:
        result = _plugin_instance.shutdown()
        _plugin_instance = None
        return result
    return True
