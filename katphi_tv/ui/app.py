"""
Ventana de Katphi Net: TV, Mensajes, Bóveda, Transferencias, Red y Ajustes.

Barra de navegación con iconos SVG, páginas en una pila, colores del tema
activo de Katphi (se repinta al cambiar de tema). Mensajes, Bóveda y
Transferencias piden abrir la bóveda; TV funciona sin ella.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (QButtonGroup, QHBoxLayout, QStackedWidget, QToolButton,
                               QVBoxLayout, QWidget)

from . import icons
from .common import IconButton, IconLabel, label
from .lockscreen import LockScreen
from .messages import MessagesPage
from .panel import KatphiTVPanel
from .style import app_qss, theme_colors
from .transfers import TransfersPage
from .vaultpage import VaultPage

logger = logging.getLogger(__name__)

PAGES = [("tv", "tv", "TV en directo"), ("chat", "chat", "Mensajes"), ("vault", "vault", "Bóveda"),
         ("transfer", "transfer", "Transferencias"), ("network", "network", "Red"),
         ("settings", "settings", "Ajustes")]
LOCKED_PAGES = {"chat", "vault", "transfer"}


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

    def __init__(self, bridge, open_player, open_url=None, parent=None):
        super().__init__(parent, Qt.Window)
        self.bridge = bridge
        self.setObjectName("knRoot")
        self.setWindowTitle("Katphi Net")
        self.resize(1180, 760)
        self.setMinimumSize(820, 540)
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        rail = QWidget()
        rail.setObjectName("knRail")
        rail.setFixedWidth(60)
        rv = QVBoxLayout(rail)
        rv.setContentsMargins(8, 12, 8, 12)
        rv.setSpacing(6)
        self.nav = QButtonGroup(self)
        self.nav.setExclusive(True)
        self.buttons = {}
        for key, icon_name, tip in PAGES:
            if key == "network":
                rv.addStretch()
            b = NavButton(key, icon_name, tip)
            b.clicked.connect(lambda _c=False, k=key: self.show_page(k))
            self.nav.addButton(b)
            self.buttons[key] = b
            rv.addWidget(b, 0, Qt.AlignHCenter)
        self.lock_btn = IconButton("lock", "Bloquear la bóveda", self._lock_vault, size=20)
        self.lock_btn.setFixedSize(44, 44)
        rv.addWidget(self.lock_btn, 0, Qt.AlignHCenter)
        root.addWidget(rail)

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.pages = {
            "tv": KatphiTVPanel(bridge, open_player, sections=("rooms", "broadcast")),
            "chat": MessagesPage(bridge),
            "vault": VaultPage(bridge, send_to_chat=self._send_files_to_chat),
            "transfer": TransfersPage(bridge),
            "network": KatphiTVPanel(bridge, open_player, sections=("network",)),
            "settings": KatphiTVPanel(bridge, open_player, sections=("settings",)),
        }
        for page in self.pages.values():
            self.stack.addWidget(page)
        self.lock = LockScreen(bridge)
        self.lock.unlocked.connect(self._after_unlock)
        self.stack.addWidget(self.lock)
        self.current = "tv"
        self.vault_info = {}
        bridge.net_event.connect(self._on_event)
        bridge.node_started.connect(self._refresh_vault)
        self._connect_theme()
        self.apply_theme()
        self.show_page("tv")
        if bridge.ready:
            self._refresh_vault()

    # ── Navegación ───────────────────────────────────────────────────────

    def show_page(self, key: str) -> None:
        self.current = key
        self.buttons[key].setChecked(True)
        if key in LOCKED_PAGES and not self.vault_info.get("unlocked"):
            self.lock.refresh(self.vault_info)
            self.stack.setCurrentWidget(self.lock)
            return
        page = self.pages[key]
        self.stack.setCurrentWidget(page)
        if hasattr(page, "reload"):
            page.reload()

    def _refresh_vault(self) -> None:
        self.bridge.call("vault_info", on_done=self._set_vault)

    def _set_vault(self, info: dict) -> None:
        self.vault_info = info or {}
        self.lock_btn.setVisible(bool(self.vault_info.get("unlocked")))
        if self.current in LOCKED_PAGES:
            self.show_page(self.current)

    def _after_unlock(self) -> None:
        self._refresh_vault()

    def _lock_vault(self) -> None:
        self.bridge.call("vault_lock")

    def _on_event(self, event: str, data) -> None:
        if event == "vault":
            self._set_vault(data)

    def _send_files_to_chat(self, fids) -> None:
        from .common import FormDialog
        from PySide6.QtWidgets import QListWidget, QListWidgetItem

        def pick(convs):
            dlg = FormDialog(self, "Enviar a", "Enviar")
            lst = QListWidget()
            for cv in convs:
                if cv.get("removed"):
                    continue
                it = QListWidgetItem(cv.get("title", ""))
                it.setData(Qt.UserRole, cv["id"])
                lst.addItem(it)
            dlg.add("Conversación", lst)
            if dlg.exec() and lst.currentItem():
                cid = lst.currentItem().data(Qt.UserRole)
                for fid in fids:
                    self.bridge.call("send_file", cid, fid, None, "")
                self.show_page("chat")
                self.pages["chat"].open_conv(cid)
        self.bridge.call("conversations", on_done=pick)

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
