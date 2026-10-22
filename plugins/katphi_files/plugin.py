#!/usr/bin/env python3
"""
Katphi Files — intercambio de archivos P2P cifrado sobre Tor.

Plugin premium de Katphi Net. Comparte con los demás plugins de Katphi Net
(Katphi TV, Katphi Chat, Katphi Files) un único nodo sobre Tor y una
ventana; cada uno funciona también por sí solo. Ver README.md.
"""
from __future__ import annotations

import logging
import os
import sys

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if PLUGIN_DIR not in sys.path:      # katnet y katnet_files van dentro del plugin
    sys.path.insert(0, PLUGIN_DIR)

from katnet.ui.plugin_support import KatnetPlugin  # noqa: E402
from katnet.ui.runtime import PageSpec, RailSpec, SectionSpec  # noqa: E402,F401

logger = logging.getLogger(__name__)

PLUGIN_ID = "katphi_files"
PLUGIN_VERSION = "1.1.0"


class KatphiFilesPlugin(KatnetPlugin):
    PLUGIN_ID = PLUGIN_ID
    NAME = "Katphi Files"
    VERSION = PLUGIN_VERSION
    DESCRIPTION = "Envío de archivos P2P sobre Tor, cifrado, verificado y reanudable, sin servidor."
    TOOLTIP = "Katphi Files: enviar y recibir archivos"
    ICON_PATH = os.path.join(PLUGIN_DIR, "assets", "files.svg")
    ICON = "assets/files.svg"
    TAGS = ["files", "p2p", "tor", "transfer", "encryption"]
    FEATURE = "files"
    HOME_PAGE = "files"

    def feature_factory(self):
        def make():
            from katnet_files.core.service import FilesFeature
            return FilesFeature()
        return make

    def pages(self):
        def files_page(bridge, win):
            from katnet_files.ui.transfers import FilesPage
            return FilesPage(bridge)
        return [PageSpec("files", "transfer", "Archivos", files_page, 40)]

    def sections(self):
        from katnet_files.ui.transfers import FilesSection
        return [SectionSpec("files", FilesSection, 500)]


# ─── Interfaz del módulo (UnifiedPluginManager) ──────────────────────────────

_plugin_instance = None


def initialize_plugin() -> bool:
    global _plugin_instance
    try:
        _plugin_instance = KatphiFilesPlugin()
        return True
    except Exception as e:
        logger.error("[katphi_files] initialize_plugin: %s", e)
        return False


def get_plugin_instance():
    return _plugin_instance


def get_plugin_info() -> dict:
    return {
        "id": PLUGIN_ID,
        "name": "Katphi Files",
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
