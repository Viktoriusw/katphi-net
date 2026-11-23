"""Mensajería: lista de conversaciones, chat, grupos, contactos y perfil."""
from __future__ import annotations

from katnet._tr import tr
from typing import Dict, List, Optional

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication, QKeyEvent
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QFileDialog, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu,
                               QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QSplitter,
                               QStackedWidget, QVBoxLayout, QWidget)

from katnet.ui import icons
from katnet.ui.common import (Avatar, EmptyState, FormDialog, IconButton, IconLabel, ask_text, confirm,
                     error, info, label)
from katnet.ui.style import fmt_size, fmt_time, theme_colors

STATUS_ICON = {"sending": "clock", "pending": "clock", "sent": "check", "delivered": "check-double",
               "read": "check-double"}
STATUS_TEXT = {"sending": tr("Enviando"), "pending": tr("Pendiente: se enviará cuando sea posible"),
               "sent": tr("Enviado (en el buzón del destinatario)"), "delivered": tr("Entregado"), "read": tr("Leído")}


def conv_icon(conv: dict) -> str:
    kind = conv.get("kind")
    return "megaphone" if kind == "channel" else ("users" if kind == "group" else "")


# ── Lista de conversaciones ──────────────────────────────────────────────────

class ConversationItem(QWidget):
    def __init__(self, conv: dict, parent=None):
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(10, 8, 10, 8)
        h.setSpacing(10)
        self.avatar = Avatar(size=42)
        h.addWidget(self.avatar)
        v = QVBoxLayout()
        v.setSpacing(2)
        top = QHBoxLayout()
        self.title = label("", "knTitle")
        self.title.setStyleSheet("font-size: 14px;")
        self.time = label("", "knMuted")
        top.addWidget(self.title, 1)
        top.addWidget(self.time)
        bottom = QHBoxLayout()
        self.last = label("", "knMuted")
        self.badge = label("", "knBadge")
        self.badge.setFixedHeight(18)
        self.badge.setMinimumWidth(18)
        self.badge.setAlignment(Qt.AlignCenter)
        bottom.addWidget(self.last, 1)
        bottom.addWidget(self.badge)
        v.addLayout(top)
        v.addLayout(bottom)
        h.addLayout(v, 1)
        self.update_conv(conv)

    def update_conv(self, conv: dict) -> None:
        self.conv = conv
        title = conv.get("title") or tr("Conversación")
        self.avatar.set(title, conv.get("user_id") or conv["id"], conv_icon(conv))
        self.avatar.online = bool(conv.get("online"))
        self.avatar.update()
        self.title.setText(title)
        self.time.setText(fmt_time(conv.get("last_ts")))
        last = conv.get("last", "")
        if conv.get("request"):
            last = tr("Solicitud de mensaje")
        elif conv.get("removed"):
            last = tr("Ya no participas")
        metrics = self.last.fontMetrics()
        self.last.setText(metrics.elidedText(last.replace("\n", " "), Qt.ElideRight, 230))
        unread = int(conv.get("unread") or 0)
        self.badge.setVisible(unread > 0)
        self.badge.setText(str(unread) if unread < 100 else "99+")


# ── Mensajes ─────────────────────────────────────────────────────────────────

class FileCard(QFrame):
    action = Signal(str)        # download | open | save

    def __init__(self, f: dict, outgoing: bool, parent=None):
        super().__init__(parent)
        self.setObjectName("knFileCard")
        self.f = f
        self.outgoing = outgoing
        h = QHBoxLayout(self)
        h.setContentsMargins(10, 8, 10, 8)
        h.setSpacing(10)
        self.icon = IconLabel(icons.file_icon_name(f.get("mime", ""), f.get("name", "")), 26, "accent")
        h.addWidget(self.icon)
        v = QVBoxLayout()
        v.setSpacing(2)
        self.name = label(f.get("name", "archivo"))
        self.name.setWordWrap(True)
        self.meta = label(fmt_size(f.get("size", 0)), "knMuted")
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        self.progress.hide()
        v.addWidget(self.name)
        v.addWidget(self.meta)
        v.addWidget(self.progress)
        h.addLayout(v, 1)
        self.button = IconButton("download", tr("Descargar a la bóveda"), lambda: self.action.emit(self._next))
        h.addWidget(self.button)
        self._next = "download"
        self.set_state()

    def set_state(self, transfer: Optional[dict] = None) -> None:
        size = fmt_size(self.f.get("size", 0))
        if self.outgoing:
            self.meta.setText(tr("{size} · enviado", size=size))
            self.button.set_icon_name("external")
            self.button.setToolTip(tr("Abrir"))
            self._next = "open_sent"
            self.button.setVisible(bool(self.f.get("vault_id")))
            self.progress.hide()
            return
        if self.f.get("vault_id"):
            self.meta.setText(tr("{size} · en tu bóveda", size=size))
            self.button.set_icon_name("external")
            self.button.setToolTip(tr("Abrir"))
            self._next = "open"
            self.progress.hide()
        elif transfer and transfer.get("state") in ("queued", "downloading"):
            pct = transfer.get("progress", 0)
            self.meta.setText(tr("{size} · descargando {value:.0f} % · {value2}/s", size=size, value=pct * 100, value2=fmt_size(transfer.get('speed', 0))))
            self.progress.show()
            self.progress.setValue(int(pct * 1000))
            self.button.set_icon_name("pause")
            self.button.setToolTip(tr("Pausar"))
            self._next = "pause"
        elif transfer and transfer.get("state") in ("paused", "error"):
            msg = transfer.get("error") or tr("en pausa")
            self.meta.setText(f"{size} · {msg}")
            self.progress.setVisible(transfer.get("progress", 0) > 0)
            self.progress.setValue(int(transfer.get("progress", 0) * 1000))
            self.button.set_icon_name("refresh")
            self.button.setToolTip(tr("Reanudar"))
            self._next = "resume"
        else:
            self.meta.setText(size)
            self.button.set_icon_name("download")
            self.button.setToolTip(tr("Descargar a la bóveda"))
            self._next = "download"
            self.progress.hide()


def _fit_label(lbl: QLabel, max_width: int) -> int:
    """Ancho y alto exactos para un texto con salto de línea: lo justo para
    el texto, sin pasar de ``max_width``. Devuelve el ancho usado."""
    fm = lbl.fontMetrics()
    natural = max((fm.horizontalAdvance(line) for line in (lbl.text() or " ").split("\n")), default=10)
    width = max(10, min(max_width, natural + 4))
    lbl.setFixedWidth(width)
    lbl.setFixedHeight(lbl.heightForWidth(width))
    return width


