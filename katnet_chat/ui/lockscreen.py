"""Pantalla para crear o abrir la bóveda cifrada."""
from __future__ import annotations

from katnet._tr import tr
import shutil
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QSpinBox, QVBoxLayout, QWidget)

from katnet.ui.common import IconLabel, label
from katnet.ui.style import fmt_size


class LockScreen(QWidget):
    unlocked = Signal()

    def __init__(self, bridge, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        outer = QVBoxLayout(self)
        outer.addStretch()
        row = QHBoxLayout()
        row.addStretch()
        self.card = QFrame()
        self.card.setObjectName("knCard")
        self.card.setFixedWidth(440)
        row.addWidget(self.card)
        row.addStretch()
        outer.addLayout(row)
        outer.addStretch()
        v = QVBoxLayout(self.card)
        v.setContentsMargins(28, 28, 28, 28)
        v.setSpacing(10)
        self.icon = IconLabel("vault", 40, "accent")
        self.icon.setAlignment(Qt.AlignCenter)
        v.addWidget(self.icon)
        self.title = label("", "knH1")
        self.title.setAlignment(Qt.AlignCenter)
        v.addWidget(self.title)
        self.text = label("", "knMuted", wrap=True)
        self.text.setAlignment(Qt.AlignCenter)
        v.addWidget(self.text)

        self.pass1 = QLineEdit()
        self.pass1.setEchoMode(QLineEdit.Password)
        self.pass1.setPlaceholderText(tr("Contraseña"))
        self.pass1.returnPressed.connect(self._submit)
        v.addWidget(self.pass1)
        self.pass2 = QLineEdit()
        self.pass2.setEchoMode(QLineEdit.Password)
        self.pass2.setPlaceholderText(tr("Repite la contraseña"))
        self.pass2.returnPressed.connect(self._submit)
        v.addWidget(self.pass2)

        self.size_row = QWidget()
        sr = QHBoxLayout(self.size_row)
        sr.setContentsMargins(0, 0, 0, 0)
        sr.addWidget(label(tr("Tamaño de la bóveda"), "knMuted"))
        self.size = QSpinBox()
        self.size.setRange(1, 100000)
        self.size.setValue(10)
        self.size.setSuffix(tr(" GB"))
        sr.addStretch()
        sr.addWidget(self.size)
        v.addWidget(self.size_row)

        self.path_row = QWidget()
        pr = QHBoxLayout(self.path_row)
        pr.setContentsMargins(0, 0, 0, 0)
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        choose = QPushButton(tr("Cambiar…"))
        choose.clicked.connect(self._choose_dir)
        pr.addWidget(self.path, 1)
        pr.addWidget(choose)
        v.addWidget(self.path_row)
        self.free = label("", "knMuted")
        v.addWidget(self.free)

        self.error = label("", wrap=True)
        from katnet.ui.style import theme_colors
        self.error.setStyleSheet(f"QWidget {{ color: {theme_colors()['error']}; }}")
        v.addWidget(self.error)
        self.button = QPushButton("")
        self.button.setProperty("role", "primary")
        self.button.clicked.connect(self._submit)
        v.addWidget(self.button)
        self.hint = label(tr("La contraseña no se puede recuperar: si la olvidas, el contenido de la "
                          "bóveda se pierde."), "knMuted", wrap=True)
        v.addWidget(self.hint)
        self.info = {}

    def refresh(self, info: dict) -> None:
        self.info = info or {}
        exists = bool(self.info.get("exists"))
        self.title.setText(tr("Abre tu bóveda") if exists else tr("Crea tu bóveda cifrada"))
        self.text.setText(
            tr("Tus mensajes, contactos y archivos están cifrados en este equipo.") if exists else
            tr("Aquí se guardan cifrados tus mensajes, contactos, tus archivos y los que recibas "
            "de otros usuarios. Elige una contraseña y cuánto espacio puede ocupar."))
        for w in (self.pass2, self.size_row, self.path_row, self.free, self.hint):
            w.setVisible(not exists)
        self.button.setText(tr("Abrir") if exists else tr("Crear bóveda"))
        self.path.setText(self.info.get("path", ""))
        self._update_free()
        self.error.setText("")
        self.pass1.clear()
        self.pass2.clear()
        self.pass1.setFocus()

    def _update_free(self) -> None:
        p = Path(self.path.text() or ".")
        while not p.exists() and p != p.parent:
            p = p.parent
        try:
            free = shutil.disk_usage(p).free
            self.free.setText(tr("Libre en el disco: {value}", value=fmt_size(free)))
            self.size.setMaximum(max(1, int(free / 1024 ** 3)))
        except OSError:
            self.free.setText("")

    def _choose_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, tr("Carpeta de la bóveda"), self.path.text())
        if d:
            self.path.setText(str(Path(d) / "KatphiVault"))
            self._update_free()

    def _submit(self) -> None:
        pw = self.pass1.text()
        self.error.setText("")
        if self.info.get("exists"):
            self.button.setEnabled(False)
            self.bridge.call("vault_unlock", pw, on_done=self._done, on_error=self._fail)
            return
        if len(pw) < 8:
            self.error.setText(tr("La contraseña debe tener al menos 8 caracteres."))
            return
        if pw != self.pass2.text():
            self.error.setText(tr("Las contraseñas no coinciden."))
            return
        self.button.setEnabled(False)
        self.bridge.call("vault_create", pw, self.size.value() * 1024, self.path.text(),
                         on_done=self._done, on_error=self._fail)

    def _done(self, _info) -> None:
        self.button.setEnabled(True)
        self.pass1.clear()
        self.pass2.clear()
        self.unlocked.emit()

    def _fail(self, err) -> None:
        self.button.setEnabled(True)
        self.error.setText(str(err))
        self.pass1.selectAll()
        self.pass1.setFocus()
