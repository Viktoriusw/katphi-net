"""
Páginas de Katphi TV: Salas · Emitir. Red y Ajustes son comunes (katnet.ui.netpages).
"""
from __future__ import annotations

from katnet._tr import tr
import html
import logging
from typing import Callable, Optional

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMenu, QMessageBox, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)

from base_panel import KatphiPanelBase
from katnet.ui import icons
from katnet.ui.netpages import tor_text
from katnet.ui.style import CATEGORY_LABELS, esc, fmt_duration, fmt_kbps, widget_qss

from ..core.directory import CATEGORIES

logger = logging.getLogger(__name__)

OBS_HELP = (
    tr("<b>En OBS</b>: Ajustes → Emisión → Servicio <i>Personalizado</i>. Pega el servidor y "
    "la clave de abajo.<br>"
    "Ajustes → Salida (modo avanzado): <b>intervalo de fotogramas clave 2 s</b>, control de "
    "tasa CBR y un bitrate que tu subida aguante con margen (p. ej. 2500–4500 kbps para 720p). "
    "Codificador x264 con <i>tune zerolatency</i> o el de tu tarjeta gráfica (H.264, HEVC o AV1).<br>"
    "La clave solo autoriza a OBS ante Katphi TV: nunca sale de tu equipo.")
)

def _scroll(widget: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QScrollArea.NoFrame)
    area.setWidget(widget)
    return area


class RoomDialog(QDialog):
    def __init__(self, parent=None, room: Optional[dict] = None):
        super().__init__(parent)
        self.setWindowTitle(tr("Editar sala") if room else tr("Nueva sala"))
        form = QFormLayout(self)
        self.title = QLineEdit((room or {}).get("title", ""))
        self.title.setMaxLength(120)
        self.title.setPlaceholderText(tr("De qué va tu directo"))
        self.category = QComboBox()
        for cat in CATEGORIES:
            self.category.addItem(CATEGORY_LABELS.get(cat, cat), cat)
        if room:
            self.category.setCurrentIndex(max(0, list(CATEGORIES).index(room.get("category", "other"))))
        self.lang = QLineEdit((room or {}).get("lang", "es"))
        self.lang.setMaxLength(8)
        self.tags = QLineEdit(", ".join((room or {}).get("tags", [])))
        self.tags.setPlaceholderText(tr("etiquetas separadas por comas"))
        self.nsfw = QCheckBox(tr("Contenido para adultos (+18)"))
        self.nsfw.setChecked(bool((room or {}).get("nsfw")))
        form.addRow(tr("Título"), self.title)
        form.addRow(tr("Categoría"), self.category)
        form.addRow(tr("Idioma"), self.lang)
        form.addRow(tr("Etiquetas"), self.tags)
        form.addRow("", self.nsfw)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _accept(self):
        if not self.title.text().strip():
            self.title.setFocus()
            return
        self.accept()

    def values(self) -> dict:
        return {"title": self.title.text().strip(), "category": self.category.currentData(),
                "lang": self.lang.text().strip(), "nsfw": self.nsfw.isChecked(),
                "tags": [t.strip() for t in self.tags.text().split(",") if t.strip()]}