class MessageWidget(QWidget):
    file_action = Signal(dict, str)
    reply_clicked = Signal(str)

    def __init__(self, msg: dict, group: bool, quoted: Optional[dict], parent=None):
        super().__init__(parent)
        self.msg = msg
        self.file_card: Optional[FileCard] = None
        self.wraps: List[QLabel] = []       # etiquetas que se ajustan al ancho
        outer = QHBoxLayout(self)
        outer.setContentsMargins(14, 3, 14, 3)
        c = theme_colors()
        if msg.get("system"):
            lbl = label(msg.get("text", ""), "knSystem", wrap=True)
            lbl.setAlignment(Qt.AlignCenter)
            outer.addWidget(lbl)
            self.bubble = None
            return
        out = bool(msg.get("out"))
        self.bubble = QFrame()
        self.bubble.setObjectName("knBubbleOut" if out else "knBubbleIn")
        v = QVBoxLayout(self.bubble)
        v.setContentsMargins(11, 7, 11, 6)
        v.setSpacing(4)
        if group and not out:
            name = label(msg.get("nick") or msg.get("from", "")[:8])
            name.setStyleSheet(f"QWidget {{ color: {c['accent']}; font-weight: 600; font-size: 12px; }}")
            v.addWidget(name)
        if msg.get("deleted"):
            t = label(tr("Mensaje eliminado"), "knMuted")
            t.setStyleSheet("font-style: italic;")
            v.addWidget(t)
        else:
            if quoted is not None:
                q = QFrame()
                q.setObjectName("knQuote")
                qv = QVBoxLayout(q)
                qv.setContentsMargins(8, 2, 4, 2)
                qv.setSpacing(0)
                who = label(quoted.get("nick") or (tr("Tú") if quoted.get("out") else ""))
                who.setStyleSheet(f"QWidget {{ color: {c['accent']}; font-size: 12px; font-weight: 600; }}")
                qt = label((quoted.get("text") or (quoted.get("file") or {}).get("name") or "")[:140], "knMuted")
                qt.setWordWrap(True)
                self.wraps.append(qt)
                qv.addWidget(who)
                qv.addWidget(qt)
                q.setCursor(Qt.PointingHandCursor)
                q.mousePressEvent = lambda _e, mid=quoted.get("id"): self.reply_clicked.emit(mid)
                v.addWidget(q)
            if msg.get("file"):
                self.file_card = FileCard(msg["file"], out)
                self.file_card.action.connect(lambda a: self.file_action.emit(self.msg, a))
                v.addWidget(self.file_card)
            if msg.get("text"):
                self.text = QLabel(msg["text"])
                self.text.setTextFormat(Qt.PlainText)
                self.text.setWordWrap(True)
                self.text.setTextInteractionFlags(Qt.TextSelectableByMouse)
                self.wraps.append(self.text)
                v.addWidget(self.text)
        foot = QHBoxLayout()
        foot.setSpacing(4)
        foot.addStretch()
        meta = fmt_time(msg.get("ts")) + ("  editado" if msg.get("edited") else "")
        t = label(meta, "knMuted")
        t.setStyleSheet("font-size: 11px;")
        t.setToolTip(fmt_time(msg.get("ts"), full=True))
        foot.addWidget(t)
        if out:
            st = msg.get("status", "sending")
            ic = IconLabel(STATUS_ICON.get(st, "clock"), 14,
                           "accent" if st == "read" else "text_secondary")
            ic.setToolTip(STATUS_TEXT.get(st, st))
            foot.addWidget(ic)
        v.addLayout(foot)
        if out:
            outer.addStretch()
            outer.addWidget(self.bubble)
        else:
            outer.addWidget(self.bubble)
            outer.addStretch()

    def fit(self, width: int) -> int:
        """Ajusta la burbuja al ancho disponible y devuelve la altura de la fila."""
        if self.bubble is None:
            lbl = self.findChild(QLabel)
            if lbl is None:
                return 24
            w = max(100, width - 28)
            lbl.setFixedWidth(w)
            h = max(lbl.heightForWidth(w), lbl.fontMetrics().lineSpacing() + 4)
            lbl.setFixedHeight(h)
            return h + 10
        inner = max(200, int(width * 0.68)) - 22
        used = 120
        for lbl in self.wraps:
            used = max(used, _fit_label(lbl, inner))
        if self.file_card is not None:
            self.file_card.setFixedWidth(min(inner, 340))
            name = self.file_card.name
            name.setFixedWidth(min(inner, 340) - 90)
            name.setFixedHeight(name.heightForWidth(min(inner, 340) - 90))
            used = max(used, min(inner, 340))
        self.bubble.setFixedWidth(used + 22)
        bl = self.bubble.layout()
        bl.invalidate()
        bl.activate()
        h = bl.sizeHint().height()
        self.bubble.setFixedHeight(h)
        return h + 6


