#!/usr/bin/env python3
"""
Katphi TV — TV en directo P2P sobre Tor, sin servidor central.

Plugin gratuito de Katphi Net (funciones extra con Katphi Net Plus). Comparte con los demás plugins de Katphi Net
(Katphi TV, Katphi Chat, Katphi Files) un único nodo sobre Tor y una
ventana; cada uno funciona también por sí solo. Ver README.md.
"""
from __future__ import annotations

import logging
import os
import sys

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
KATNET_PLUGINS = ("katphi_tv", "katphi_chat", "katphi_files")


def _katnet_version(base: str) -> tuple:
    """Versión del núcleo katnet que hay en ``base`` (sin importarlo), o ()."""
    try:
        with open(os.path.join(base, "katnet", "node.py"), encoding="utf-8") as f:
            for line in f:
                if line.startswith("VERSION = "):
                    return tuple(int(x) for x in line.split('"')[1].split("."))
    except (OSError, ValueError, IndexError):
        pass
    return ()


def _newest_katnet() -> str:
    """Cada plugin de Katphi Net lleva su copia de katnet y Python solo carga
    una (la del primer plugin que arranca): se usa la más nueva de las
    instaladas, para que un plugin sin actualizar no deje a los demás con un
    núcleo antiguo."""
    root = os.path.dirname(PLUGIN_DIR)
    if os.path.basename(root) == os.path.basename(PLUGIN_DIR):   # ZIP instalado: <id>/<id>/
        root = os.path.dirname(root)
    best, best_v = PLUGIN_DIR, _katnet_version(PLUGIN_DIR)
    for pid in KATNET_PLUGINS:
        for base in (os.path.join(root, pid, pid), os.path.join(root, pid)):
            v = _katnet_version(base)
            if v > best_v:
                best, best_v = base, v
    return best


if "katnet" not in sys.modules:
    sys.path.insert(0, _newest_katnet())
    import katnet  # noqa: E402,F401
    sys.path.pop(0)
if PLUGIN_DIR in sys.path:          # katnet_tv va dentro del plugin
    sys.path.remove(PLUGIN_DIR)
sys.path.insert(0, PLUGIN_DIR)

from katnet.ui.plugin_support import KatnetPlugin  # noqa: E402
from katnet._tr import tr  # noqa: E402  (después de elegir el núcleo katnet)
from katnet.ui.runtime import PageSpec, RailSpec, SectionSpec  # noqa: E402,F401

logger = logging.getLogger(__name__)
if _katnet_version(os.path.dirname(os.path.dirname(os.path.abspath(sys.modules["katnet"].__file__)))) \
        < _katnet_version(PLUGIN_DIR):
    logger.warning(tr("Katphi Net: hay un núcleo katnet más antiguo cargado (%s); actualiza todos "
                   "los plugins de Katphi Net"), sys.modules["katnet"].__file__)

PLUGIN_ID = "katphi_tv"
PLUGIN_VERSION = "1.3.1"


class KatphiTVPlugin(KatnetPlugin):
    PLUGIN_ID = PLUGIN_ID
    NAME = "Katphi TV"
    VERSION = PLUGIN_VERSION
    DESCRIPTION = tr("TV en directo P2P sobre Tor: emite desde OBS y mira salas sin servidor central.")
    TOOLTIP = tr("Katphi TV: salas en directo")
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
        return [PageSpec("tv", "tv", tr("TV en directo"), tv_page, 10)]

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

    def get_assistant_tools(self):
        """Uso por voz o desde el chat del asistente (katnet_tv/assistant.py)."""
        if self.bridge is None:
            return []
        from katnet_tv.assistant import TVTools
        if getattr(self, "_assistant", None) is None:
            self._assistant = TVTools(self)
        return [self._assistant.spec()]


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
        "premium": False,
        "available": _plugin_instance is not None,
    }


def shutdown_plugin() -> bool:
    global _plugin_instance
    if _plugin_instance:
        result = _plugin_instance.shutdown()
        _plugin_instance = None
        return result
    return True
