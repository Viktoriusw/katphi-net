"""
Ventana de Katphi Net.

Barra de navegación con iconos SVG y páginas en una pila, con los colores
del tema activo de Katphi (se repinta al cambiar de tema). Las páginas las
aportan los plugins instalados (TV, Mensajes y Bóveda, Archivos); Red y
Ajustes son comunes. Se reconstruye al instalar o quitar un plugin.
"""
from __future__ import annotations

from katnet._tr import tr
import logging
from typing import Dict

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (QButtonGroup, QHBoxLayout, QStackedWidget, QToolButton,
                               QVBoxLayout, QWidget)

from . import icons
from .common import EmptyState, IconButton, IconLabel
from .netpages import GeneralSection, NetworkPage, NetworkSection, SettingsPage
from .runtime import PageSpec, SectionSpec
from .style import app_qss, theme_colors

logger = logging.getLogger(__name__)

def _search_page(bridge, win):
    from .searchpage import SearchPage
    return SearchPage(bridge, win)


BASE_PAGES = [PageSpec("search", "search", tr("Buscador"), _search_page, 50),
              PageSpec("network", "network", "Red", lambda bridge, win: NetworkPage(bridge), 900),
              PageSpec("settings", "settings", tr("Ajustes"), lambda bridge, win: SettingsPage(bridge), 1000)]
BASE_SECTIONS = [SectionSpec("general", GeneralSection, 0), SectionSpec("network", NetworkSection, 900)]


class NavButton(QToolButton):
    def __init__(self, key: str, icon_name: str, tooltip: str, parent=None):
        super().__init__(parent)
        self.key = key
        self.icon_name = icon_name
        self.setObjectName("knNav")
        self.setCheckable(True)
        self.setToolTip(tooltip)
        self.setCursor(Qt.PointingHandCursor)
        self.setIconSize(QSize(22, 22))
        self.setFixedSize(44, 44)
        self.toggled.connect(lambda _c: self.retint())
        self.retint()

    def retint(self) -> None:
        c = theme_colors()
        self.setIcon(icons.icon(self.icon_name, c["accent"] if self.isChecked() else c["text_secondary"], 22))


class KatphiNetWindow(QWidget):
    closed = Signal()

    def __init__(self, runtime, parent=None):
        super().__init__(parent, Qt.Window)
        self.runtime = runtime
        self.bridge = runtime.bridge
        self.setObjectName("knRoot")
        self.setWindowTitle(tr("Katphi Net"))
        self.resize(1180, 760)
        self.setMinimumSize(820, 540)
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        rail = QWidget()
        rail.setObjectName("knRail")
        rail.setFixedWidth(60)
        self.rail = QVBoxLayout(rail)
        self.rail.setContentsMargins(8, 12, 8, 12)
        self.rail.setSpacing(6)
        root.addWidget(rail)
        self.nav = QButtonGroup(self)
        self.nav.setExclusive(True)
        self.buttons: Dict[str, NavButton] = {}
        self.rail_widgets: Dict[str, QWidget] = {}

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.pages: Dict[str, QWidget] = {}
        self.empty = EmptyState("network", "Katphi Net", "Instala Katphi TV, Katphi Chat o Katphi Files.")
        self.stack.addWidget(self.empty)
        self.current = ""
        self.sync()
        self._connect_theme()
        self.apply_theme()

    # ── Páginas registradas ──────────────────────────────────────────────

    def specs(self):
        return self.runtime.pages() + BASE_PAGES

    def sync(self) -> None:
        """Ajusta páginas, botones y secciones de ajustes a los plugins instalados."""
        specs = self.specs()
        keys = [p.key for p in specs]
        for key in [k for k in self.pages if k not in keys]:
            page = self.pages.pop(key)
            self.stack.removeWidget(page)
            page.deleteLater()
        for spec in specs:
            if spec.key not in self.pages:
                page = spec.factory(self.bridge, self)
                self.pages[spec.key] = page
                self.stack.addWidget(page)
        self.pages = {k: self.pages[k] for k in keys}
        # Barra lateral: se rehace en orden
        while self.rail.count():
            item = self.rail.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
        for b in list(self.buttons.values()):
            self.nav.removeButton(b)
            b.deleteLater()
        self.buttons.clear()
        for spec in specs:
            if spec.key == "network":
                self.rail.addStretch()
                for rs in self.runtime.rail():
                    w = self.rail_widgets.get(rs.key)
                    if w is None:
                        w = self.rail_widgets[rs.key] = rs.factory(self.bridge, self)
                    self.rail.addWidget(w, 0, Qt.AlignHCenter)
            b = NavButton(spec.key, spec.icon, spec.title)
            b.clicked.connect(lambda _c=False, k=spec.key: self.show_page(k))
            self.nav.addButton(b)
            self.buttons[spec.key] = b
            self.rail.addWidget(b, 0, Qt.AlignHCenter)
        rail_keys = {rs.key for rs in self.runtime.rail()}
        for key in [k for k in self.rail_widgets if k not in rail_keys]:
            self.rail_widgets.pop(key).deleteLater()
        settings = self.pages.get("settings")
        if settings is not None:
            settings.set_sections(sorted(BASE_SECTIONS + self.runtime.sections(), key=lambda s: s.order))
        if self.current not in self.pages:
            self.current = ""
        self.show_page(self.current or keys[0])

    def page(self, key: str):
        return self.pages.get(key)

    def show_page(self, key: str) -> None:
        if key not in self.pages:
            return
        self.current = key
        self.buttons[key].setChecked(True)
        page = self.pages[key]
        self.stack.setCurrentWidget(page)
        if hasattr(page, "reload"):
            page.reload()

    # ── Tema ─────────────────────────────────────────────────────────────

    def _connect_theme(self) -> None:
        try:
            from ui.core.theme_engine import get_theme_engine
            te = get_theme_engine()
            if te is not None:
                te.theme_changed.connect(lambda *_a: QTimer.singleShot(0, self.apply_theme))
        except Exception:
            pass

    def apply_theme(self) -> None:
        c = theme_colors()
        self.setStyleSheet(app_qss(c))
        for b in self.buttons.values():
            b.retint()
        IconButton.retint_all()
        for lbl in self.findChildren(IconLabel):
            lbl.retint()
        for page in self.pages.values():
            if hasattr(page, "_apply_base_theme"):
                page._apply_base_theme()

    def closeEvent(self, e) -> None:
        self.closed.emit()
        super().closeEvent(e)
