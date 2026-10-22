#!/usr/bin/env python3
"""
Katphi Chat — mensajería cifrada P2P y bóveda cifrada en tu disco.

Plugin premium de Katphi Net. Comparte con los demás plugins de Katphi Net
(Katphi TV, Katphi Chat, Katphi Files) un único nodo sobre Tor y una
ventana; cada uno funciona también por sí solo. Ver README.md.
"""
from __future__ import annotations

import logging
import os
import sys

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if PLUGIN_DIR not in sys.path:      # katnet y katnet_chat van dentro del plugin
    sys.path.insert(0, PLUGIN_DIR)

from katnet.ui.plugin_support import KatnetPlugin  # noqa: E402
from katnet.ui.runtime import PageSpec, RailSpec, SectionSpec  # noqa: E402,F401

logger = logging.getLogger(__name__)

PLUGIN_ID = "katphi_chat"
PLUGIN_VERSION = "1.1.0"


class KatphiChatPlugin(KatnetPlugin):
    PLUGIN_ID = PLUGIN_ID
    NAME = "Katphi Chat"
    VERSION = PLUGIN_VERSION
    DESCRIPTION = "Mensajería cifrada P2P sobre Tor (chats, grupos, canales) y bóveda cifrada en tu disco."
    TOOLTIP = "Katphi Chat: mensajes y bóveda cifrada"
    ICON_PATH = os.path.join(PLUGIN_DIR, "assets", "chat.svg")
    ICON = "assets/chat.svg"
    TAGS = ["chat", "p2p", "tor", "vault", "encryption"]
    FEATURE = "chat"
    HOME_PAGE = "chat"

    def feature_factory(self):
        def make():
            from katnet_chat.core.service import ChatFeature
            return ChatFeature()
        return make

    def pages(self):
        from katnet_chat.ui.gate import VaultGate, send_files_to_chat

        def chat_page(bridge, win):
            from katnet_chat.ui.messages import MessagesPage
            return VaultGate(bridge, lambda: MessagesPage(bridge))

        def vault_page(bridge, win):
            from katnet_chat.ui.vaultpage import VaultPage
            return VaultGate(bridge, lambda: VaultPage(
                bridge, send_to_chat=lambda fids: send_files_to_chat(win, bridge, fids)))
        return [PageSpec("chat", "chat", "Mensajes", chat_page, 20),
                PageSpec("vault", "vault", "Bóveda", vault_page, 30)]

    def sections(self):
        from katnet_chat.ui.gate import VaultSection
        return [SectionSpec("vault", VaultSection, 400)]

    def rail(self):
        from katnet_chat.ui.gate import VaultLockButton
        return [RailSpec("vault_lock", lambda bridge, win: VaultLockButton(bridge), 10)]


# ─── Interfaz del módulo (UnifiedPluginManager) ──────────────────────────────

_plugin_instance = None


def initialize_plugin() -> bool:
    global _plugin_instance
    try:
        _plugin_instance = KatphiChatPlugin()
        return True
    except Exception as e:
        logger.error("[katphi_chat] initialize_plugin: %s", e)
        return False


def get_plugin_instance():
    return _plugin_instance


def get_plugin_info() -> dict:
    return {
        "id": PLUGIN_ID,
        "name": "Katphi Chat",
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
