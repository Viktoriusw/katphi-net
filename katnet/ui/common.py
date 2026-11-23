"""Piezas comunes de la interfaz de Katphi Net."""
from __future__ import annotations

from katnet._tr import tr
import hashlib
from typing import Callable, List, Optional

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QInputDialog, QLabel,
                               QLineEdit, QMessageBox, QToolButton, QVBoxLayout, QWidget)

from . import icons
from .style import theme_colors

_AVATAR_HUES = [210, 160, 30, 280, 340, 100, 190, 250, 15, 130]


def initials(name: str) -> str:
    parts = [p for p in (name or "?").replace("-", " ").split() if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[1][0]).upper()


class Avatar(QWidget):
    """Círculo con iniciales y color estable según el ID (sin imágenes ni emojis)."""

    def __init__(self, name: str = "", key: str = "", size: int = 40, icon_name: str = "",
                 parent=None):
        super().__init__(parent)
        self._name, self._key, self._size, self._icon = name, key or name, size, icon_name
        self.online = False
        self.setFixedSize(size, size)

    def set(self, name: str, key: str = "", icon_name: str = "") -> None:
        self._name, self._key, self._icon = name, key or name, icon_name
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        h = int(hashlib.sha256(self._key.encode()).hexdigest()[:4], 16)
        color = QColor.fromHsl(_AVATAR_HUES[h % len(_AVATAR_HUES)], 120, 120)
        s = self._size
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawEllipse(0, 0, s, s)
        if self._icon:
            px = icons.pixmap(self._icon, "#ffffff", int(s * 0.5))
            p.drawPixmap(int(s * 0.25), int(s * 0.25), px)
        else:
            f = QFont(self.font())
            f.setPixelSize(int(s * 0.38))
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor("#ffffff"))
            p.drawText(QRectF(0, 0, s, s), Qt.AlignCenter, initials(self._name))
        if self.online:
            c = theme_colors()
            d = max(8, s // 4)
            p.setBrush(QColor(c["success"]))
            p.setPen(QColor(c["surface_0"]))
            p.drawEllipse(s - d, s - d, d - 1, d - 1)
        p.end()


class IconButton(QToolButton):
    """Botón solo icono que se vuelve a teñir con el tema."""

    _all: List["IconButton"] = []

    def __init__(self, icon_name: str, tooltip: str = "", callback: Optional[Callable] = None,
                 size: int = 18, parent=None, accent: bool = False, object_name: str = "knTool"):
        super().__init__(parent)
        self.icon_name = icon_name
        self.icon_size = size
        self.accent = accent
        self.setObjectName(object_name)
        self.setToolTip(tooltip)
        self.setCursor(Qt.PointingHandCursor)
        self.setIconSize(QSize(size, size))
        self.setAutoRaise(True)
        if callback:
            self.clicked.connect(callback)
        IconButton._all.append(self)
        self.retint()

    def set_icon_name(self, name: str) -> None:
        self.icon_name = name
        self.retint()

    def retint(self) -> None:
        c = theme_colors()
        color = c["accent"] if (self.accent or (self.isCheckable() and self.isChecked())) \
            else c["text_secondary"]
        self.setIcon(icons.icon(self.icon_name, color, self.icon_size))

    @classmethod
    def retint_all(cls) -> None:
        alive = []
        for b in cls._all:
            try:
                b.retint()
                alive.append(b)
            except RuntimeError:     # el widget ya no existe
                pass
        cls._all = alive


class IconLabel(QLabel):
    def __init__(self, icon_name: str, size: int = 16, color_key: str = "text_secondary", parent=None):
        super().__init__(parent)
        self.icon_name, self.icon_size, self.color_key = icon_name, size, color_key
        self.retint()

    def set_icon_name(self, name: str, color_key: Optional[str] = None) -> None:
        self.icon_name = name
        if color_key:
            self.color_key = color_key
        self.retint()

    def retint(self) -> None:
        self.setPixmap(icons.pixmap(self.icon_name, theme_colors()[self.color_key], self.icon_size))


class EmptyState(QWidget):
    """Mensaje centrado con icono para listas y páginas vacías."""

    def __init__(self, icon_name: str, title: str, text: str = "", parent=None):
        super().__init__(parent)
        v = QVBoxLayout(self)
        v.addStretch()
        self.icon = IconLabel(icon_name, 44)
        self.icon.setAlignment(Qt.AlignCenter)
        v.addWidget(self.icon)
        t = QLabel(title)
        t.setObjectName("knTitle")
        t.setAlignment(Qt.AlignCenter)
        v.addWidget(t)
        self.text = QLabel(text)
        self.text.setObjectName("knMuted")
        self.text.setAlignment(Qt.AlignCenter)
        self.text.setWordWrap(True)
        v.addWidget(self.text)
        self.actions = QHBoxLayout()
        self.actions.addStretch()
        self.actions_end = QHBoxLayout()
        v.addLayout(self.actions)
        v.addStretch()


def label(text: str = "", name: str = "", wrap: bool = False) -> QLabel:
    lbl = QLabel(text)
    if name:
        lbl.setObjectName(name)
    lbl.setWordWrap(wrap)
    return lbl


def ask_text(parent, title: str, prompt: str, text: str = "") -> Optional[str]:
    value, ok = QInputDialog.getText(parent, title, prompt, QLineEdit.Normal, text)
    value = (value or "").strip()
    return value if ok and value else None


def confirm(parent, title: str, text: str, danger_text: str = tr("Aceptar")) -> bool:
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    yes = box.addButton(danger_text, QMessageBox.AcceptRole)
    box.addButton(tr("Cancelar"), QMessageBox.RejectRole)
    box.exec()
    return box.clickedButton() is yes


def error(parent, err) -> None:
    QMessageBox.warning(parent, tr("Katphi Net"), str(err))


def info(parent, text: str) -> None:
    QMessageBox.information(parent, tr("Katphi Net"), text)


class FormDialog(QDialog):
    """Diálogo simple: campos apilados y botones Aceptar/Cancelar."""

    def __init__(self, parent, title: str, ok_text: str = tr("Aceptar")):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        self.layout_ = QVBoxLayout(self)
        self.body = QVBoxLayout()
        self.layout_.addLayout(self.body)
        buttons = QDialogButtonBox()
        self.ok = buttons.addButton(ok_text, QDialogButtonBox.AcceptRole)
        self.ok.setProperty("role", "primary")
        buttons.addButton(tr("Cancelar"), QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.layout_.addWidget(buttons)

    def add(self, caption: str, widget: QWidget) -> QWidget:
        if caption:
            self.body.addWidget(label(caption, "knMuted"))
        self.body.addWidget(widget)
        return widget
