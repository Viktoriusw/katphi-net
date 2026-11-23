"""
Piezas de Katphi Chat para la ventana común de Katphi Net:

- VaultGate: envuelve Mensajes y Bóveda; muestra la pantalla de la bóveda
  (crear/abrir) mientras esté cerrada.
- VaultLockButton: botón de la barra lateral para bloquear la bóveda.
- VaultSection: sección «Bóveda y mensajes» de Ajustes.
"""
from __future__ import annotations

from katnet._tr import tr
from typing import Callable

from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QPushButton, QSpinBox, QStackedWidget

from katnet.ui.common import FormDialog, IconButton
from katnet.ui.netpages import SettingsSection, muted
from katnet.ui.style import fmt_size

from .lockscreen import LockScreen


class VaultGate(QStackedWidget):
    def __init__(self, bridge, make_inner: Callable, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.inner = make_inner()
        self.lock = LockScreen(bridge)
        self.addWidget(self.lock)
        self.addWidget(self.inner)
        self.info: dict = {}
        self.lock.unlocked.connect(self.refresh)
        bridge.net_event.connect(self._on_event)
        bridge.node_started.connect(self.refresh)
        if bridge.ready:
            self.refresh()

    def refresh(self) -> None:
        self.bridge.call("vault_info", on_done=self._set)

    def _on_event(self, event: str, data) -> None:
        if event == "vault":
            self._set(data)

    def _set(self, info: dict) -> None:
        was_open = self.currentWidget() is self.inner
        self.info = info or {}
        if self.info.get("unlocked"):
            self.setCurrentWidget(self.inner)
            if not was_open and self.isVisible() and hasattr(self.inner, "reload"):
                self.inner.reload()
        else:
            if was_open or self.currentWidget() is not self.lock or not self.lock.info:
                self.lock.refresh(self.info)
            self.setCurrentWidget(self.lock)

    def reload(self) -> None:
        if self.info.get("unlocked") and hasattr(self.inner, "reload"):
            self.inner.reload()
        else:
            self.refresh()


class VaultLockButton(IconButton):
    def __init__(self, bridge, parent=None):
        super().__init__("lock", tr("Bloquear la bóveda"), lambda: bridge.call("vault_lock"), size=20)
        self.setFixedSize(44, 44)
        self.setVisible(False)
        bridge.net_event.connect(lambda ev, data: ev == "vault" and self.setVisible(bool(data.get("unlocked"))))
        bridge.node_started.connect(lambda: bridge.call(
            "vault_info", on_done=lambda i: self.setVisible(bool(i.get("unlocked")))))


class VaultSection(SettingsSection):
    def __init__(self, bridge, parent=None):
        super().__init__(bridge, tr("Bóveda y mensajes"), parent)
        f = self.form
        self.path = muted("")
        f.addRow(tr("Ubicación"), self.path)
        self.size = QSpinBox()
        self.size.setRange(1, 100000)
        self.size.setSuffix(tr(" GB"))
        resize = QPushButton(tr("Aplicar tamaño"))
        resize.clicked.connect(self._apply_size)
        rs = QHBoxLayout()
        rs.addWidget(self.size, 1)
        rs.addWidget(resize)
        f.addRow(tr("Tamaño máximo"), rs)
        self.autolock = QSpinBox()
        self.autolock.setRange(0, 1440)
        self.autolock.setSuffix(tr(" min"))
        self.autolock.setSpecialValueText(tr("Nunca"))
        f.addRow(tr("Bloquear tras"), self.autolock)
        chpw = QPushButton(tr("Cambiar contraseña de la bóveda"))
        chpw.clicked.connect(self._change_passphrase)
        f.addRow("", chpw)
        self.msg = muted("")
        f.addRow("", self.msg)

    def fill(self, s: dict) -> None:
        self.autolock.setValue(int(s.get("vault_autolock_min", 30)))
        self.bridge.call("vault_info", on_done=self._fill_vault)

    def values(self) -> dict:
        return {"vault_autolock_min": self.autolock.value()}

    def _fill_vault(self, info: dict) -> None:
        self.path.setText(info.get("path", ""))
        if info.get("quota"):
            self.size.setValue(max(1, round(info["quota"] / 1024 ** 3)))
        if info.get("unlocked"):
            self.msg.setText(tr("En uso: {value} de {value2}", value=fmt_size(info.get('used', 0)), value2=fmt_size(info['quota'])))
        else:
            self.msg.setText(tr("La bóveda está bloqueada.") if info.get("exists")
                             else tr("Aún no has creado la bóveda (página Mensajes o Bóveda)."))

    def _apply_size(self) -> None:
        self.bridge.call("vault_set_quota", self.size.value() * 1024, on_done=self._fill_vault,
                         on_error=lambda e: self.msg.setText(str(e)))

    def _change_passphrase(self) -> None:
        dlg = FormDialog(self, tr("Cambiar contraseña"), tr("Cambiar"))
        old = dlg.add(tr("Contraseña actual"), QLineEdit())
        new = dlg.add(tr("Contraseña nueva"), QLineEdit())
        rep = dlg.add(tr("Repite la contraseña nueva"), QLineEdit())
        for w in (old, new, rep):
            w.setEchoMode(QLineEdit.Password)
        if not dlg.exec():
            return
        if new.text() != rep.text():
            self.msg.setText(tr("Las contraseñas nuevas no coinciden."))
            return
        self.bridge.call("vault_change_passphrase", old.text(), new.text(),
                         on_done=lambda _r: self.msg.setText(tr("Contraseña cambiada.")),
                         on_error=lambda e: self.msg.setText(str(e)))


def send_files_to_chat(win, bridge, fids) -> None:
    """Desde la bóveda: elegir conversación y enviar los archivos (necesita Katphi Files)."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QListWidget, QListWidgetItem

    from katnet.ui.common import info

    if not bridge.has("files"):
        info(win, tr("Para enviar archivos instala el plugin Katphi Files."))
        return

    def pick(convs):
        dlg = FormDialog(win, tr("Enviar a"), tr("Enviar"))
        lst = QListWidget()
        for cv in convs:
            if cv.get("removed"):
                continue
            it = QListWidgetItem(cv.get("title", ""))
            it.setData(Qt.UserRole, cv["id"])
            lst.addItem(it)
        dlg.add(tr("Conversación"), lst)
        if dlg.exec() and lst.currentItem():
            cid = lst.currentItem().data(Qt.UserRole)
            for fid in fids:
                bridge.call("send_file", cid, fid, None, "")
            win.show_page("chat")
            gate = win.page("chat")
            if gate is not None:
                gate.inner.open_conv(cid)
    bridge.call("conversations", on_done=pick)
