#!/usr/bin/env python3
"""
Katphi Chat — mensajería cifrada P2P y bóveda cifrada en tu disco.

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
if PLUGIN_DIR in sys.path:          # katnet_chat va dentro del plugin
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

PLUGIN_ID = "katphi_chat"
PLUGIN_VERSION = "1.3.1"


class KatphiChatPlugin(KatnetPlugin):
    PLUGIN_ID = PLUGIN_ID
    NAME = "Katphi Chat"
    VERSION = PLUGIN_VERSION
    DESCRIPTION = tr("Mensajería cifrada P2P sobre Tor (chats, grupos, canales) y bóveda cifrada en tu disco.")
    TOOLTIP = tr("Katphi Chat: mensajes y bóveda cifrada")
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
        return [PageSpec("chat", "chat", tr("Mensajes"), chat_page, 20),
                PageSpec("vault", "vault", tr("Bóveda"), vault_page, 30)]

    def sections(self):
        from katnet_chat.ui.gate import VaultSection
        return [SectionSpec("vault", VaultSection, 400)]

    def rail(self):
        from katnet_chat.ui.gate import VaultLockButton
        return [RailSpec("vault_lock", lambda bridge, win: VaultLockButton(bridge), 10)]

    def initialize(self, browser_instance) -> bool:
        ok = super().initialize(browser_instance)
        if ok:
            try:   # avisos de mensajes nuevos para el control por voz desde el arranque
                from katnet_chat.assistant import ChatTools
                self._assistant = ChatTools(self)
                self._assistant._watch()
            except Exception as e:
                logger.warning("[katphi_chat] Asistente no disponible: %s", e)
        return ok

    def get_assistant_tools(self):
        """Leer y enviar mensajes por voz o desde el chat del asistente (katnet_chat/assistant.py)."""
        if self.bridge is None:
            return []
        from katnet_chat.assistant import ChatTools
        if getattr(self, "_assistant", None) is None:
            self._assistant = ChatTools(self)
        return [self._assistant.spec()]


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