class Composer(QPlainTextEdit):
    send = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("knInput")
        self.setPlaceholderText(tr("Escribe un mensaje"))
        self.setTabChangesFocus(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.textChanged.connect(self._grow)
        self._grow()

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if e.key() in (Qt.Key_Return, Qt.Key_Enter) and not (e.modifiers() & Qt.ShiftModifier):
            self.send.emit()
            return
        super().keyPressEvent(e)

    def _grow(self) -> None:
        lines = max(1, min(6, int(self.document().size().height())))
        fm = self.fontMetrics()
        self.setFixedHeight(fm.lineSpacing() * lines + 18)


class ChatView(QWidget):
    back = Signal()

    def __init__(self, page: "MessagesPage", parent=None):
        super().__init__(parent)
        self.page = page
        self.bridge = page.bridge
        self.conv: Optional[dict] = None
        self.items: Dict[str, QListWidgetItem] = {}
        self.msgs: Dict[str, dict] = {}
        self.reply_to: Optional[dict] = None
        self.editing: Optional[dict] = None
        self._loading = False
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        header = QWidget()
        header.setObjectName("knHeader")
        hh = QHBoxLayout(header)
        hh.setContentsMargins(12, 8, 8, 8)
        self.avatar = Avatar(size=36)
        hh.addWidget(self.avatar)
        tv = QVBoxLayout()
        tv.setSpacing(0)
        self.title = label("", "knTitle")
        self.subtitle = label("", "knMuted")
        tv.addWidget(self.title)
        tv.addWidget(self.subtitle)
        hh.addLayout(tv, 1)
        self.info_btn = IconButton("info", tr("Información"), self._info)
        self.more_btn = IconButton("more", tr("Más opciones"), self._more)
        hh.addWidget(self.info_btn)
        hh.addWidget(self.more_btn)
        v.addWidget(header)

        self.banner = QFrame()
        self.banner.setObjectName("knHeader")
        bh = QHBoxLayout(self.banner)
        bh.setContentsMargins(14, 8, 14, 8)
        self.banner_text = label("", wrap=True)
        bh.addWidget(self.banner_text, 1)
        accept = QPushButton(tr("Aceptar"))
        accept.setProperty("role", "primary")
        accept.clicked.connect(self._accept)
        block = QPushButton(tr("Bloquear"))
        block.clicked.connect(self._block)
        bh.addWidget(accept)
        bh.addWidget(block)
        v.addWidget(self.banner)

        self.list = QListWidget()
        self.list.setObjectName("knChat")
        self.list.setSelectionMode(QAbstractItemView.NoSelection)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list.setFocusPolicy(Qt.NoFocus)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu)
        self.list.verticalScrollBar().valueChanged.connect(self._scrolled)
        self.list.viewport().installEventFilter(self)
        v.addWidget(self.list, 1)

        self.reply_bar = QFrame()
        self.reply_bar.setObjectName("knComposer")
        rb = QHBoxLayout(self.reply_bar)
        rb.setContentsMargins(14, 6, 8, 6)
        self.reply_icon = IconLabel("reply", 16, "accent")
        rb.addWidget(self.reply_icon)
        self.reply_text = label("", "knMuted")
        rb.addWidget(self.reply_text, 1)
        rb.addWidget(IconButton("close", tr("Cancelar"), self._cancel_reply))
        self.reply_bar.hide()
        v.addWidget(self.reply_bar)

        self.composer_box = QWidget()
        self.composer_box.setObjectName("knComposer")
        cb = QHBoxLayout(self.composer_box)
        cb.setContentsMargins(10, 8, 10, 8)
        cb.setSpacing(6)
        self.attach_btn = IconButton("attach", tr("Adjuntar archivo"), self._attach, size=20)
        self.input = Composer()
        self.input.send.connect(self._send)
        self.send_btn = IconButton("send", tr("Enviar"), self._send, size=20, accent=True)
        cb.addWidget(self.attach_btn, 0, Qt.AlignBottom)
        # Adjuntar necesita el plugin Katphi Files
        self.attach_btn.setVisible(self.bridge.has("files"))
        self.bridge.features_changed.connect(lambda f: self.attach_btn.setVisible("files" in f))
        cb.addWidget(self.input, 1)
        cb.addWidget(self.send_btn, 0, Qt.AlignBottom)
        v.addWidget(self.composer_box)
        self.readonly = label("", "knMuted")
        self.readonly.setAlignment(Qt.AlignCenter)
        self.readonly.setObjectName("knMuted")
        self.readonly.setContentsMargins(0, 12, 0, 12)
        v.addWidget(self.readonly)

    # ── Carga ────────────────────────────────────────────────────────────

    def open(self, conv: dict) -> None:
        self.conv = conv
        self.items.clear()
        self.msgs.clear()
        self.list.clear()
        self._cancel_reply()
        self.update_header(conv)
        cid = conv["id"]
        self.bridge.call("messages", cid, 80, on_done=lambda msgs: self._loaded(msgs, cid))
        if conv.get("unread"):
            self.bridge.call("mark_read", conv["id"])
        self.input.setFocus()

    def update_header(self, conv: dict) -> None:
        self.conv = conv
        title = conv.get("title") or ""
        self.avatar.set(title, conv.get("user_id") or conv["id"], conv_icon(conv))
        self.avatar.online = bool(conv.get("online"))
        self.avatar.update()
        self.title.setText(title)
        if conv["kind"] == "dm":
            sub = tr("en línea") if conv.get("online") else "ID " + (conv.get("user_id") or "")[:16] + "…"
        else:
            n = conv.get("members", 0)
            sub = (tr("Canal") if conv["kind"] == "channel" else tr("Grupo")) + tr(" · {n} miembros", n=n)
        self.subtitle.setText(sub)
        self.banner.setVisible(bool(conv.get("request")))
        self.banner_text.setText(
            tr("{title} no está en tus contactos. ¿Aceptas sus mensajes?", title=title) if conv["kind"] == "dm"
            else tr("Te han añadido a este grupo. ¿Quieres quedarte?"))
        can_post = not conv.get("removed") and not (
            conv["kind"] == "channel" and conv.get("role") not in ("owner", "admin"))
        self.composer_box.setVisible(can_post)
        self.readonly.setVisible(not can_post)
        self.readonly.setText(tr("Ya no participas en esta conversación.") if conv.get("removed")
                              else tr("Solo los administradores pueden publicar en este canal."))
        self.info_btn.setVisible(conv["kind"] != "dm" and not conv.get("removed"))

    def _loaded(self, msgs: List[dict], conv_id: Optional[str] = None) -> None:
        # Respuesta de otra conversación (se cambió de chat antes de que llegara)
        if conv_id is not None and (not self.conv or self.conv["id"] != conv_id):
            return
        for m in msgs:
            # Un mensaje en directo (add_message) puede haber llegado entre
            # open() y esta respuesta: no se duplica, y el historial se coloca
            # en su sitio por fecha.
            if m["id"] in self.items:
                continue
            self.msgs[m["id"]] = m
            self._insert(self._row_for(m), m)
        QTimer.singleShot(0, self.list.scrollToBottom)

    def _row_for(self, m: dict) -> int:
        """Fila donde va m para mantener el orden por fecha."""
        ts = m.get("ts", 0)
        for row in range(self.list.count()):
            other = self.msgs.get(self.list.item(row).data(Qt.UserRole))
            if other is not None and other.get("ts", 0) > ts:
                return row
        return self.list.count()

    def _scrolled(self, value: int) -> None:
        if value == 0 and not self._loading and self.conv and self.list.count() >= 80:
            first = next((self.msgs[self.list.item(i).data(Qt.UserRole)] for i in range(self.list.count())
                          if self.list.item(i).data(Qt.UserRole) in self.msgs), None)
            if first:
                self._loading = True
                cid = self.conv["id"]
                self.bridge.call("messages", cid, 80, first["ts"],
                                 on_done=lambda msgs: self._older(msgs, cid))

    def _older(self, msgs: List[dict], conv_id: Optional[str] = None) -> None:
        self._loading = False
        if conv_id is not None and (not self.conv or self.conv["id"] != conv_id):
            return
        bar = self.list.verticalScrollBar()
        old_max = bar.maximum()
        for i, m in enumerate(msgs):
            if m["id"] in self.items:
                continue
            self.msgs[m["id"]] = m
            self._insert(i, m)
        QTimer.singleShot(0, lambda: bar.setValue(bar.maximum() - old_max))

    def _make_widget(self, m: dict) -> MessageWidget:
        quoted = self.msgs.get(m.get("reply")) if m.get("reply") else None
        w = MessageWidget(m, self.conv["kind"] != "dm", quoted)
        w.file_action.connect(self.page.file_action)
        w.reply_clicked.connect(self._goto)
        if w.file_card is not None:
            t = self.page.transfers_by_msg.get(m["id"])
            w.file_card.set_state(t)
        return w

    def _insert(self, row: int, m: dict) -> None:
        item = QListWidgetItem()
        item.setData(Qt.UserRole, m["id"])
        self.list.insertItem(row, item)
        w = self._make_widget(m)
        self.list.setItemWidget(item, w)
        item.setSizeHint(QSize(10, w.fit(self.list.viewport().width())))
        self.items[m["id"]] = item

    def _append(self, m: dict, scroll: bool = True) -> None:
        bar = self.list.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 40
        self._insert(self.list.count(), m)
        if scroll and (at_bottom or m.get("out")):
            QTimer.singleShot(0, self.list.scrollToBottom)

    def add_message(self, m: dict) -> None:
        if m["id"] in self.items:
            return self.update_message(m)
        self.msgs[m["id"]] = m
        self._append(m)
        if not m.get("out") and self.isVisible() and self.window().isActiveWindow():
            self.bridge.call("mark_read", self.conv["id"])

    def update_message(self, m: dict) -> None:
        self.msgs[m["id"]] = m
        item = self.items.get(m["id"])
        if item is None:
            return
        w = self._make_widget(m)
        self.list.setItemWidget(item, w)
        item.setSizeHint(QSize(10, w.fit(self.list.viewport().width())))

    def update_transfer(self, msg_id: str, t: dict) -> None:
        item = self.items.get(msg_id)
        if item is None:
            return
        w = self.list.itemWidget(item)
        if isinstance(w, MessageWidget) and w.file_card is not None:
            w.file_card.set_state(t)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.list.viewport() and event.type() == QEvent.Resize:
            width = self.list.viewport().width()
            for i in range(self.list.count()):
                item = self.list.item(i)
                w = self.list.itemWidget(item)
                if isinstance(w, MessageWidget):
                    item.setSizeHint(QSize(10, w.fit(width)))
        return False

    def _goto(self, mid: str) -> None:
        item = self.items.get(mid)
        if item is not None:
            self.list.scrollToItem(item, QAbstractItemView.PositionAtCenter)

    # ── Acciones ─────────────────────────────────────────────────────────

    def _send(self) -> None:
        text = self.input.toPlainText().strip()
        if not text or not self.conv:
            return
        self.input.clear()
        if self.editing:
            m = self.editing
            self._cancel_reply()
            self.bridge.call("edit_message", self.conv["id"], m["id"], text, on_error=self._err)
            return
        reply = self.reply_to["id"] if self.reply_to else None
        self._cancel_reply()
        self.bridge.call("send_message", self.conv["id"], text, reply, on_error=self._err)

    def _err(self, e) -> None:
        error(self, e)

    def _attach(self) -> None:
        menu = QMenu(self)
        c = theme_colors()
        menu.addAction(icons.icon("vault", c["text_secondary"]), tr("Desde la bóveda"), self._attach_vault)
        menu.addAction(icons.icon("folder", c["text_secondary"]), tr("Desde el disco"), self._attach_disk)
        menu.exec(self.attach_btn.mapToGlobal(self.attach_btn.rect().topLeft()))

    def _attach_disk(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, tr("Enviar archivos"))
        for p in paths:
            self.bridge.call("send_file", self.conv["id"], None, p, "", on_error=self._err)

    def _attach_vault(self) -> None:
        dlg = VaultPicker(self, self.bridge)
        if dlg.exec() and dlg.selected:
            for fid in dlg.selected:
                self.bridge.call("send_file", self.conv["id"], fid, None, "", on_error=self._err)

    def _set_reply(self, m: dict, editing: bool = False) -> None:
        self.reply_to = None if editing else m
        self.editing = m if editing else None
        self.reply_icon.set_icon_name("edit" if editing else "reply", "accent")
        who = tr("Editar mensaje") if editing else (tr("Responder a ") + (m.get("nick") or "ti"))
        snippet = (m.get("text") or (m.get("file") or {}).get("name") or "")[:80]
        self.reply_text.setText(f"{who}: {snippet}")
        self.reply_bar.show()
        if editing:
            self.input.setPlainText(m.get("text", ""))
        self.input.setFocus()

    def _cancel_reply(self) -> None:
        if self.editing:
            self.input.clear()
        self.reply_to = None
        self.editing = None
        self.reply_bar.hide()

    def _menu(self, pos) -> None:
        item = self.list.itemAt(pos)
        if item is None:
            return
        m = self.msgs.get(item.data(Qt.UserRole))
        if not m or m.get("system") or m.get("deleted"):
            return
        c = theme_colors()
        ic = lambda n: icons.icon(n, c["text_secondary"])
        menu = QMenu(self)
        if self.composer_box.isVisible():
            menu.addAction(ic("reply"), tr("Responder"), lambda: self._set_reply(m))
        if m.get("text"):
            menu.addAction(ic("copy"), tr("Copiar texto"),
                           lambda: QGuiApplication.clipboard().setText(m["text"]))
        if m.get("file"):
            f = m["file"]
            if f.get("vault_id"):
                menu.addAction(ic("external"), tr("Abrir"), lambda: self.page.file_action(m, "open"))
                menu.addAction(ic("download"), tr("Guardar una copia en el disco…"),
                               lambda: self.page.file_action(m, "save"))
            elif not m.get("out"):
                menu.addAction(ic("download"), tr("Descargar a la bóveda"),
                               lambda: self.page.file_action(m, "download"))
        if m.get("out") and m.get("text"):
            menu.addAction(ic("edit"), tr("Editar"), lambda: self._set_reply(m, editing=True))
        menu.addSeparator()
        can_mod = self.conv.get("role") in ("owner", "admin")
        if m.get("out") or can_mod:
            menu.addAction(ic("trash"), tr("Eliminar para todos"),
                           lambda: self.bridge.call("delete_message", self.conv["id"], m["id"], True))
        menu.addAction(ic("trash"), tr("Eliminar solo para mí"),
                       lambda: self.bridge.call("delete_message", self.conv["id"], m["id"], False))
        menu.exec(self.list.viewport().mapToGlobal(pos))

    def _accept(self) -> None:
        self.bridge.call("accept_request", self.conv["id"])

    def _block(self) -> None:
        if self.conv["kind"] == "dm" and confirm(self, tr("Bloquear"), tr("No recibirás más mensajes de este "
                                                 "usuario."), tr("Bloquear")):
            self.bridge.call("block_user", self.conv["user_id"], True)
            self.bridge.call("delete_conversation", self.conv["id"])
        elif self.conv["kind"] != "dm":
            self.bridge.call("group_leave", self.conv["id"][2:])

    def _info(self) -> None:
        if self.conv and self.conv["kind"] != "dm":
            GroupInfoDialog(self, self.bridge, self.conv["id"][2:]).exec()

    def _more(self) -> None:
        if not self.conv:
            return
        c = theme_colors()
        ic = lambda n: icons.icon(n, c["text_secondary"])
        menu = QMenu(self)
        conv = self.conv
        if conv["kind"] == "dm":
            menu.addAction(ic("copy"), tr("Copiar ID de usuario"),
                           lambda: QGuiApplication.clipboard().setText(conv.get("user_id", "")))
            if not conv.get("contact"):
                menu.addAction(ic("user-plus"), tr("Añadir a contactos"),
                               lambda: self.bridge.call("add_contact", conv["user_id"], ""))
            menu.addAction(ic("shield"), tr("Bloquear usuario"), self._block)
            menu.addSeparator()
            menu.addAction(ic("trash"), tr("Borrar conversación"), self._delete_conv)
        else:
            if not conv.get("removed"):
                menu.addAction(ic("info"), tr("Información del grupo"), self._info)
                menu.addAction(ic("leave"), tr("Salir"), self._leave)
            else:
                menu.addAction(ic("trash"), tr("Borrar conversación"), self._delete_conv)
        menu.exec(self.more_btn.mapToGlobal(self.more_btn.rect().bottomLeft()))

    def _delete_conv(self) -> None:
        if confirm(self, tr("Borrar conversación"), tr("Se borrará el historial de este equipo."), tr("Borrar")):
            self.bridge.call("delete_conversation", self.conv["id"], on_error=self._err)
            self.back.emit()

    def _leave(self) -> None:
        if confirm(self, tr("Salir"), tr("¿Salir de «%s»?") % self.conv.get("title", ""), tr("Salir")):
            self.bridge.call("group_leave", self.conv["id"][2:], on_error=self._err)


