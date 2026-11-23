"""
Página de Katphi Files: Recibidos · Transferencias · Enviados.

Sin Katphi Chat los archivos van y vienen de una carpeta del disco; con él
también se pueden enviar desde la bóveda y guardar en ella.
"""
from __future__ import annotations

from katnet._tr import tr
from pathlib import Path
from typing import Dict, List

from PySide6.QtCore import QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QComboBox, QFileDialog, QHBoxLayout,
                               QLineEdit, QListWidget, QListWidgetItem, QPlainTextEdit, QProgressBar,
                               QPushButton, QSpinBox, QStackedWidget, QVBoxLayout, QWidget)

from katnet.ui import icons
from katnet.ui.common import (EmptyState, FormDialog, IconButton, IconLabel, confirm, error, info,
                              label)
from katnet.ui.netpages import SettingsSection, muted
from katnet.ui.style import fmt_size, fmt_time, theme_colors

STATE_TEXT = {"queued": tr("En cola"), "downloading": tr("Descargando"), "paused": tr("En pausa"),
              "error": "Error", "serving": "Compartiendo"}
SENT_TEXT = {"sending": tr("Enviando"), "delivered": tr("Entregado"), "sent": tr("En su buzón"),
             "pending": tr("Pendiente: se reintentará"), "failed": tr("No se pudo entregar")}


def open_path(path: str) -> None:
    if path:
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))


class _Row(QWidget):
    """Fila con icono, título, barra de progreso opcional y botones."""

    def __init__(self, icon_name: str, parent=None):
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(14, 8, 14, 8)
        h.setSpacing(12)
        self.icon = IconLabel(icon_name, 22, "accent")
        h.addWidget(self.icon)
        v = QVBoxLayout()
        v.setSpacing(3)
        self.name = label("")
        self.meta = label("", "knMuted")
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        v.addWidget(self.name)
        v.addWidget(self.bar)
        v.addWidget(self.meta)
        h.addLayout(v, 1)
        self.actions = QHBoxLayout()
        self.actions.setSpacing(4)
        h.addLayout(self.actions)

    def button(self, icon_name: str, tip: str, cb) -> IconButton:
        b = IconButton(icon_name, tip, cb)
        self.actions.addWidget(b)
        return b


class TransferRow(_Row):
    def __init__(self, page: "FilesPage", t: dict, parent=None):
        super().__init__("download", parent)
        self.page = page
        self.toggle = self.button("pause", tr("Pausar"), self._toggle)
        self.open = self.button("external", tr("Abrir"), self._open)
        self.cancel = self.button("close", tr("Cancelar"), lambda: page.bridge.call("transfer_cancel", self.t["xfer"]))
        self.update_t(t)

    def update_t(self, t: dict) -> None:
        self.t = t
        out = t.get("direction") == "out"
        self.icon.set_icon_name("upload" if out else "download")
        self.name.setText(t.get("name", ""))
        state = t.get("state", "")
        if out:
            self.meta.setText(tr("Compartido {value} · {value2}/s", value=fmt_size(t.get('sent', 0)), value2=fmt_size(t.get('speed', 0))))
            for w in (self.bar, self.toggle, self.cancel, self.open):
                w.hide()
            return
        pct = t.get("progress", 0)
        if state == "done":
            where = tr("En tu bóveda") if t.get("target") == "vault" else tr("Guardado en ") + str(Path(t.get("path", "")).parent)
            parts = [where, fmt_size(t.get("size", 0))]
        else:
            parts = [STATE_TEXT.get(state, state), tr("{value:.0f} % de {value2}", value=pct * 100, value2=fmt_size(t.get('size', 0)))]
        if state == "downloading":
            parts.append(f"{fmt_size(t.get('speed', 0))}/s")
        if t.get("from_nick") or t.get("from"):
            parts.append(tr("de ") + (t.get("from_nick") or t["from"][:12]))
        if t.get("error"):
            parts.append(t["error"])
        self.meta.setText(" · ".join(parts))
        self.bar.setValue(int(pct * 1000))
        self.bar.setVisible(state != "done")
        self.toggle.setVisible(state in ("queued", "downloading", "paused", "error"))
        self.toggle.set_icon_name("pause" if state in ("queued", "downloading") else "play")
        self.toggle.setToolTip(tr("Pausar") if state in ("queued", "downloading") else tr("Reanudar"))
        self.cancel.setVisible(state != "done")
        self.open.setVisible(state == "done")

    def _toggle(self) -> None:
        method = "transfer_pause" if self.t.get("state") in ("queued", "downloading") else "transfer_resume"
        self.page.bridge.call(method, self.t["xfer"])

    def _open(self) -> None:
        self.page.bridge.call("open_received", self.t["xfer"], on_done=open_path,
                              on_error=lambda e: error(self.page, e))