class KatphiTVPanel(KatphiPanelBase):
    SECTIONS = ("rooms", "broadcast")

    def __init__(self, bridge, open_player: Callable[[str, str, bool], None], parent=None,
                 sections=SECTIONS):
        # Los atributos tienen que existir antes de super().__init__, que
        # construye las pestañas
        self.sections = tuple(sections)
        self.bridge = bridge
        self.open_player = open_player
        self._rooms: list = []
        self._own: list = []
        super().__init__(title=tr("Katphi TV"), parent=parent)
        self.setMinimumWidth(360)
        bridge.rooms_changed.connect(self._on_rooms)
        bridge.status_changed.connect(self._on_status)
        bridge.broadcast_changed.connect(lambda _d: self._refresh_own())
        bridge.node_started.connect(self._on_started)
        bridge.node_failed.connect(self._on_failed)
        if bridge.ready:
            self._on_started()

    def get_tab_definitions(self):
        tabs = {"rooms": (self._tab_rooms, tr("Salas")), "broadcast": (self._tab_broadcast, tr("Emitir"))}
        return [tabs[s] for s in self.sections]

    def post_setup_ui(self):
        if self.tab_widget is not None and self.tab_widget.count() == 1:
            self.tab_widget.tabBar().hide()
        if self.layout() is not None:
            self.layout().setContentsMargins(0, 0, 0, 0)

    def _apply_base_theme(self):
        super()._apply_base_theme()
        self.setStyleSheet(self.styleSheet() + widget_qss(self.get_theme_colors()))

    def _muted(self, text: str = "") -> QLabel:
        lbl = QLabel(text)
        lbl.setProperty("role", "muted")
        lbl.setWordWrap(True)
        return lbl

    # ── Pestaña Salas ────────────────────────────────────────────────────

    def _tab_rooms(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(10, 10, 10, 10)
        row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Buscar salas…"))
        self.search.textChanged.connect(self._render_rooms)
        self.cat_filter = QComboBox()
        self.cat_filter.addItem(tr("Todas"), "")
        for cat in CATEGORIES:
            self.cat_filter.addItem(CATEGORY_LABELS.get(cat, cat), cat)
        self.cat_filter.currentIndexChanged.connect(self._render_rooms)
        row.addWidget(self.search, 1)
        row.addWidget(self.cat_filter)
        v.addLayout(row)
        self.rooms_info = self._muted(tr("Conectando con la red P2P…"))
        v.addWidget(self.rooms_info)
        self.rooms_list = QListWidget()
        self.rooms_list.setWordWrap(True)
        self.rooms_list.setIconSize(QSize(20, 20))
        self.rooms_list.itemDoubleClicked.connect(self._watch_item)
        self.rooms_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.rooms_list.customContextMenuRequested.connect(self._rooms_menu)
        v.addWidget(self.rooms_list, 1)
        watch = QPushButton(tr("Ver sala"))
        watch.setProperty("role", "primary")
        watch.clicked.connect(lambda: self._watch_item(self.rooms_list.currentItem()))
        v.addWidget(watch)
        g = QGroupBox(tr("Entrar por ID o enlace"))
        gv = QHBoxLayout(g)
        self.room_id_input = QLineEdit()
        self.room_id_input.setPlaceholderText(tr("ID de la sala o enlace ktv1/…"))
        go = QPushButton(tr("Entrar"))
        go.clicked.connect(self._watch_by_id)
        self.room_id_input.returnPressed.connect(self._watch_by_id)
        gv.addWidget(self.room_id_input, 1)
        gv.addWidget(go)
        v.addWidget(g)
        return w

    def _on_rooms(self, rooms) -> None:
        self._rooms = rooms or []
        self._render_rooms()

    def _render_rooms(self) -> None:
        if not hasattr(self, "rooms_list"):
            return
        q = self.search.text().strip().lower()
        cat = self.cat_filter.currentData()
        current = self.rooms_list.currentItem()
        current_id = current.data(Qt.UserRole)["room_id"] if current and current.data(Qt.UserRole) else None
        self.rooms_list.clear()
        shown = 0
        for r in self._rooms:
            if cat and r.get("category") != cat:
                continue
            hay = " ".join([r.get("title", ""), r.get("streamer", ""), " ".join(r.get("tags", []))]).lower()
            if q and q not in hay:
                continue
            res = ""
            for rend in r.get("renditions", []):
                if rend.get("r") == "src" and rend.get("h"):
                    res = f" · {rend['h']}p"
            low = tr(" · calidad baja") if any(x.get("r") == "low" for x in r.get("renditions", [])) else ""
            line2 = (tr("{value} · {value2} · {value3} espectadores{res}{low} · {value4}", value=r.get('streamer') or tr('anónimo'), value2=CATEGORY_LABELS.get(r.get('category'), tr('Otros')), value3=r.get('viewers', 0), res=res, low=low, value4=fmt_duration(r.get('started'))))
            c = self.get_theme_colors()
            item = QListWidgetItem(icons.icon("user" if r.get("own") else "broadcast",
                                              c["accent"], 20), f"{r.get('title', '')}\n{line2}")
            item.setData(Qt.UserRole, r)
            item.setToolTip(tr("ID: {value}", value=r['room_id']))
            self.rooms_list.addItem(item)
            if r["room_id"] == current_id:
                self.rooms_list.setCurrentItem(item)
            shown += 1
        total = len(self._rooms)
        if not self.bridge.ready:
            self.rooms_info.setText(tr("Conectando con la red P2P…"))
        elif total == 0:
            self.rooms_info.setText(tr("No hay salas en directo ahora mismo (o aún no se ha "
                                    "encontrado ningún nodo de la red)."))
        else:
            self.rooms_info.setText(tr("{total} salas en directo", total=total) + (tr(" · {shown} mostradas", shown=shown) if shown != total else ""))

    def _watch_item(self, item) -> None:
        if item is None:
            return
        r = item.data(Qt.UserRole)
        if r:
            self.open_player(r["room_id"], r.get("title", ""), bool(r.get("own")))

    def _watch_by_id(self) -> None:
        text = self.room_id_input.text().strip()
        if not text:
            return
        if text.startswith("ktv1/"):
            self.rooms_info.setText(tr("Conectando con quien compartió el enlace…"))
            self.bridge.call("join_room_link", text, on_done=self._joined_link,
                             on_error=lambda e: (self.rooms_info.setText(""), self._show_error(e)))
            return
        try:
            from katnet.identity import b32, parse_key
            rid = b32(parse_key(text))
        except ValueError:
            QMessageBox.warning(self, tr("Katphi TV"), tr("Ese ID de sala no es válido."))
            return
        self.open_player(rid, "", rid in {r["room_id"] for r in self._own})

    def _joined_link(self, info: dict) -> None:
        self.room_id_input.clear()
        if not info.get("found"):
            self.rooms_info.setText(tr("Conectado, pero esa sala no está en directo ahora mismo."))
            return
        self.rooms_info.setText("")
        self.open_player(info["room_id"], info.get("title", ""),
                         info["room_id"] in {r["room_id"] for r in self._own})

    def _copy_link(self) -> None:
        if self.share_link.text():
            QGuiApplication.clipboard().setText(self.share_link.text())

    def _update_link(self) -> None:
        r = self._selected_own()
        if not hasattr(self, "share_link"):
            return
        if r is None or not (self.bridge.last_status or {}).get("node_address"):
            self.share_link.clear()
            return
        self.bridge.call("room_link", r["room_id"], on_done=self.share_link.setText,
                         on_error=lambda _e: self.share_link.clear())

    def _rooms_menu(self, pos) -> None:
        item = self.rooms_list.itemAt(pos)
        if item is None:
            return
        r = item.data(Qt.UserRole)
        menu = QMenu(self)
        menu.addAction(tr("Ver"), lambda: self._watch_item(item))
        menu.addAction(tr("Copiar ID de la sala"), lambda: QGuiApplication.clipboard().setText(r["room_id"]))
        if not r.get("own"):
            menu.addSeparator()
            menu.addAction(tr("Bloquear esta sala"), lambda: self._block_room(r))
        menu.exec(self.rooms_list.mapToGlobal(pos))

    def _block_room(self, r: dict) -> None:
        if QMessageBox.question(self, tr("Katphi TV"),
                                tr("¿Bloquear «{value}»? No la verás ni la reenviarás a otros nodos.", value=r.get('title'))) \
                == QMessageBox.Yes:
            self.bridge.call("blocklist_room", r["room_id"])

    # ── Pestaña Emitir ───────────────────────────────────────────────────

    def _tab_broadcast(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(10, 10, 10, 10)
        row = QHBoxLayout()
        self.own_box = QComboBox()
        self.own_box.currentIndexChanged.connect(self._render_own)
        new = QPushButton(tr("Nueva"))
        new.clicked.connect(self._new_room)
        edit = QPushButton(tr("Editar"))
        edit.clicked.connect(self._edit_room)
        delete = QPushButton(tr("Borrar"))
        delete.clicked.connect(self._delete_room)
        row.addWidget(self.own_box, 1)
        row.addWidget(new)
        row.addWidget(edit)
        row.addWidget(delete)
        v.addLayout(row)
        self.own_id = self._muted("")
        self.own_id.setTextInteractionFlags(Qt.TextSelectableByMouse)
        v.addWidget(self.own_id)

        g = QGroupBox(tr("OBS"))
        f = QFormLayout(g)
        self.rtmp_url = QLineEdit()
        self.rtmp_url.setReadOnly(True)
        copy_url = QPushButton(tr("Copiar"))
        copy_url.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.rtmp_url.text()))
        r1 = QHBoxLayout()
        r1.addWidget(self.rtmp_url, 1)
        r1.addWidget(copy_url)
        f.addRow(tr("Servidor"), r1)
        self.stream_key = QLineEdit()
        self.stream_key.setReadOnly(True)
        self.stream_key.setEchoMode(QLineEdit.Password)
        show = QPushButton(tr("Ver"))
        show.setCheckable(True)
        show.toggled.connect(lambda on: self.stream_key.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        copy_key = QPushButton(tr("Copiar"))
        copy_key.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.stream_key.text()))
        r2 = QHBoxLayout()
        r2.addWidget(self.stream_key, 1)
        r2.addWidget(show)
        r2.addWidget(copy_key)
        f.addRow(tr("Clave"), r2)
        regen = QPushButton(tr("Generar clave nueva"))
        regen.clicked.connect(self._regen_key)
        f.addRow("", regen)
        v.addWidget(g)

        self.bc_button = QPushButton(tr("Empezar a emitir"))
        self.bc_button.setProperty("role", "primary")
        self.bc_button.clicked.connect(self._toggle_broadcast)
        v.addWidget(self.bc_button)
        self.bc_state = QLabel("")
        self.bc_state.setWordWrap(True)
        v.addWidget(self.bc_state)
        self.bc_stats = self._muted("")
        v.addWidget(self.bc_stats)
        self.preview_btn = QPushButton(tr("Ver mi emisión"))
        self.preview_btn.clicked.connect(self._preview)
        v.addWidget(self.preview_btn)

        g = QGroupBox(tr("Invitar a espectadores"))
        gl = QVBoxLayout(g)
        gl.addWidget(self._muted(
            tr("Comparte este enlace: quien lo pegue en Salas, «Entrar por ID o enlace», se conecta "
            "directamente contigo y ve la sala aunque todavía no esté conectado a la red. "
            "Cambia en cada sesión, salvo con «Dirección fija» en Ajustes.")))
        lr = QHBoxLayout()
        self.share_link = QLineEdit()
        self.share_link.setReadOnly(True)
        self.share_link.setPlaceholderText(tr("Disponible cuando Tor esté conectado"))
        copy_link = QPushButton(tr("Copiar enlace"))
        copy_link.clicked.connect(self._copy_link)
        lr.addWidget(self.share_link, 1)
        lr.addWidget(copy_link)
        gl.addLayout(lr)
        v.addWidget(g)
        help_lbl = QLabel(OBS_HELP)
        help_lbl.setWordWrap(True)
        help_lbl.setProperty("role", "muted")
        help_lbl.setTextFormat(Qt.RichText)
        v.addWidget(help_lbl)
        v.addStretch()
        return _scroll(w)

    def _selected_own(self) -> Optional[dict]:
        idx = self.own_box.currentIndex() if hasattr(self, "own_box") else -1
        if 0 <= idx < len(self._own):
            return self._own[idx]
        return None

    def _refresh_own(self) -> None:
        if not hasattr(self, "own_box"):
            return
        self.bridge.call("owned_rooms", on_done=self._set_own)

    def _set_own(self, rooms) -> None:
        sel = self._selected_own()
        sel_id = sel["room_id"] if sel else None
        self._own = rooms or []
        self.own_box.blockSignals(True)
        self.own_box.clear()
        for r in self._own:
            live = (r.get("broadcast") or {}).get("state") == "live"
            c = self.get_theme_colors()
            self.own_box.addItem(icons.icon("broadcast" if live else "tv",
                                            c["error"] if live else c["text_secondary"], 16),
                                 r["title"], r["room_id"])
        for i, r in enumerate(self._own):
            if r["room_id"] == sel_id:
                self.own_box.setCurrentIndex(i)
        self.own_box.blockSignals(False)
        self._render_own()

    def _render_own(self) -> None:
        r = self._selected_own()
        st = self.bridge.last_status or {}
        key = ((r or {}).get("room_id"), st.get("node_address"))
        if key != getattr(self, "_link_key", None):
            self._link_key = key
            self._update_link()
        self.rtmp_url.setText(st.get("rtmp_url", ""))
        if r is None:
            self.own_id.setText(tr("Crea una sala para emitir."))
            self.stream_key.setText("")
            self.bc_button.setEnabled(False)
            self.preview_btn.setEnabled(False)
            self.bc_state.setText("")
            self.bc_stats.setText("")
            return
        self.own_id.setText(tr("ID de la sala: {value}", value=r['room_id']))
        self.stream_key.setText(r.get("stream_key", ""))
        self.bc_button.setEnabled(True)
        bc = (st.get("broadcasts") or {}).get(r["room_id"]) or r.get("broadcast")
        armed = r.get("armed") or bool(bc)
        self.bc_button.setText(tr("Dejar de emitir") if armed else tr("Empezar a emitir"))
        self.bc_button.setProperty("role", "danger" if armed else "primary")
        self.bc_button.style().unpolish(self.bc_button)
        self.bc_button.style().polish(self.bc_button)
        self.preview_btn.setEnabled(bool(bc and bc.get("state") == "live"))
        if not bc:
            self.bc_state.setText(tr("Sala preparada. Pulsa «Empezar a emitir» y después inicia la emisión en OBS."))
            self.bc_stats.setText("")
            return
        state = bc.get("state")
        if bc.get("notice"):
            warn = self.get_theme_colors()["error"]
            self.bc_state.setText(tr("<span style='color:{warn}'>{value}</span>", warn=warn, value=html.escape(bc['notice'])))
        elif state == "live":
            err = self.get_theme_colors()["error"]
            self.bc_state.setText(tr("<b style='color:{err}'>EN DIRECTO</b> · {value}", err=err, value=fmt_duration(bc.get('started')))
                                  + ("" if bc.get("obs_connected") else tr(" · OBS desconectado, esperando…")))
        elif bc.get("obs_connected"):
            self.bc_state.setText(tr("OBS conectado, preparando el vídeo…"))
        else:
            self.bc_state.setText(tr("Esperando a OBS… Inicia la emisión en OBS con el servidor y la clave de arriba."))
        sw = bc.get("swarm") or {}
        rends = ", ".join(f"{x.get('r')} {x.get('h') or ''}p {fmt_kbps(x.get('kbps'))}"
                          for x in bc.get("renditions", []))
        parts = [tr("{value} espectadores", value=bc.get('viewers', 0))]
        if sw:
            parts.append(tr("{value} vecinos directos", value=sw.get('neighbours', 0)))
            parts.append(tr("subida {value}", value=fmt_kbps(sw.get('tx_kbps'))))
        if rends:
            parts.append(rends)
        self.bc_stats.setText(" · ".join(parts))

    def _new_room(self) -> None:
        dlg = RoomDialog(self)
        if dlg.exec() == QDialog.Accepted:
            vals = dlg.values()
            self.bridge.call("create_room", vals["title"], vals["category"], vals["lang"],
                             vals["nsfw"], vals["tags"], on_done=lambda _r: self._refresh_own(),
                             on_error=self._show_error)

    def _edit_room(self) -> None:
        r = self._selected_own()
        if r is None:
            return
        dlg = RoomDialog(self, r)
        if dlg.exec() == QDialog.Accepted:
            self.bridge.call("update_room", r["room_id"], **dlg.values(),
                             on_done=lambda _r: self._refresh_own(), on_error=self._show_error)

    def _delete_room(self) -> None:
        r = self._selected_own()
        if r is None:
            return
        if QMessageBox.question(self, tr("Katphi TV"),
                                tr("¿Borrar la sala «{value}»? Se pierde su ID para siempre.", value=r['title'])) \
                == QMessageBox.Yes:
            self.bridge.call("delete_room", r["room_id"], on_done=lambda _r: self._refresh_own())

    def _regen_key(self) -> None:
        r = self._selected_own()
        if r is None:
            return
        if QMessageBox.question(self, tr("Katphi TV"),
                                tr("¿Generar una clave nueva? Tendrás que pegarla otra vez en OBS.")) \
                == QMessageBox.Yes:
            self.bridge.call("regenerate_stream_key", r["room_id"], on_done=lambda _k: self._refresh_own())

    def _toggle_broadcast(self) -> None:
        r = self._selected_own()
        if r is None:
            return
        st = self.bridge.last_status or {}
        armed = r.get("armed") or r["room_id"] in (st.get("broadcasts") or {})
        method = "stop_broadcast" if armed else "start_broadcast"
        self.bridge.call(method, r["room_id"], on_done=lambda _r: self._refresh_own(),
                         on_error=self._show_error)

    def _preview(self) -> None:
        r = self._selected_own()
        if r:
            self.open_player(r["room_id"], r["title"], True)

    def _on_status(self, st: dict) -> None:
        if hasattr(self, "own_box"):
            self._render_own()
        self._render_rooms_info_only()


    def _render_rooms_info_only(self) -> None:
        if self.bridge.ready and not self._rooms and hasattr(self, "rooms_info"):
            st = self.bridge.last_status or {}
            tor = st.get("tor")
            if tor and tor.get("state") == "error":
                self.rooms_info.setText(tr("No se puede conectar a Tor: {value}\n{value2}", value=esc(tor.get('error')), value2=esc(tor.get('help', ''))))
                return
            if tor and tor.get("state") != "ready":
                self.rooms_info.setText(tor_text(tor) + tr(" (puede tardar un minuto)"))
                return
            n = st.get("connections", 0)
            if n == 0:
                self.rooms_info.setText(
                    tr("No estás conectado con ningún otro nodo, así que no se ven salas. Pega aquí "
                    "abajo el enlace de una sala que te hayan pasado, o conecta con otro usuario "
                    "desde la página Red (su dirección de nodo).")
                    if not st.get("bootstrap_count") else
                    tr("Buscando nodos de la red P2P… Si tarda, revisa los nodos de arranque en "
                    "Ajustes o conecta con otro usuario desde la página Red."))

    def _on_started(self) -> None:
        self._refresh_own()
        self._render_rooms()

    def _on_failed(self, error: str) -> None:
        if hasattr(self, "rooms_info"):
            self.rooms_info.setText(tr("No se pudo arrancar Katphi Net: {value}", value=esc(error)))

    def _show_error(self, err) -> None:
        QMessageBox.warning(self, tr("Katphi TV"), str(err))
