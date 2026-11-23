"""Bóveda: explorador de archivos cifrados."""
from __future__ import annotations

from katnet._tr import tr
from typing import List, Optional

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView, QLineEdit,
                               QListWidget, QListWidgetItem, QMenu, QProgressBar, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from katnet.ui import icons
from katnet.ui.common import EmptyState, FormDialog, IconButton, ask_text, confirm, error, label
from katnet.ui.style import fmt_size, fmt_time, theme_colors


class VaultPage(QWidget):
    def __init__(self, bridge, send_to_chat=None, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.send_to_chat = send_to_chat
        self.folder = "/"
        self.files: List[dict] = []
        self.setAcceptDrops(True)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        header = QWidget()
        header.setObjectName("knHeader")
        hh = QHBoxLayout(header)
        hh.setContentsMargins(14, 8, 10, 8)
        self.up_btn = IconButton("back", tr("Carpeta superior"), self._up)
        hh.addWidget(self.up_btn)
        self.crumbs = QHBoxLayout()
        self.crumbs.setSpacing(2)
        hh.addLayout(self.crumbs, 1)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Buscar en la bóveda"))
        self.search.setFixedWidth(220)
        self.search.textChanged.connect(self._search)
        hh.addWidget(self.search)
        hh.addWidget(IconButton("folder-plus", tr("Nueva carpeta"), self._mkdir))
        hh.addWidget(IconButton("upload", tr("Añadir archivos"), self._import, accent=True))
        v.addWidget(header)

        self.table = QTableWidget(0, 4)
        self.table.setObjectName("knTable")
        self.table.setHorizontalHeaderLabels([tr("Nombre"), tr("Tamaño"), tr("Modificado"), tr("Origen")])
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setIconSize(QSize(20, 20))
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.cellDoubleClicked.connect(self._activate)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        v.addWidget(self.table, 1)
        self.empty = EmptyState("vault", tr("Carpeta vacía"),
                                tr("Arrastra archivos aquí o pulsa «Añadir archivos». Se guardan cifrados: "
                                "en el disco no se ven nombres ni contenido."))
        v.addWidget(self.empty, 1)
        self.empty.hide()

        footer = QWidget()
        footer.setObjectName("knComposer")
        fh = QHBoxLayout(footer)
        fh.setContentsMargins(14, 8, 14, 8)
        self.usage_bar = QProgressBar()
        self.usage_bar.setTextVisible(False)
        self.usage_bar.setFixedWidth(200)
        self.usage_bar.setFixedHeight(6)
        self.usage = label("", "knMuted")
        self.status = label("", "knMuted")
        fh.addWidget(self.usage_bar)
        fh.addWidget(self.usage)
        fh.addStretch()
        fh.addWidget(self.status)
        v.addWidget(footer)
        bridge.net_event.connect(self._on_event)

    # ── Datos ────────────────────────────────────────────────────────────

    def reload(self) -> None:
        if self.search.text().strip():
            self._search(self.search.text())
        else:
            self.bridge.call("vault_list", self.folder, on_done=self._fill,
                             on_error=lambda e: self._go("/") if self.folder != "/" else None)
        self.bridge.call("vault_info", on_done=self._usage)

    def _on_event(self, event: str, data) -> None:
        if event == "vault" and data.get("unlocked") and self.isVisible():
            self.reload()

    def _usage(self, info: dict) -> None:
        used, quota = info.get("used", 0), info.get("quota", 0) or 1
        self.usage_bar.setRange(0, 1000)
        self.usage_bar.setValue(int(min(1.0, used / quota) * 1000))
        self.usage.setText(tr("{value} de {value2} · {value3} archivos", value=fmt_size(used), value2=fmt_size(quota), value3=info.get('files', 0)))

    def _go(self, folder: str) -> None:
        self.folder = folder or "/"
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self.reload()

    def _up(self) -> None:
        if self.folder != "/":
            self._go(self.folder.rsplit("/", 1)[0] or "/")

    def _render_crumbs(self) -> None:
        while self.crumbs.count():
            w = self.crumbs.takeAt(0).widget()
            if w:
                w.deleteLater()
        parts = [p for p in self.folder.split("/") if p]
        path = ""
        btn = QPushButton(tr("Bóveda"))
        btn.setFlat(True)
        btn.clicked.connect(lambda: self._go("/"))
        self.crumbs.addWidget(btn)
        for p in parts:
            path += "/" + p
            self.crumbs.addWidget(label("/", "knMuted"))
            b = QPushButton(p)
            b.setFlat(True)
            b.clicked.connect(lambda _c=False, target=path: self._go(target))
            self.crumbs.addWidget(b)
        self.crumbs.addStretch()
        self.up_btn.setEnabled(self.folder != "/")

    def _fill(self, listing: dict) -> None:
        self.folder = listing["folder"]
        self._render_crumbs()
        self._render([{"folder_name": f} for f in listing["folders"]] + listing["files"])

    def _search(self, text: str) -> None:
        if not text.strip():
            self.reload()
            return
        self.bridge.call("vault_search", text, on_done=lambda files: self._render(files, search=True))

    def _render(self, entries: List[dict], search: bool = False) -> None:
        c = theme_colors()
        self.files = entries
        self.table.setRowCount(len(entries))
        for r, e in enumerate(entries):
            if "folder_name" in e:
                name = QTableWidgetItem(icons.icon("folder", c["accent"], 20), e["folder_name"])
                cells = [name, QTableWidgetItem(""), QTableWidgetItem(""), QTableWidgetItem("")]
            else:
                shown = e["name"] if not search else f"{e['name']}   ({e['folder']})"
                name = QTableWidgetItem(icons.icon(icons.file_icon_name(e["mime"], e["name"]),
                                                   c["text_secondary"], 20), shown)
                src = e.get("source") or {}
                origin = (tr("de ") + src["nick"]) if src.get("nick") else (tr("recibido") if src else "")
                cells = [name, QTableWidgetItem(fmt_size(e["size"])),
                         QTableWidgetItem(fmt_time(e["modified"] * 1000, full=True)),
                         QTableWidgetItem(origin)]
            for col, it in enumerate(cells):
                it.setData(Qt.UserRole, r)
                self.table.setItem(r, col, it)
        self.table.setVisible(bool(entries))
        self.empty.setVisible(not entries)

    def _selected(self) -> List[dict]:
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        return [self.files[r] for r in rows if r < len(self.files)]

    # ── Acciones ─────────────────────────────────────────────────────────

    def _activate(self, row: int, _col: int) -> None:
        e = self.files[row]
        if "folder_name" in e:
            self._go(self.folder.rstrip("/") + "/" + e["folder_name"])
        else:
            self._open(e)

    def _open(self, e: dict) -> None:
        self.status.setText(tr("Descifrando {value}…", value=e['name']))
        self.bridge.call("vault_open", e["id"], on_done=lambda p: (
            self.status.setText(tr("Abierto. La copia descifrada se borra al bloquear la bóveda.")),
            QDesktopServices.openUrl(QUrl.fromLocalFile(p))), on_error=lambda err: error(self, err))

    def _import(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, tr("Añadir a la bóveda"))
        if paths:
            self._do_import(paths)

    def _do_import(self, paths: List[str]) -> None:
        self.status.setText(tr("Cifrando {count} archivo(s)…", count=len(paths)))
        self.bridge.call("vault_import", paths, self.folder,
                         on_done=lambda _r: (self.status.setText(tr("Añadido a la bóveda.")), self.reload()),
                         on_error=lambda e: (self.status.setText(""), error(self, e)))

    def _mkdir(self) -> None:
        name = ask_text(self, tr("Nueva carpeta"), tr("Nombre de la carpeta"))
        if name:
            self.bridge.call("vault_mkdir", self.folder.rstrip("/") + "/" + name.replace("/", "_"),
                             on_done=lambda _r: self.reload(), on_error=lambda e: error(self, e))

    def _menu(self, pos) -> None:
        sel = self._selected()
        if not sel:
            return
        c = theme_colors()
        ic = lambda n: icons.icon(n, c["text_secondary"])
        menu = QMenu(self)
        files = [e for e in sel if "folder_name" not in e]
        folders = [e for e in sel if "folder_name" in e]
        if len(sel) == 1 and files:
            e = files[0]
            menu.addAction(ic("external"), tr("Abrir"), lambda: self._open(e))
            menu.addAction(ic("download"), tr("Guardar una copia en el disco…"), lambda: self._export(e))
            menu.addAction(ic("edit"), tr("Cambiar nombre"), lambda: self._rename(e))
        if files and self.send_to_chat:
            menu.addAction(ic("send"), tr("Enviar a una conversación…"),
                           lambda: self.send_to_chat([f["id"] for f in files]))
        if files:
            menu.addAction(ic("folder"), tr("Mover a…"), lambda: self._move(files))
        if len(sel) == 1 and folders:
            menu.addAction(ic("edit"), tr("Cambiar nombre"), lambda: self._rename_folder(folders[0]))
        menu.addSeparator()
        menu.addAction(ic("trash"), tr("Borrar"), lambda: self._delete(files, folders))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _export(self, e: dict) -> None:
        path, _ = QFileDialog.getSaveFileName(self, tr("Guardar una copia descifrada"), e["name"])
        if path:
            self.bridge.call("vault_export", e["id"], path,
                             on_done=lambda p: self.status.setText(tr("Guardado en {p}", p=p)),
                             on_error=lambda err: error(self, err))

    def _rename(self, e: dict) -> None:
        name = ask_text(self, tr("Cambiar nombre"), tr("Nuevo nombre"), e["name"])
        if name:
            self.bridge.call("vault_rename", e["id"], name, on_done=lambda _r: self.reload(),
                             on_error=lambda err: error(self, err))

    def _rename_folder(self, e: dict) -> None:
        name = ask_text(self, tr("Cambiar nombre"), tr("Nuevo nombre"), e["folder_name"])
        if name:
            path = self.folder.rstrip("/") + "/" + e["folder_name"]
            self.bridge.call("vault_rename_folder", path, name, on_done=lambda _r: self.reload(),
                             on_error=lambda err: error(self, err))

    def _move(self, files: List[dict]) -> None:
        self.bridge.call("vault_folders", on_done=lambda folders: self._move_dialog(files, folders))

    def _move_dialog(self, files: List[dict], folders: List[str]) -> None:
        dlg = FormDialog(self, tr("Mover a"), tr("Mover"))
        lst = QListWidget()
        c = theme_colors()
        for f in folders:
            it = QListWidgetItem(icons.icon("folder", c["accent"]), tr("Bóveda") + (f if f != "/" else ""))
            it.setData(Qt.UserRole, f)
            lst.addItem(it)
        dlg.add(tr("Carpeta de destino"), lst)
        new = QLineEdit()
        new.setPlaceholderText(tr("o escribe una carpeta nueva, p. ej. /Fotos/2026"))
        dlg.add("", new)
        if dlg.exec():
            target = new.text().strip() or (lst.currentItem().data(Qt.UserRole) if lst.currentItem() else None)
            if target:
                self.bridge.call("vault_move", [f["id"] for f in files], target,
                                 on_done=lambda _r: self.reload(), on_error=lambda err: error(self, err))

    def _delete(self, files: List[dict], folders: List[dict]) -> None:
        n = len(files) + len(folders)
        text = tr("Se borrarán de la bóveda") + (tr(" (las carpetas, con todo su contenido)") if folders else "") + "."
        if not confirm(self, tr("Borrar {n} elemento(s)", n=n), text, tr("Borrar")):
            return
        if files:
            self.bridge.call("vault_delete", [f["id"] for f in files], on_done=lambda _r: self.reload())
        for f in folders:
            self.bridge.call("vault_rmdir", self.folder.rstrip("/") + "/" + f["folder_name"],
                             on_done=lambda _r: self.reload())

    # ── Arrastrar y soltar ───────────────────────────────────────────────

    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e) -> None:
        paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if paths:
            self._do_import(paths)