# ── Diálogos ─────────────────────────────────────────────────────────────────

class VaultPicker(FormDialog):
    """Elegir archivos de la bóveda para enviarlos."""

    def __init__(self, parent, bridge):
        super().__init__(parent, tr("Enviar desde la bóveda"), tr("Enviar"))
        self.bridge = bridge
        self.selected: List[str] = []
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Buscar en la bóveda"))
        self.search.textChanged.connect(self._search)
        self.add("", self.search)
        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setMinimumHeight(320)
        self.add("", self.list)
        self._search("")

    def _search(self, text: str) -> None:
        self.bridge.call("vault_search", text or "", on_done=self._fill)

    def _fill(self, files: List[dict]) -> None:
        c = theme_colors()
        self.list.clear()
        for f in sorted(files, key=lambda f: f["name"].lower()):
            it = QListWidgetItem(icons.icon(icons.file_icon_name(f["mime"], f["name"]), c["text_secondary"]),
                                 f"{f['name']}   {fmt_size(f['size'])}   {f['folder']}")
            it.setData(Qt.UserRole, f["id"])
            self.list.addItem(it)

    def accept(self) -> None:
        self.selected = [it.data(Qt.UserRole) for it in self.list.selectedItems()]
        super().accept()


class ContactPicker(QListWidget):
    """Lista de contactos con casillas."""

    def __init__(self, contacts: List[dict], parent=None):
        super().__init__(parent)
        self.setMinimumHeight(180)
        for ct in contacts:
            if ct.get("blocked"):
                continue
            it = QListWidgetItem(ct.get("alias") or ct.get("nick") or ct["user_id"][:12])
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Unchecked)
            it.setData(Qt.UserRole, ct["user_id"])
            self.addItem(it)

    def checked(self) -> List[str]:
        return [self.item(i).data(Qt.UserRole) for i in range(self.count())
                if self.item(i).checkState() == Qt.Checked]