class OfferRow(_Row):
    def __init__(self, page: "FilesPage", o: dict, parent=None):
        super().__init__("file", parent)
        self.page = page
        self.accept = self.button("download", tr("Guardar en la carpeta de descargas"), lambda: self._accept("folder"))
        self.to_vault = self.button("vault", tr("Guardar en la bóveda"), lambda: self._accept("vault"))
        self.decline = self.button("close", tr("Rechazar"), self._decline)
        self.more = self.button("more", tr("Más"), self._more)
        self.bar.hide()
        self.update_o(o)

    def update_o(self, o: dict) -> None:
        self.o = o
        c = theme_colors()
        self.icon.setPixmap(icons.pixmap(icons.file_icon_name(o.get("mime", ""), o["name"]), c["accent"], 22))
        self.name.setText(o["name"])
        who = o.get("nick") or o["from"][:12]
        parts = [fmt_size(o["size"]), tr("de ") + who, fmt_time(o["ts"])]
        t = o.get("transfer")
        if t:
            parts.append("descargado" if t["state"] == "done" else STATE_TEXT.get(t["state"], t["state"]))
        self.meta.setText(" · ".join(parts) + (f"\n«{o['note']}»" if o.get("note") else ""))
        new = o["state"] == "new"
        self.accept.setVisible(new)
        self.to_vault.setVisible(new and self.page.bridge.has("chat"))
        self.decline.setVisible(new)

    def _accept(self, target: str) -> None:
        self.page.bridge.call("accept_offer", self.o["id"], target, on_done=lambda _t: self.page.reload(),
                              on_error=lambda e: error(self.page, e))

    def _decline(self) -> None:
        self.page.bridge.call("decline_offer", self.o["id"], on_done=lambda _r: self.page.reload())

    def _more(self) -> None:
        from PySide6.QtWidgets import QMenu
        c = theme_colors()
        menu = QMenu(self)
        menu.addAction(icons.icon("copy", c["text_secondary"]), tr("Copiar el ID del remitente"),
                       lambda: _copy(self.o["from"]))
        menu.addAction(icons.icon("send", c["text_secondary"]), tr("Enviarle archivos…"),
                       lambda: self.page.send_dialog(self.o["from"]))
        menu.addAction(icons.icon("trash", c["text_secondary"]), tr("Quitar de la lista"), self._decline)
        menu.addAction(icons.icon("shield", c["text_secondary"]), tr("Bloquear al remitente"), self._block)
        menu.exec(self.more.mapToGlobal(self.more.rect().bottomLeft()))

    def _block(self) -> None:
        if confirm(self.page, tr("Bloquear"), tr("No volverás a recibir archivos de este usuario."), tr("Bloquear")):
            self.page.bridge.call("block_sender", self.o["from"], on_done=lambda _r: self.page.reload())


class SentRow(_Row):
    def __init__(self, page: "FilesPage", s: dict, parent=None):
        super().__init__("upload", parent)
        self.page = page
        self.bar.hide()
        self.cancel = self.button("close", tr("Dejar de compartir"), self._cancel)
        self.update_s(s)

    def update_s(self, s: dict) -> None:
        self.s = s
        self.name.setText(s["name"])
        parts = [fmt_size(s["size"]), tr("para ") + s["to"][:12] + "…", fmt_time(s["ts"]),
                 SENT_TEXT.get(s["state"], s["state"])]
        if s.get("served"):
            parts.append(f"servido {fmt_size(s['served'])}")
        self.meta.setText(" · ".join(parts))

    def _cancel(self) -> None:
        if confirm(self.page, tr("Dejar de compartir"), tr("El destinatario ya no podrá descargar este archivo."),
                   tr("Dejar de compartir")):
            self.page.bridge.call("cancel_sent", self.s["id"], on_done=lambda _r: self.page.reload())


