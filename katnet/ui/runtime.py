"""
Runtime compartido de Katphi Net dentro del navegador.

Los tres plugins premium (Katphi TV, Katphi Chat, Katphi Files) se instalan
por separado, pero en el proceso solo hay un nodo (una identidad, una
conexión a Tor) y una ventana. El primer plugin que se carga crea el
runtime; los demás se registran en él con su módulo, sus páginas, sus
secciones de ajustes y sus botones de la barra lateral de la ventana.

El runtime se guarda en ``sys`` y no en un módulo: el gestor de plugins del
navegador purga los módulos de un plugin al descargarlo, y cada ZIP lleva su
propia copia de ``katnet``.
"""
from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QObject, Signal

from .bridge import NodeBridge

logger = logging.getLogger(__name__)

_ATTR = "_katnet_runtime"


@dataclass
class PageSpec:
    key: str
    icon: str
    title: str
    factory: Callable                   # factory(bridge, window) -> QWidget
    order: int = 50


@dataclass
class SectionSpec:
    key: str
    factory: Callable                   # factory(bridge) -> SettingsSection
    order: int = 50


@dataclass
class RailSpec:
    key: str
    factory: Callable                   # factory(bridge, window) -> QWidget
    order: int = 50


@dataclass
class Registration:
    plugin_id: str
    feature: str
    pages: List[PageSpec] = field(default_factory=list)
    sections: List[SectionSpec] = field(default_factory=list)
    rail: List[RailSpec] = field(default_factory=list)


class Runtime(QObject):
    changed = Signal()
    plus_changed = Signal(bool)

    def __init__(self, data_dir=None):
        super().__init__()
        self.bridge = NodeBridge(data_dir)
        self.registrations: Dict[str, Registration] = {}
        self.window = None
        self.open_url: Optional[Callable[[str], None]] = None
        self.plus = False
        self.plus_watch = None          # vigilancia de la licencia (plugin_support)

    # ── Registro de plugins ──────────────────────────────────────────────

    def register(self, plugin_id: str, feature: str, factory: Callable,
                 pages: Optional[List[PageSpec]] = None,
                 sections: Optional[List[SectionSpec]] = None,
                 rail: Optional[List[RailSpec]] = None) -> None:
        self.registrations[plugin_id] = Registration(plugin_id, feature, list(pages or []),
                                                     list(sections or []), list(rail or []))
        self.bridge.add_feature(feature, factory)
        self.bridge.start()
        self.changed.emit()
        if self.window is not None:
            self.window.sync()

    def unregister(self, plugin_id: str) -> None:
        reg = self.registrations.pop(plugin_id, None)
        if reg is None:
            return
        if not self.registrations:
            self.shutdown()
            return
        self.bridge.remove_feature(reg.feature)
        self.changed.emit()
        if self.window is not None:
            self.window.sync()

    def shutdown(self) -> None:
        self.registrations.clear()
        if self.plus_watch is not None:
            self.plus_watch.timer.stop()
            self.plus_watch = None
        if self.window is not None:
            self.window.close()
            self.window.deleteLater()
            self.window = None
        self.bridge.stop()
        if getattr(sys, _ATTR, None) is self:
            delattr(sys, _ATTR)

    # ── Katphi Net Plus ──────────────────────────────────────────────────

    def set_plus(self, active: bool) -> None:
        active = bool(active)
        changed = active != self.plus
        self.plus = active
        self.bridge.set_plus(active)
        if changed:
            self.plus_changed.emit(active)

    # ── Registro combinado (en orden) ────────────────────────────────────

    def pages(self) -> List[PageSpec]:
        return sorted((p for r in self.registrations.values() for p in r.pages), key=lambda p: p.order)

    def sections(self) -> List[SectionSpec]:
        return sorted((s for r in self.registrations.values() for s in r.sections), key=lambda s: s.order)

    def rail(self) -> List[RailSpec]:
        return sorted((x for r in self.registrations.values() for x in r.rail), key=lambda x: x.order)

    # ── Ventana ──────────────────────────────────────────────────────────

    def open(self, page: str = "") -> None:
        from .app import KatphiNetWindow

        if self.window is None:
            self.window = KatphiNetWindow(self)
            self.window.closed.connect(lambda: None)
        if page:
            self.window.show_page(page)
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()


def get_runtime(create: bool = True, data_dir=None) -> Optional[Runtime]:
    rt = getattr(sys, _ATTR, None)
    if rt is None and create:
        rt = Runtime(data_dir)
        setattr(sys, _ATTR, rt)
    return rt