class NewChatDialog(FormDialog):
    def __init__(self, parent, contacts: List[dict]):
        super().__init__(parent, tr("Nuevo chat"), tr("Abrir chat"))
        self.uid = QLineEdit()
        self.uid.setPlaceholderText(tr("ID de usuario (base32)"))
        self.add(tr("Escribe a alguien por su ID"), self.uid)
        self.alias = QLineEdit()
        self.alias.setPlaceholderText(tr("Nombre para tus contactos (opcional)"))
        self.add("", self.alias)
        self.save = QCheckBox(tr("Añadir a mis contactos"))
        self.save.setChecked(True)
        self.add("", self.save)
        if contacts:
            self.list = QListWidget()
            self.list.setMinimumHeight(160)
            for ct in contacts:
                if not ct.get("blocked"):
                    it = QListWidgetItem(ct.get("alias") or ct.get("nick") or ct["user_id"][:12])
                    it.setData(Qt.UserRole, ct["user_id"])
                    self.list.addItem(it)
            self.list.itemClicked.connect(lambda it: self.uid.setText(it.data(Qt.UserRole)))
            self.list.itemDoubleClicked.connect(lambda it: (self.uid.setText(it.data(Qt.UserRole)), self.accept()))
            self.add(tr("O elige un contacto"), self.list)


PUBLIC_HINT = (tr("Público: aparece en el buscador de Katphi Net y cualquiera puede unirse. "
               "Los mensajes viajan cifrados, pero no son confidenciales."))
PRIVATE_HINT = tr("Privado: solo se entra por invitación o con un enlace.")
PLUS_HINT = (tr("Los grupos y canales privados necesitan Katphi Net Plus. "
             "Se contrata en katphi.com, en el panel de tu cuenta (Tu plan)."))


class NewGroupDialog(FormDialog):
    def __init__(self, parent, contacts: List[dict], channel: bool = False, plus: bool = False):
        super().__init__(parent, tr("Nuevo canal") if channel else tr("Nuevo grupo"), tr("Crear"))
        self.name = QLineEdit()
        self.name.setMaxLength(80)
        self.add(tr("Nombre"), self.name)
        self.about = QLineEdit()
        self.about.setMaxLength(300)
        self.add(tr("Descripción (opcional)"), self.about)
        self.kind_group = QRadioButton(tr("Grupo: todos pueden escribir"))
        self.kind_channel = QRadioButton(tr("Canal: solo los administradores publican"))
        (self.kind_channel if channel else self.kind_group).setChecked(True)
        box = QWidget()
        bv = QVBoxLayout(box)
        bv.setContentsMargins(0, 0, 0, 0)
        bv.addWidget(self.kind_group)
        bv.addWidget(self.kind_channel)
        self.add(tr("Tipo"), box)
        self.vis_public = QRadioButton(tr("Público"))
        self.vis_private = QRadioButton(tr("Privado"))
        (self.vis_private if plus else self.vis_public).setChecked(True)
        self.vis_private.setEnabled(plus)
        if not plus:
            self.vis_private.setToolTip(PLUS_HINT)
        vis = QWidget()
        vv = QVBoxLayout(vis)
        vv.setContentsMargins(0, 0, 0, 0)
        vv.addWidget(self.vis_public)
        vv.addWidget(self.vis_private)
        self.vis_hint = label("", "knMuted", wrap=True)
        vv.addWidget(self.vis_hint)
        self.add(tr("Visibilidad"), vis)
        self.vis_public.toggled.connect(lambda _c: self._vis_hint(plus))
        self._vis_hint(plus)
        self.picker = ContactPicker(contacts)
        self.add(tr("Miembros"), self.picker)
        self.extra = QLineEdit()
        self.extra.setPlaceholderText(tr("Otros IDs separados por comas (opcional)"))
        self.add("", self.extra)

    def _vis_hint(self, plus: bool) -> None:
        text = PUBLIC_HINT if self.vis_public.isChecked() else PRIVATE_HINT
        self.vis_hint.setText(text if plus else text + " " + PLUS_HINT)

    def is_public(self) -> bool:
        return self.vis_public.isChecked()

    def members(self) -> List[str]:
        extra = [x.strip() for x in self.extra.text().split(",") if x.strip()]
        return self.picker.checked() + extra