def _copy(text: str) -> None:
    from PySide6.QtGui import QGuiApplication
    QGuiApplication.clipboard().setText(text)


class SendDialog(FormDialog):
    """Enviar archivos a otro usuario por su ID."""

    def __init__(self, page: "FilesPage", user_id: str = ""):
        super().__init__(page, tr("Enviar archivos"), tr("Enviar"))
        self.page = page
        self.bridge = page.bridge
        self.paths: List[str] = []
        self.fids: List[str] = []
        self.to = QComboBox()
        self.to.setEditable(True)
        self.to.lineEdit().setPlaceholderText(tr("ID de usuario (base32)"))
        self.to.setEditText(user_id)
        self.add(tr("Para"), self.to)
        self.files = QListWidget()
        self.files.setMinimumHeight(140)
        self.add(tr("Archivos"), self.files)
        row = QWidget()
        rh = QHBoxLayout(row)
        rh.setContentsMargins(0, 0, 0, 0)
        disk = QPushButton(tr("Añadir del disco…"))
        disk.clicked.connect(self._add_disk)
        rh.addWidget(disk)
        if self.bridge.has("chat"):
            vault = QPushButton(tr("Añadir de la bóveda…"))
            vault.clicked.connect(self._add_vault)
            rh.addWidget(vault)
        rh.addStretch()
        self.add("", row)
        self.note = QPlainTextEdit()
        self.note.setPlaceholderText(tr("Nota opcional (va cifrada con la oferta)"))
        self.note.setFixedHeight(60)
        self.add(tr("Nota"), self.note)
        self.add("", muted(tr("El destinatario recibe una oferta cifrada y decide si la descarga. "
                           "Tu equipo sirve el archivo mientras Katphi esté abierto.")))
        self.bridge.call("recent_peers", on_done=self._peers)
        if self.bridge.has("chat"):
            self.bridge.call("contacts", on_done=self._contacts, on_error=lambda e: None)

    def _peers(self, peers: List[dict]) -> None:
        for p in peers:
            self._add_choice(p["user_id"], p.get("nick", ""))

    def _contacts(self, contacts: List[dict]) -> None:
        for ct in contacts:
            if not ct.get("blocked"):
                self._add_choice(ct["user_id"], ct.get("alias") or ct.get("nick", ""))

    def _add_choice(self, uid: str, name: str) -> None:
        if self.to.findData(uid) >= 0:
            return
        text = self.to.currentText()
        self.to.addItem(f"{name}  ·  {uid[:12]}…" if name else uid, uid)
        self.to.setEditText(text)

    def _add_disk(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, tr("Archivos para enviar"))
        for p in paths:
            if p not in self.paths:
                self.paths.append(p)
                self.files.addItem(QListWidgetItem(icons.icon("file", theme_colors()["text_secondary"]),
                                                   Path(p).name))

    def _add_vault(self) -> None:
        dlg = FormDialog(self, tr("Elegir de la bóveda"), tr("Añadir"))
        lst = QListWidget()
        lst.setSelectionMode(QAbstractItemView.ExtendedSelection)
        lst.setMinimumHeight(300)
        dlg.add("", lst)

        def fill(files):
            for f in sorted(files, key=lambda f: f["name"].lower()):
                it = QListWidgetItem(f"{f['name']}   {fmt_size(f['size'])}   {f['folder']}")
                it.setData(Qt.UserRole, (f["id"], f["name"]))
                lst.addItem(it)
        self.bridge.call("vault_search", "", on_done=fill, on_error=lambda e: error(self, e))
        if dlg.exec():
            for it in lst.selectedItems():
                fid, name = it.data(Qt.UserRole)
                if fid not in self.fids:
                    self.fids.append(fid)
                    self.files.addItem(QListWidgetItem(icons.icon("vault", theme_colors()["text_secondary"]), name))

    def user_id(self) -> str:
        idx = self.to.findText(self.to.currentText())
        data = self.to.itemData(idx) if idx >= 0 else None
        return (data or self.to.currentText()).strip()

    def accept(self) -> None:
        if not self.user_id() or not (self.paths or self.fids):
            return
        super().accept()


