"""
Página «Buscador» de Katphi Net: grupos públicos, usuarios visibles y salas
de TV en directo.

No hay un índice central: se busca en lo que este nodo ha recibido de la
red (directorios de grupos, perfiles y salas). Cuanto más tiempo lleva
conectado, más encuentra.
"""
from __future__ import annotations

from katnet._tr import tr
import logging
from typing import Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem,
                               QPushButton, QVBoxLayout, QWidget)

from .common import EmptyState, error, info, label
from .netpages import muted, page_header

logger = logging.getLogger(__name__)

FILTERS = [("all", tr("Todo")), ("groups", tr("Grupos")), ("users", tr("Usuarios")), ("rooms", tr("Salas en directo"))]
NOTE = (tr("Solo aparece lo que tu nodo ha recibido de la red: no hay un servidor central. "
        "Los usuarios salen aquí solo si lo activan en Ajustes."))


class ResultRow(QWidget):
    def __init__(self, title: str, detail: str, actions, parent=None):
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(10, 6, 10, 6)
        text = QVBoxLayout()
        text.setSpacing(1)
        t = label(title)
        t.setTextFormat(Qt.PlainText)
        text.addWidget(t)
        d = label(detail, "knMuted", wrap=True)
        d.setTextFormat(Qt.PlainText)
        text.addWidget(d)
        h.addLayout(text, 1)
        for caption, cb, enabled in actions:
            b = QPushButton(caption)
            b.setEnabled(enabled)
            b.clicked.connect(cb)
            h.addWidget(b, 0, Qt.AlignVCenter)


class SearchPage(QWidget):
    def __init__(self, bridge, window=None, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.window_ = window
        self.last: dict = {}
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(page_header(tr("Buscador"), tr("Grupos públicos, usuarios y salas de la red")))
        body = QWidget()
        b = QVBoxLayout(body)
        b.setContentsMargins(16, 12, 16, 12)
        row = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText(tr("Busca por nombre, nick, ID o tema…"))
        self.query.setClearButtonEnabled(True)
        row.addWidget(self.query, 1)
        self.kind = QComboBox()
        for key, text in FILTERS:
            self.kind.addItem(text, key)
        row.addWidget(self.kind)
        b.addLayout(row)
        self.list = QListWidget()
        self.list.setObjectName("knList")
        self.list.setSelectionMode(QListWidget.NoSelection)
        b.addWidget(self.list, 1)
        self.empty = EmptyState("search", tr("Sin resultados"), NOTE)
        b.addWidget(self.empty, 1)
        b.addWidget(muted(NOTE))
        v.addWidget(body, 1)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(300)
        self._debounce.timeout.connect(self.refresh)
        self.query.textChanged.connect(lambda _t: self._debounce.start())
        self.kind.currentIndexChanged.connect(lambda _i: self.refresh())
        self._timer = QTimer(self)
        self._timer.setInterval(10_000)
        self._timer.timeout.connect(lambda: self.isVisible() and self.refresh())
        self._timer.start()
        bridge.net_event.connect(lambda ev, _d: ev == "public_groups" and self.isVisible()
                                 and self._debounce.start())
        bridge.rooms_changed.connect(lambda _r: self.isVisible() and self._debounce.start())
        bridge.node_started.connect(self.refresh)
        bridge.features_changed.connect(lambda _f: self.refresh())
        self.refresh()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.refresh()

    # ── Datos ────────────────────────────────────────────────────────────

    def refresh(self) -> None:
        if not self.bridge.ready:
            self._show({})
            return
        key = self.kind.currentData()
        kinds = ("groups", "users", "rooms") if key == "all" else (key,)
        self.bridge.call("search", self.query.text(), kinds, on_done=self._show,
                         on_error=lambda e: logger.debug(tr("Buscador: %s"), e))

    def _show(self, res: Optional[dict]) -> None:
        self.last = res or {}
        self.list.clear()
        n = 0
        for g in self.last.get("groups") or []:
            n += self._add_group(g)
        for u in self.last.get("users") or []:
            n += self._add_user(u)
        for r in self.last.get("rooms") or []:
            n += self._add_room(r)
        self.list.setVisible(n > 0)
        self.empty.setVisible(n == 0)
        missing = []
        if self.last and self.last.get("groups") is None and self.kind.currentData() in ("all", "groups"):
            missing.append(tr("grupos (instala Katphi Chat)"))
        if self.last and self.last.get("rooms") is None and self.kind.currentData() in ("all", "rooms"):
            missing.append("salas (instala Katphi TV)")
        self.empty.text.setText(NOTE + (tr("\n\nPara buscar ") + " y ".join(missing) + "." if missing else ""))

    def _add(self, row: ResultRow) -> int:
        it = QListWidgetItem()
        it.setSizeHint(row.sizeHint())
        self.list.addItem(it)
        self.list.setItemWidget(it, row)
        return 1

    def _add_group(self, g: dict) -> int:
        kind = tr("Canal") if g.get("kind") == "channel" else tr("Grupo")
        detail = tr("{kind} público · {value} miembros", kind=kind, value=g.get('members', 0))
        if g.get("about"):
            detail += " · " + g["about"]
        if g.get("joined"):
            actions = [(tr("Abrir"), lambda _c=False: self._open_page("chat"), True)]
        elif g.get("pending"):
            actions = [(tr("Solicitado"), lambda _c=False: None, False)]
        else:
            actions = [(tr("Unirse"), lambda _c=False, gid=g["gid"]: self._join(gid), True)]
        return self._add(ResultRow(g.get("name") or tr("Grupo"), detail, actions))

    def _add_user(self, u: dict) -> int:
        detail = f"ID {u['user_id'][:16]}…" + (f" · {u['bio']}" if u.get("bio") else "")
        actions = [(tr("Copiar ID"), lambda _c=False, uid=u["user_id"]: QGuiApplication.clipboard().setText(uid), True)]
        if self.bridge.has("chat"):
            actions.insert(0, (tr("Escribir"), lambda _c=False, uid=u["user_id"]: self._write(uid), True))
        return self._add(ResultRow(f"{u.get('nick', '')}  ·  #{u.get('tag', '')}", detail, actions))

    def _add_room(self, r: dict) -> int:
        detail = tr("En directo · {value} espectadores", value=r.get('viewers', 0))
        if r.get("streamer"):
            detail = f"{r['streamer']} · " + detail
        actions = [(tr("Ver"), lambda _c=False, room=r: self._watch(room), True)]
        return self._add(ResultRow(r.get("title") or tr("Sala"), detail, actions))

    # ── Acciones ─────────────────────────────────────────────────────────

    def _open_page(self, key: str):
        if self.window_ is None:
            return None
        self.window_.show_page(key)
        return self.window_.page(key)

    def _join(self, gid: str) -> None:
        def done(_conv):
            info(self, tr("Solicitud enviada. Entrarás en el grupo en cuanto su administrador la reciba "
                       "(suele tardar unos segundos)."))
            self.refresh()
        self.bridge.call("join_public", gid, on_done=done, on_error=lambda e: error(self, e))

    def _write(self, user_id: str) -> None:
        page = self._open_page("chat")
        inner = getattr(page, "inner", None)
        if inner is not None and hasattr(inner, "open_dm"):
            inner.open_dm(user_id)
        else:
            self.bridge.call("open_dm", user_id, on_error=lambda e: error(self, e))

    def _watch(self, room: dict) -> None:
        page = self._open_page("tv")
        if page is not None and hasattr(page, "open_player"):
            page.open_player(room["room_id"], room.get("title", ""), bool(room.get("own")))
