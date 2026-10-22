#!/usr/bin/env python3
"""
Katphi TV — TV en directo P2P sobre Tor, sin servidor central.

Plugin premium de Katphi Net. Comparte con los demás plugins de Katphi Net
(Katphi TV, Katphi Chat, Katphi Files) un único nodo sobre Tor y una
ventana; cada uno funciona también por sí solo. Ver README.md.
"""
from __future__ import annotations

import logging
import os
import sys

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if PLUGIN_DIR not in sys.path:      # katnet y katnet_tv van dentro del plugin
    sys.path.insert(0, PLUGIN_DIR)

from katnet.ui.plugin_support import KatnetPlugin  # noqa: E402
from katnet.ui.runtime import PageSpec, RailSpec, SectionSpec  # noqa: E402,F401

logger = logging.getLogger(__name__)

PLUGIN_ID = "katphi_tv"
PLUGIN_VERSION = "1.1.0"


class KatphiTVPlugin(KatnetPlugin):
    PLUGIN_ID = PLUGIN_ID
    NAME = "Katphi TV"
    VERSION = PLUGIN_VERSION
    DESCRIPTION = "TV en directo P2P sobre Tor: emite desde OBS y mira salas sin servidor central."
    TOOLTIP = "Katphi TV: salas en directo"
    ICON_PATH = os.path.join(PLUGIN_DIR, "assets", "tv.svg")
    ICON = "assets/tv.svg"
    TAGS = ["streaming", "p2p", "obs", "live", "tor"]
    FEATURE = "tv"
    HOME_PAGE = "tv"

    def __init__(self):
        super().__init__()
        self.players = {}

    def feature_factory(self):
        def make():
            from katnet_tv.core.service import TVFeature
            return TVFeature()
        return make

    def pages(self):
        def tv_page(bridge, win):
            from katnet_tv.ui.panel import KatphiTVPanel
            return KatphiTVPanel(bridge, self.open_player, sections=("rooms", "broadcast"))
        return [PageSpec("tv", "tv", "TV en directo", tv_page, 10)]

    def sections(self):
        from katnet_tv.ui.settings import TVBroadcastSection, TVContentSection
        return [SectionSpec("tv_content", TVContentSection, 300),
                SectionSpec("tv_broadcast", TVBroadcastSection, 310)]

    def open_player(self, room_id: str, title: str = "", own: bool = False) -> None:
        from katnet_tv.ui.player import PlayerWindow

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

    def close_extra(self) -> None:
        for win in list(self.players.values()):
            win.close()
        self.players.clear()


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