class FilesPage(QWidget):
    TABS = (("in", "download", "Recibidos"), ("transfers", "transfer", tr("Transferencias")),
            ("out", "upload", tr("Enviados")))

    def __init__(self, bridge, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.rows: Dict[str, QListWidgetItem] = {}
        self.offer_rows: Dict[str, QListWidgetItem] = {}
        self.sent_rows: Dict[str, QListWidgetItem] = {}
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        header = QWidget()
        header.setObjectName("knHeader")
        hh = QHBoxLayout(header)
        hh.setContentsMargins(16, 10, 16, 10)
        hh.addWidget(label(tr("Archivos"), "knTitle"))
        hh.addSpacing(16)
        self.tabs = QButtonGroup(self)
        self.tab_buttons = {}
        for i, (key, icon_name, text) in enumerate(self.TABS):
            b = QPushButton(text)
            b.setCheckable(True)
            b.setFlat(True)
            b.setIcon(icons.icon(icon_name, theme_colors()["text_secondary"]))
            b.clicked.connect(lambda _c=False, i=i: self._tab(i))
            self.tabs.addButton(b, i)
            self.tab_buttons[key] = b
            hh.addWidget(b)
        hh.addStretch()
        self.where = label("", "knMuted")
        hh.addWidget(self.where)
        send = QPushButton(tr("Enviar archivos"))
        send.setProperty("role", "primary")
        send.setIcon(icons.icon("send", "#ffffff"))
        send.clicked.connect(lambda: self.send_dialog())
        hh.addWidget(send)
        v.addWidget(header)

        self.stack = QStackedWidget()
        v.addWidget(self.stack, 1)
        self.offers = self._list()
        self.list = self._list()
        self.sent = self._list()
        self.empties = [
            EmptyState("download", tr("Nada recibido"), tr("Las ofertas de archivos que te envíen aparecerán aquí. "
                       "Comparte tu ID de usuario (página Red) para que te encuentren.")),
            EmptyState("transfer", tr("Sin transferencias"), tr("Aquí ves las descargas en curso y lo que compartes.")),
            EmptyState("upload", tr("Nada enviado"), tr("Usa «Enviar archivos» para mandar algo a otro usuario.")),
        ]
        for lst, empty in zip((self.offers, self.list, self.sent), self.empties):
            box = QWidget()
            bv = QVBoxLayout(box)
            bv.setContentsMargins(0, 0, 0, 0)
            bv.addWidget(lst, 1)
            bv.addWidget(empty, 1)
            self.stack.addWidget(box)
        self.tabs.button(0).setChecked(True)
        bridge.net_event.connect(self._on_event)
        bridge.node_started.connect(self.reload)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)

    def _list(self) -> QListWidget:
        lst = QListWidget()
        lst.setObjectName("knList")
        lst.setFocusPolicy(Qt.NoFocus)
        return lst

    def _tab(self, i: int) -> None:
        self.stack.setCurrentIndex(i)
        self.reload()

    def show_tab(self, key: str) -> None:
        i = [k for k, _i, _t in self.TABS].index(key)
        self.tabs.button(i).setChecked(True)
        self._tab(i)

    def showEvent(self, e) -> None:
        self.reload()
        self.timer.start(2000)
        super().showEvent(e)

    def hideEvent(self, e) -> None:
        self.timer.stop()
        super().hideEvent(e)

    def _tick(self) -> None:
        if self.stack.currentIndex() == 1:
            self.bridge.call("transfers", on_done=self._fill)

    def reload(self) -> None:
        if not self.bridge.ready:
            return
        self.bridge.call("files_info", on_done=self._info)
        self.bridge.call("file_offers", on_done=self._fill_offers)
        self.bridge.call("transfers", on_done=self._fill)
        self.bridge.call("sent_files", on_done=self._fill_sent)

    def _info(self, inf: dict) -> None:
        self.where.setText((tr("Recibidos en tu bóveda o en ") if inf.get("chat") else tr("Recibidos en "))
                           + inf.get("downloads_dir", ""))

    def _on_event(self, event: str, data) -> None:
        if event in ("offer", "offers") and self.bridge.ready:
            self.bridge.call("file_offers", on_done=self._fill_offers)
        elif event in ("transfer", "transfers", "done") and self.isVisible():
            self.bridge.call("transfers", on_done=self._fill)
            if event == "done":
                self.bridge.call("file_offers", on_done=self._fill_offers)
        elif event == "sent" and self.isVisible():
            self.bridge.call("sent_files", on_done=self._fill_sent)

    def _sync(self, lst: QListWidget, rows: Dict[str, QListWidgetItem], items: List[dict], key, make, update,
              height: int, empty: QWidget) -> None:
        seen = set()
        for it in items:
            k = key(it)
            seen.add(k)
            item = rows.get(k)
            if item is None:
                item = QListWidgetItem()
                item.setSizeHint(QSize(10, height))
                lst.addItem(item)
                lst.setItemWidget(item, make(it))
                rows[k] = item
            else:
                update(lst.itemWidget(item), it)
        for k in [k for k in rows if k not in seen]:
            lst.takeItem(lst.row(rows.pop(k)))
        lst.setVisible(bool(rows))
        empty.setVisible(not rows)

    def _fill(self, transfers: List[dict]) -> None:
        ts = sorted(transfers, key=lambda t: (t.get("direction") == "out", -t.get("created", 0)))
        self._sync(self.list, self.rows, ts, lambda t: t.get("direction", "in") + t["xfer"],
                   lambda t: TransferRow(self, t), lambda w, t: w.update_t(t), 74, self.empties[1])

    def _fill_offers(self, offers: List[dict]) -> None:
        self._sync(self.offers, self.offer_rows, offers, lambda o: o["id"],
                   lambda o: OfferRow(self, o), lambda w, o: w.update_o(o), 78, self.empties[0])
        n = sum(1 for o in offers if o["state"] == "new")
        self.tab_buttons["in"].setText(tr("Recibidos ({n})", n=n) if n else tr("Recibidos"))

    def _fill_sent(self, sent: List[dict]) -> None:
        self._sync(self.sent, self.sent_rows, sent, lambda s: s["id"],
                   lambda s: SentRow(self, s), lambda w, s: w.update_s(s), 66, self.empties[2])

    def send_dialog(self, user_id: str = "") -> None:
        dlg = SendDialog(self, user_id)
        if not dlg.exec():
            return
        self.bridge.call("send_files", dlg.user_id(), dlg.paths, dlg.fids, dlg.note.toPlainText().strip(),
                         on_done=lambda _r: (self.show_tab("out"), info(self, tr("Oferta enviada."))),
                         on_error=lambda e: error(self, e))