class GroupInfoDialog(FormDialog):
    ROLE_ICON = {"owner": "crown", "admin": "shield", "member": "user"}
    ROLE_TEXT = {"owner": tr("Propietario"), "admin": tr("Administrador"), "member": tr("Miembro")}

    def __init__(self, parent, bridge, gid: str):
        super().__init__(parent, tr("Información"), tr("Guardar"))
        self.bridge = bridge
        self.gid = gid
        self.info: dict = {}
        self.name = QLineEdit()
        self.add(tr("Nombre"), self.name)
        self.about = QLineEdit()
        self.add(tr("Descripción"), self.about)
        self.invite = QCheckBox(tr("Los miembros también pueden invitar"))
        self.add("", self.invite)
        self.public = QCheckBox(tr("Público (aparece en el buscador y cualquiera puede unirse)"))
        self.add("", self.public)
        self.members = QListWidget()
        self.members.setMinimumHeight(220)
        self.members.setContextMenuPolicy(Qt.CustomContextMenu)
        self.members.customContextMenuRequested.connect(self._member_menu)
        self.add(tr("Miembros"), self.members)
        row = QWidget()
        rh = QHBoxLayout(row)
        rh.setContentsMargins(0, 0, 0, 0)
        self.add_btn = QPushButton(tr("Añadir miembros"))
        self.add_btn.clicked.connect(self._add_members)
        self.link_btn = QPushButton(tr("Copiar enlace de invitación"))
        self.link_btn.clicked.connect(self._link)
        self.revoke_btn = QPushButton(tr("Anular enlaces"))
        self.revoke_btn.clicked.connect(lambda: self.bridge.call("revoke_invite_links", self.gid))
        rh.addWidget(self.add_btn)
        rh.addWidget(self.link_btn)
        rh.addWidget(self.revoke_btn)
        self.body.addWidget(row)
        self.status = label("", "knMuted", wrap=True)
        self.body.addWidget(self.status)
        self.bridge.call("group_info", gid, on_done=self._fill, on_error=lambda e: error(self, e))

    def _fill(self, info: dict) -> None:
        self.info = info
        admin = info["my_role"] in ("owner", "admin")
        self.setWindowTitle((tr("Canal") if info["kind"] == "channel" else tr("Grupo")) + " · " + info["name"])
        self.name.setText(info["name"])
        self.about.setText(info.get("about", ""))
        self.invite.setChecked(info.get("invite") == "members")
        self.public.setChecked(bool(info.get("public")))
        for w in (self.name, self.about, self.invite, self.revoke_btn):
            w.setEnabled(admin)
        plus = bool(getattr(self.bridge, "plus", False))
        # Pasar a privado necesita Plus; volver a público, no
        self.public.setEnabled(admin and (plus or not info.get("public")))
        if admin and info.get("public") and not plus:
            self.public.setToolTip(PLUS_HINT)
        self.ok.setVisible(admin)
        can_invite = admin or info.get("invite") == "members"
        self.add_btn.setEnabled(can_invite)
        self.link_btn.setEnabled(can_invite)
        c = theme_colors()
        self.members.clear()
        for m in info["members"]:
            text = m["name"] + (tr("  (tú)") if m["me"] else "") + "  ·  " + self.ROLE_TEXT[m["role"]]
            it = QListWidgetItem(icons.icon(self.ROLE_ICON[m["role"]],
                                            c["accent"] if m["role"] != "member" else c["text_secondary"]),
                                 text)
            it.setData(Qt.UserRole, m)
            self.members.addItem(it)

    def _member_menu(self, pos) -> None:
        it = self.members.itemAt(pos)
        if it is None:
            return
        m = it.data(Qt.UserRole)
        me = self.info.get("my_role")
        menu = QMenu(self)
        menu.addAction(tr("Copiar ID"), lambda: QGuiApplication.clipboard().setText(m["user_id"]))
        if not m["me"]:
            menu.addAction(tr("Escribirle"), lambda: (self.parent().page.open_dm(m["user_id"]), self.reject()))
        if me == "owner" and not m["me"]:
            if m["role"] == "member":
                menu.addAction(tr("Hacer administrador"), lambda: self._do("group_set_role", m["user_id"], "admin"))
            elif m["role"] == "admin":
                menu.addAction(tr("Quitar administrador"), lambda: self._do("group_set_role", m["user_id"], "member"))
        if me in ("owner", "admin") and not m["me"] and m["role"] != "owner" and \
                not (m["role"] == "admin" and me != "owner"):
            menu.addAction(tr("Expulsar del grupo"), lambda: self._do("group_remove", m["user_id"]))
        menu.exec(self.members.mapToGlobal(pos))

    def _do(self, method: str, *args) -> None:
        self.status.setText(tr("Aplicando cambios…"))
        self.bridge.call(method, self.gid, *args, on_done=lambda _r: self._refresh(),
                         on_error=lambda e: self.status.setText(str(e)))

    def _refresh(self) -> None:
        self.status.setText("")
        self.bridge.call("group_info", self.gid, on_done=self._fill)

    def _add_members(self) -> None:
        self.bridge.call("contacts", on_done=self._pick_members)

    def _pick_members(self, contacts: List[dict]) -> None:
        present = {m["user_id"] for m in self.info.get("members", [])}
        dlg = FormDialog(self, tr("Añadir miembros"), tr("Añadir"))
        picker = ContactPicker([c for c in contacts if c["user_id"] not in present])
        dlg.add(tr("Contactos"), picker)
        extra = QLineEdit()
        extra.setPlaceholderText(tr("Otros IDs separados por comas"))
        dlg.add("", extra)
        if dlg.exec():
            ids = picker.checked() + [x.strip() for x in extra.text().split(",") if x.strip()]
            if ids:
                self._do("group_add", ids)

    def _link(self) -> None:
        def done(code):
            QGuiApplication.clipboard().setText(code)
            self.status.setText(tr("Enlace copiado. Quien lo use entrará en el grupo cuando un "
                                "administrador esté conectado."))
        self.bridge.call("invite_link", self.gid, on_done=done, on_error=lambda e: self.status.setText(str(e)))

    def accept(self) -> None:
        if self.info.get("my_role") in ("owner", "admin"):
            self.bridge.call("group_update", self.gid, self.name.text(), self.about.text(),
                             "members" if self.invite.isChecked() else "admins",
                             self.public.isChecked(), on_error=lambda e: error(self.parent(), e))
        super().accept()


class ContactsDialog(FormDialog):
    def __init__(self, parent, bridge, page):
        super().__init__(parent, tr("Contactos"), tr("Cerrar"))
        self.bridge = bridge
        self.page = page
        self.list = QListWidget()
        self.list.setMinimumHeight(320)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu)
        self.list.itemDoubleClicked.connect(lambda it: self._write(it.data(Qt.UserRole)))
        self.add("", self.list)
        add = QPushButton(tr("Añadir contacto"))
        add.clicked.connect(self._add)
        self.body.addWidget(add)
        self._refresh()

    def _refresh(self) -> None:
        self.bridge.call("contacts", on_done=self._fill)

    def _fill(self, contacts: List[dict]) -> None:
        c = theme_colors()
        self.list.clear()
        for ct in contacts:
            name = ct.get("alias") or ct.get("nick") or ct["user_id"][:12]
            if ct.get("blocked"):
                name += tr("  ·  bloqueado")
            it = QListWidgetItem(icons.icon("shield" if ct.get("blocked") else "user",
                                            c["success"] if ct.get("online") else c["text_secondary"]), name)
            it.setToolTip(ct["user_id"])
            it.setData(Qt.UserRole, ct)
            self.list.addItem(it)

    def _write(self, ct: dict) -> None:
        self.page.open_dm(ct["user_id"])
        self.accept()

    def _menu(self, pos) -> None:
        it = self.list.itemAt(pos)
        if it is None:
            return
        ct = it.data(Qt.UserRole)
        menu = QMenu(self)
        menu.addAction(tr("Escribir"), lambda: self._write(ct))
        menu.addAction(tr("Copiar ID"), lambda: QGuiApplication.clipboard().setText(ct["user_id"]))
        menu.addAction(tr("Cambiar nombre"), lambda: self._rename(ct))
        if ct.get("blocked"):
            menu.addAction(tr("Desbloquear"), lambda: self._call("block_user", ct["user_id"], False))
        else:
            menu.addAction(tr("Bloquear"), lambda: self._call("block_user", ct["user_id"], True))
        menu.addAction(tr("Quitar de contactos"), lambda: self._call("remove_contact", ct["user_id"]))
        menu.exec(self.list.mapToGlobal(pos))

    def _rename(self, ct: dict) -> None:
        name = ask_text(self, tr("Cambiar nombre"), tr("Nombre del contacto"), ct.get("alias") or ct.get("nick", ""))
        if name:
            self._call("add_contact", ct["user_id"], name)

    def _call(self, method: str, *args) -> None:
        self.bridge.call(method, *args, on_done=lambda _r: self._refresh(),
                         on_error=lambda e: error(self, e))

    def _add(self) -> None:
        dlg = FormDialog(self, tr("Añadir contacto"), tr("Añadir"))
        uid = dlg.add(tr("ID de usuario"), QLineEdit())
        alias = dlg.add(tr("Nombre (opcional)"), QLineEdit())
        if dlg.exec() and uid.text().strip():
            self._call("add_contact", uid.text().strip(), alias.text().strip())


class ProfileDialog(FormDialog):
    def __init__(self, parent, bridge, profile: dict):
        super().__init__(parent, tr("Tu perfil"), tr("Guardar"))
        self.bridge = bridge
        self.nick = QLineEdit(profile.get("nick", ""))
        self.nick.setMaxLength(32)
        self.add(tr("Apodo (lo ven las personas con las que hablas)"), self.nick)
        uid = QLineEdit(profile.get("user_id", ""))
        uid.setReadOnly(True)
        self.add(tr("Tu ID de usuario: compártelo para que te añadan"), uid)
        copy = QPushButton(tr("Copiar ID"))
        copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(profile.get("user_id", "")))
        self.body.addWidget(copy)
        self.body.addWidget(label(tr("Tu ID no revela tu IP: todo viaja por Tor y cifrado de extremo a "
                                  "extremo."), "knMuted", wrap=True))

    def accept(self) -> None:
        self.bridge.call("set_nickname", self.nick.text().strip())
        super().accept()


# ── Página ───────────────────────────────────────────────────────────────────