class FilesSection(SettingsSection):
    def __init__(self, bridge, parent=None):
        super().__init__(bridge, tr("Archivos"), parent)
        row = QHBoxLayout()
        self.folder = QLineEdit()
        self.folder.setPlaceholderText(tr("Descargas/Katphi"))
        choose = QPushButton(tr("Elegir…"))
        choose.clicked.connect(self._choose)
        row.addWidget(self.folder, 1)
        row.addWidget(choose)
        self.form.addRow(tr("Carpeta de descargas"), row)
        self.autodl = QSpinBox()
        self.autodl.setRange(0, 4096)
        self.autodl.setSuffix(tr(" MB"))
        self.autodl.setSpecialValueText(tr("Nunca"))
        self.form.addRow(tr("Adjuntos del chat: descargar solos hasta"), self.autodl)
        self.form.addRow("", muted(tr("Los adjuntos de los chats se guardan cifrados en la bóveda (Katphi Chat). "
                                   "Las ofertas directas se guardan donde elijas al aceptarlas.")))

    def _choose(self) -> None:
        d = QFileDialog.getExistingDirectory(self, tr("Carpeta de descargas"), self.folder.text())
        if d:
            self.folder.setText(d)

    def fill(self, s: dict) -> None:
        self.folder.setText(s.get("files_dir", ""))
        self.autodl.setValue(int(s.get("auto_download_mb", 5)))

    def values(self) -> dict:
        return {"files_dir": self.folder.text().strip(), "auto_download_mb": self.autodl.value()}