class MessagesPage(QWidget):
    def __init__(self, bridge, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.convs: Dict[str, dict] = {}
        self.items: Dict[str, QListWidgetItem] = {}
        self.transfers_by_msg: Dict[str, dict] = {}
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        self.split = QSplitter(Qt.Horizontal)
        self.split.setHandleWidth(1)
        h.addWidget(self.split)

        side = QWidget()
        side.setObjectName("knSide")
        side.setMinimumWidth(270)
        sv = QVBoxLayout(side)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.setSpacing(0)
        top = QWidget()
        top.setObjectName("knHeader")
        th = QHBoxLayout(top)
        th.setContentsMargins(12, 8, 8, 8)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Buscar"))
        self.search.textChanged.connect(self._filter)
        th.addWidget(self.search, 1)
        th.addWidget(IconButton("user", tr("Tu perfil e ID"), self._profile))
        th.addWidget(IconButton("users", tr("Contactos"), self._contacts))
        self.new_btn = IconButton("plus", tr("Nuevo"), self._new_menu, accent=True)
        th.addWidget(self.new_btn)
        sv.addWidget(top)
        self.list = QListWidget()
        self.list.setObjectName("knList")
        self.list.setFocusPolicy(Qt.NoFocus)
        self.list.currentItemChanged.connect(self._select)
        sv.addWidget(self.list, 1)
        self.split.addWidget(side)

        self.stack = QStackedWidget()
        self.empty = EmptyState("chat", tr("Tus conversaciones"),
                                tr("Escribe a alguien por su ID de usuario o crea un grupo. "
                                "Todo va cifrado de extremo a extremo y por Tor."))
        b = QPushButton(tr("Nuevo chat"))
        b.setProperty("role", "primary")
        b.clicked.connect(self._new_chat)
        self.empty.actions.addWidget(b)
        self.empty.actions.addStretch()
        self.chat = ChatView(self)
        self.chat.back.connect(self._clear_selection)
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.chat)
        self.split.addWidget(self.stack)
        self.split.setStretchFactor(0, 0)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([320, 800])
        bridge.net_event.connect(self._on_event)

    # ── Datos ────────────────────────────────────────────────────────────

    def reload(self) -> None:
        self.bridge.call("conversations", on_done=self._fill)
        if self.bridge.has("files"):
            self.bridge.call("transfers", on_done=self._transfers)

    def _transfers(self, ts: List[dict]) -> None:
        for t in ts:
            if t.get("msg"):
                self.transfers_by_msg[t["msg"]] = t

    def _fill(self, convs: List[dict]) -> None:
        current = self.chat.conv["id"] if self.chat.conv else None
        self.list.blockSignals(True)
        self.list.clear()
        self.items.clear()
        self.convs = {c["id"]: c for c in convs}
        for c in convs:
            self._add_item(c)
        self.list.blockSignals(False)
        if current and current in self.items:
            self.list.setCurrentItem(self.items[current])
        self._filter(self.search.text())

    def _add_item(self, conv: dict, row: Optional[int] = None) -> None:
        item = QListWidgetItem()
        item.setData(Qt.UserRole, conv["id"])
        w = ConversationItem(conv)
        item.setSizeHint(QSize(10, 62))
        if row is None:
            self.list.addItem(item)
        else:
            self.list.insertItem(row, item)
        self.list.setItemWidget(item, w)
        self.items[conv["id"]] = item

    def _update_conv(self, conv: dict) -> None:
        self.convs[conv["id"]] = conv
        item = self.items.get(conv["id"])
        if item is None:
            self.list.blockSignals(True)
            self._add_item(conv, 0)
            self.list.blockSignals(False)
        else:
            w = self.list.itemWidget(item)
            if isinstance(w, ConversationItem):
                w.update_conv(conv)
            row = self.list.row(item)
            ordered = sorted(self.convs.values(), key=lambda c: -c.get("last_ts", 0))
            want = [c["id"] for c in ordered].index(conv["id"])
            if want != row:
                selected = self.list.currentItem() is item
                self.list.blockSignals(True)
                self.list.takeItem(row)
                self._add_item(conv, want)
                if selected:
                    self.list.setCurrentItem(self.items[conv["id"]])
                self.list.blockSignals(False)
        if self.chat.conv and self.chat.conv["id"] == conv["id"]:
            self.chat.update_header(conv)
        self._filter(self.search.text())

    def _on_event(self, event: str, data) -> None:
        if event == "convs":
            self._fill(data)
        elif event == "conv":
            self._update_conv(data)
        elif event == "msg":
            if self.chat.conv and data["conv"] == self.chat.conv["id"]:
                self.chat.add_message(data["msg"])
        elif event == "msg_update":
            if self.chat.conv and data["conv"] == self.chat.conv["id"]:
                self.chat.update_message(data["msg"])
        elif event in ("transfer",):
            if data.get("msg"):
                self.transfers_by_msg[data["msg"]] = data
                self.chat.update_transfer(data["msg"], data)

    def _filter(self, text: str) -> None:
        q = (text or "").lower()
        for cid, item in self.items.items():
            conv = self.convs.get(cid, {})
            item.setHidden(bool(q) and q not in (conv.get("title", "") + " " + conv.get("last", "")).lower())

    def _select(self, item, _prev=None) -> None:
        if item is None:
            return
        conv = self.convs.get(item.data(Qt.UserRole))
        if conv:
            self.stack.setCurrentWidget(self.chat)
            self.chat.open(conv)

    def _clear_selection(self) -> None:
        self.list.setCurrentItem(None)
        self.chat.conv = None
        self.stack.setCurrentWidget(self.empty)

    def open_conv(self, conv_id: str) -> None:
        item = self.items.get(conv_id)
        if item is not None:
            self.list.setCurrentItem(item)
        else:
            QTimer.singleShot(400, lambda: self.items.get(conv_id) and
                              self.list.setCurrentItem(self.items[conv_id]))

    def open_dm(self, user_id: str) -> None:
        self.bridge.call("open_dm", user_id, on_done=lambda c: (self._update_conv(c), self.open_conv(c["id"])),
                         on_error=lambda e: error(self, e))

    # ── Archivos de los mensajes ─────────────────────────────────────────

    def file_action(self, msg: dict, action: str) -> None:
        f = msg.get("file") or {}
        conv = msg.get("conv")
        if action == "download":
            if not self.bridge.has("files"):
                info(self, tr("Para descargar archivos instala el plugin Katphi Files."))
                return
            self.bridge.call("download_file", conv, msg["id"], on_error=lambda e: error(self, e))
        elif action in ("open", "open_sent") and f.get("vault_id"):
            self.bridge.call("vault_open", f["vault_id"],
                             on_done=lambda p: QDesktopServices.openUrl(QUrl.fromLocalFile(p)),
                             on_error=lambda e: error(self, e))
        elif action == "save" and f.get("vault_id"):
            path, _ = QFileDialog.getSaveFileName(self, tr("Guardar una copia"), f.get("name", ""))
            if path:
                self.bridge.call("vault_export", f["vault_id"], path, on_error=lambda e: error(self, e))
        elif action == "pause":
            self.bridge.call("transfer_pause", f.get("xfer"))
        elif action == "resume":
            self.bridge.call("transfer_resume", f.get("xfer"))

    # ── Menús ────────────────────────────────────────────────────────────

    def _new_menu(self) -> None:
        c = theme_colors()
        ic = lambda n: icons.icon(n, c["text_secondary"])
        menu = QMenu(self)
        menu.addAction(ic("chat"), tr("Nuevo chat"), self._new_chat)
        menu.addAction(ic("users"), tr("Nuevo grupo"), lambda: self._new_group(False))
        menu.addAction(ic("megaphone"), tr("Nuevo canal"), lambda: self._new_group(True))
        menu.addSeparator()
        menu.addAction(ic("link"), tr("Unirse con un enlace"), self._join)
        menu.exec(self.new_btn.mapToGlobal(self.new_btn.rect().bottomLeft()))

    def _new_chat(self) -> None:
        self.bridge.call("contacts", on_done=self._new_chat_dialog)

    def _new_chat_dialog(self, contacts: List[dict]) -> None:
        dlg = NewChatDialog(self, contacts)
        if not dlg.exec():
            return
        uid = dlg.uid.text().strip()
        if not uid:
            return
        if dlg.save.isChecked():
            self.bridge.call("add_contact", uid, dlg.alias.text().strip(),
                             on_done=lambda r: self.open_conv(r["conv"]), on_error=lambda e: error(self, e))
        else:
            self.open_dm(uid)

    def _new_group(self, channel: bool) -> None:
        self.bridge.call("contacts", on_done=lambda cs: self._new_group_dialog(cs, channel))

    def _new_group_dialog(self, contacts: List[dict], channel: bool) -> None:
        dlg = NewGroupDialog(self, contacts, channel, plus=bool(getattr(self.bridge, "plus", False)))
        if not dlg.exec() or not dlg.name.text().strip():
            return
        kind = "channel" if dlg.kind_channel.isChecked() else "group"
        self.bridge.call("create_group", dlg.name.text().strip(), dlg.members(), kind, dlg.about.text(),
                         dlg.is_public(),
                         on_done=lambda conv: (self._update_conv(conv), self.open_conv(conv["id"])),
                         on_error=lambda e: error(self, e))

    def _join(self) -> None:
        code = ask_text(self, tr("Unirse con un enlace"), tr("Pega el enlace de invitación (kn-g-…)"))
        if code:
            self.bridge.call("join_link", code, on_done=lambda _c: info(
                self, tr("Solicitud enviada. Entrarás en cuanto un administrador del grupo esté conectado.")),
                on_error=lambda e: error(self, e))

    def _contacts(self) -> None:
        ContactsDialog(self, self.bridge, self).exec()

    def _profile(self) -> None:
        self.bridge.call("profile", on_done=lambda p: ProfileDialog(self, self.bridge, p).exec())
