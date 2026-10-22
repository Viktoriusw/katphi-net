"""
Panel lateral de Katphi TV: Salas · Emitir · Red · Ajustes.
"""
from __future__ import annotations

import logging
from typing import Callable, Optional

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                               QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMenu, QMessageBox,
                               QPlainTextEdit, QPushButton, QScrollArea, QSpinBox,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from base_panel import KatphiPanelBase

from ..core.directory import CATEGORIES
from . import icons
from .style import CATEGORY_LABELS, esc, fmt_duration, fmt_kbps, widget_qss

logger = logging.getLogger(__name__)

OBS_HELP = (
    "<b>En OBS</b>: Ajustes → Emisión → Servicio <i>Personalizado</i>. Pega el servidor y "
    "la clave de abajo.<br>"
    "Ajustes → Salida (modo avanzado): <b>intervalo de fotogramas clave 2 s</b>, control de "
    "tasa CBR y un bitrate que tu subida aguante con margen (p. ej. 2500–4500 kbps para 720p). "
    "Codificador x264 con <i>tune zerolatency</i> o el de tu tarjeta gráfica (H.264, HEVC o AV1).<br>"
    "La clave solo autoriza a OBS ante Katphi TV: nunca sale de tu equipo."
)

P2P_NOTE = (
    "Katphi TV no tiene servidores: cada espectador reenvía vídeo a otros. "
    "Este límite es lo máximo que tu conexión subirá. Con más subida ayudas a que "
    "la sala aguante más espectadores; con muy poca se te asigna la calidad baja."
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
        self.setWindowTitle("Editar sala" if room else "Nueva sala")
        form = QFormLayout(self)
        self.title = QLineEdit((room or {}).get("title", ""))
        self.title.setMaxLength(120)
        self.title.setPlaceholderText("De qué va tu directo")
        self.category = QComboBox()
        for cat in CATEGORIES:
            self.category.addItem(CATEGORY_LABELS.get(cat, cat), cat)
        if room:
            self.category.setCurrentIndex(max(0, list(CATEGORIES).index(room.get("category", "other"))))
        self.lang = QLineEdit((room or {}).get("lang", "es"))
        self.lang.setMaxLength(8)
        self.tags = QLineEdit(", ".join((room or {}).get("tags", [])))
        self.tags.setPlaceholderText("etiquetas separadas por comas")
        self.nsfw = QCheckBox("Contenido para adultos (+18)")
        self.nsfw.setChecked(bool((room or {}).get("nsfw")))
        form.addRow("Título", self.title)
        form.addRow("Categoría", self.category)
        form.addRow("Idioma", self.lang)
        form.addRow("Etiquetas", self.tags)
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
    SECTIONS = ("rooms", "broadcast", "network", "settings")

    def __init__(self, bridge, open_player: Callable[[str, str, bool], None], parent=None,
                 sections=SECTIONS):
        # Los atributos tienen que existir antes de super().__init__, que
        # construye las pestañas
        self.sections = tuple(sections)
        self.bridge = bridge
        self.open_player = open_player
        self._rooms: list = []
        self._own: list = []
        self._settings_loaded = False
        super().__init__(title="Katphi TV", parent=parent)
        self.setMinimumWidth(360)
        bridge.rooms_changed.connect(self._on_rooms)
        bridge.status_changed.connect(self._on_status)
        bridge.broadcast_changed.connect(lambda _d: self._refresh_own())
        bridge.node_started.connect(self._on_started)
        bridge.node_failed.connect(self._on_failed)
        self._peers_timer = QTimer(self)
        self._peers_timer.timeout.connect(self._refresh_peers)
        self._peers_timer.start(4000)
        if bridge.ready:
            self._on_started()

    def get_tab_definitions(self):
        tabs = {"rooms": (self._tab_rooms, "Salas"), "broadcast": (self._tab_broadcast, "Emitir"),
                "network": (self._tab_network, "Red"), "settings": (self._tab_settings, "Ajustes")}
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
        self.search.setPlaceholderText("Buscar salas…")
        self.search.textChanged.connect(self._render_rooms)
        self.cat_filter = QComboBox()
        self.cat_filter.addItem("Todas", "")
        for cat in CATEGORIES:
            self.cat_filter.addItem(CATEGORY_LABELS.get(cat, cat), cat)
        self.cat_filter.currentIndexChanged.connect(self._render_rooms)
        row.addWidget(self.search, 1)
        row.addWidget(self.cat_filter)
        v.addLayout(row)
        self.rooms_info = self._muted("Conectando con la red P2P…")
        v.addWidget(self.rooms_info)
        self.rooms_list = QListWidget()
        self.rooms_list.setWordWrap(True)
        self.rooms_list.setIconSize(QSize(20, 20))
        self.rooms_list.itemDoubleClicked.connect(self._watch_item)
        self.rooms_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.rooms_list.customContextMenuRequested.connect(self._rooms_menu)
        v.addWidget(self.rooms_list, 1)
        watch = QPushButton("Ver sala")
        watch.setProperty("role", "primary")
        watch.clicked.connect(lambda: self._watch_item(self.rooms_list.currentItem()))
        v.addWidget(watch)
        g = QGroupBox("Entrar por ID")
        gv = QHBoxLayout(g)
        self.room_id_input = QLineEdit()
        self.room_id_input.setPlaceholderText("ID de la sala")
        go = QPushButton("Entrar")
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
            low = " · calidad baja" if any(x.get("r") == "low" for x in r.get("renditions", [])) else ""
            line2 = (f"{r.get('streamer') or 'anónimo'} · {CATEGORY_LABELS.get(r.get('category'), 'Otros')}"
                     f" · {r.get('viewers', 0)} espectadores{res}{low}"
                     f" · {fmt_duration(r.get('started'))}")
            c = self.get_theme_colors()
            item = QListWidgetItem(icons.icon("user" if r.get("own") else "broadcast",
                                              c["accent"], 20), f"{r.get('title', '')}\n{line2}")
            item.setData(Qt.UserRole, r)
            item.setToolTip(f"ID: {r['room_id']}")
            self.rooms_list.addItem(item)
            if r["room_id"] == current_id:
                self.rooms_list.setCurrentItem(item)
            shown += 1
        total = len(self._rooms)
        if not self.bridge.ready:
            self.rooms_info.setText("Conectando con la red P2P…")
        elif total == 0:
            self.rooms_info.setText("No hay salas en directo ahora mismo (o aún no se ha "
                                    "encontrado ningún nodo de la red).")
        else:
            self.rooms_info.setText(f"{total} salas en directo" + (f" · {shown} mostradas" if shown != total else ""))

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
        try:
            from ..core.identity import b32, parse_key
            rid = b32(parse_key(text))
        except ValueError:
            QMessageBox.warning(self, "Katphi TV", "Ese ID de sala no es válido.")
            return
        self.open_player(rid, "", rid in {r["room_id"] for r in self._own})

    def _rooms_menu(self, pos) -> None:
        item = self.rooms_list.itemAt(pos)
        if item is None:
            return
        r = item.data(Qt.UserRole)
        menu = QMenu(self)
        menu.addAction("Ver", lambda: self._watch_item(item))
        menu.addAction("Copiar ID de la sala", lambda: QGuiApplication.clipboard().setText(r["room_id"]))
        if not r.get("own"):
            menu.addSeparator()
            menu.addAction("Bloquear esta sala", lambda: self._block_room(r))
        menu.exec(self.rooms_list.mapToGlobal(pos))

    def _block_room(self, r: dict) -> None:
        if QMessageBox.question(self, "Katphi TV",
                                f"¿Bloquear «{r.get('title')}»? No la verás ni la reenviarás a otros nodos.") \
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
        new = QPushButton("Nueva")
        new.clicked.connect(self._new_room)
        edit = QPushButton("Editar")
        edit.clicked.connect(self._edit_room)
        delete = QPushButton("Borrar")
        delete.clicked.connect(self._delete_room)
        row.addWidget(self.own_box, 1)
        row.addWidget(new)
        row.addWidget(edit)
        row.addWidget(delete)
        v.addLayout(row)
        self.own_id = self._muted("")
        self.own_id.setTextInteractionFlags(Qt.TextSelectableByMouse)
        v.addWidget(self.own_id)

        g = QGroupBox("OBS")
        f = QFormLayout(g)
        self.rtmp_url = QLineEdit()
        self.rtmp_url.setReadOnly(True)
        copy_url = QPushButton("Copiar")
        copy_url.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.rtmp_url.text()))
        r1 = QHBoxLayout()
        r1.addWidget(self.rtmp_url, 1)
        r1.addWidget(copy_url)
        f.addRow("Servidor", r1)
        self.stream_key = QLineEdit()
        self.stream_key.setReadOnly(True)
        self.stream_key.setEchoMode(QLineEdit.Password)
        show = QPushButton("Ver")
        show.setCheckable(True)
        show.toggled.connect(lambda on: self.stream_key.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        copy_key = QPushButton("Copiar")
        copy_key.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.stream_key.text()))
        r2 = QHBoxLayout()
        r2.addWidget(self.stream_key, 1)
        r2.addWidget(show)
        r2.addWidget(copy_key)
        f.addRow("Clave", r2)
        regen = QPushButton("Generar clave nueva")
        regen.clicked.connect(self._regen_key)
        f.addRow("", regen)
        v.addWidget(g)

        self.bc_button = QPushButton("Empezar a emitir")
        self.bc_button.setProperty("role", "primary")
        self.bc_button.clicked.connect(self._toggle_broadcast)
        v.addWidget(self.bc_button)
        self.bc_state = QLabel("")
        self.bc_state.setWordWrap(True)
        v.addWidget(self.bc_state)
        self.bc_stats = self._muted("")
        v.addWidget(self.bc_stats)
        self.preview_btn = QPushButton("Ver mi emisión")
        self.preview_btn.clicked.connect(self._preview)
        v.addWidget(self.preview_btn)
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
        self.rtmp_url.setText(st.get("rtmp_url", ""))
        if r is None:
            self.own_id.setText("Crea una sala para emitir.")
            self.stream_key.setText("")
            self.bc_button.setEnabled(False)
            self.preview_btn.setEnabled(False)
            self.bc_state.setText("")
            self.bc_stats.setText("")
            return
        self.own_id.setText(f"ID de la sala: {r['room_id']}")
        self.stream_key.setText(r.get("stream_key", ""))
        self.bc_button.setEnabled(True)
        bc = (st.get("broadcasts") or {}).get(r["room_id"]) or r.get("broadcast")
        armed = r.get("armed") or bool(bc)
        self.bc_button.setText("Dejar de emitir" if armed else "Empezar a emitir")
        self.bc_button.setProperty("role", "danger" if armed else "primary")
        self.bc_button.style().unpolish(self.bc_button)
        self.bc_button.style().polish(self.bc_button)
        self.preview_btn.setEnabled(bool(bc and bc.get("state") == "live"))
        if not bc:
            self.bc_state.setText("Sala preparada. Pulsa «Empezar a emitir» y después inicia la emisión en OBS.")
            self.bc_stats.setText("")
            return
        state = bc.get("state")
        if state == "live":
            err = self.get_theme_colors()["error"]
            self.bc_state.setText(f"<b style='color:{err}'>EN DIRECTO</b> · {fmt_duration(bc.get('started'))}"
                                  + ("" if bc.get("obs_connected") else " · OBS desconectado, esperando…"))
        elif bc.get("obs_connected"):
            self.bc_state.setText("OBS conectado, preparando el vídeo…")
        else:
            self.bc_state.setText("Esperando a OBS… Inicia la emisión en OBS con el servidor y la clave de arriba.")
        sw = bc.get("swarm") or {}
        rends = ", ".join(f"{x.get('r')} {x.get('h') or ''}p {fmt_kbps(x.get('kbps'))}"
                          for x in bc.get("renditions", []))
        parts = [f"{bc.get('viewers', 0)} espectadores"]
        if sw:
            parts.append(f"{sw.get('neighbours', 0)} vecinos directos")
            parts.append(f"subida {fmt_kbps(sw.get('tx_kbps'))}")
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
        if QMessageBox.question(self, "Katphi TV",
                                f"¿Borrar la sala «{r['title']}»? Se pierde su ID para siempre.") \
                == QMessageBox.Yes:
            self.bridge.call("delete_room", r["room_id"], on_done=lambda _r: self._refresh_own())

    def _regen_key(self) -> None:
        r = self._selected_own()
        if r is None:
            return
        if QMessageBox.question(self, "Katphi TV",
                                "¿Generar una clave nueva? Tendrás que pegarla otra vez en OBS.") \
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

    # ── Pestaña Red ──────────────────────────────────────────────────────

    def _tab_network(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(10, 10, 10, 10)
        g = QGroupBox("Este nodo")
        self.net_form = QFormLayout(g)
        self.net_labels = {}
        for key, label in (("tor", "Red Tor"), ("node_id", "ID del nodo"),
                           ("connections", "Conexiones"),
                           ("dht_peers", "Nodos en la DHT"), ("reach", "Desde Internet"),
                           ("relay", "Relay"), ("super_peer", "Super-peer"),
                           ("traffic", "Tráfico"), ("rooms_online", "Salas en la red")):
            lbl = QLabel("—")
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.net_labels[key] = lbl
            self.net_form.addRow(label, lbl)
        v.addWidget(g)
        g2 = QGroupBox("Subida máxima")
        g2v = QVBoxLayout(g2)
        row = QHBoxLayout()
        self.upload_spin = QSpinBox()
        self.upload_spin.setRange(0, 1_000_000)
        self.upload_spin.setSingleStep(500)
        self.upload_spin.setSuffix(" kbps")
        self.upload_spin.setSpecialValueText("Sin límite")
        apply = QPushButton("Aplicar")
        apply.clicked.connect(lambda: self.bridge.call(
            "update_settings", {"upload_kbps": self.upload_spin.value()}))
        row.addWidget(self.upload_spin, 1)
        row.addWidget(apply)
        g2v.addLayout(row)
        g2v.addWidget(self._muted(P2P_NOTE))
        v.addWidget(g2)
        v.addWidget(QLabel("Conexiones"))
        self.peers_table = QTableWidget(0, 5)
        self.peers_table.setHorizontalHeaderLabels(["Nodo", "Dirección", "Tipo", "Bajada", "Subida"])
        self.peers_table.verticalHeader().setVisible(False)
        self.peers_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.peers_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        v.addWidget(self.peers_table, 1)
        return w

    def _on_status(self, st: dict) -> None:
        if hasattr(self, "own_box"):
            self._render_own()
        self._render_rooms_info_only()
        if hasattr(self, "net_labels"):
            self._network_status(st)

    def _network_status(self, st: dict) -> None:
        L = self.net_labels
        L["node_id"].setText(st.get("node_id", "")[:20] + "…")
        L["node_id"].setToolTip(st.get("node_id", ""))
        rel = st.get("relayed_connections", 0)
        L["connections"].setText(f"{st.get('connections', 0)}" + (f" ({rel} vía relay)" if rel else ""))
        L["dht_peers"].setText(str(st.get("dht_peers", 0)))
        tor = st.get("tor")
        for key in ("reach", "relay"):
            self.net_form.setRowVisible(L[key], not tor)
        self.net_form.setRowVisible(L["tor"], bool(tor))
        if tor:
            L["tor"].setText(self._tor_text(tor, st.get("onion")))
            L["tor"].setToolTip(st.get("onion") or "")
        else:
            self._clear_status(st)
        L["super_peer"].setText("Sí" if st.get("super_peer") else "No")
        L["traffic"].setText(f"bajada {fmt_kbps(st.get('rx_kbps'))} · subida {fmt_kbps(st.get('tx_kbps'))}")
        L["rooms_online"].setText(str(st.get("rooms_online", 0)))
        if not self.upload_spin.hasFocus() and not getattr(self, "_upload_set", False):
            self.upload_spin.setValue(int(st.get("upload_limit_kbps", 0)))
            self._upload_set = True

    @staticmethod
    def _tor_text(tor: dict, onion: Optional[str]) -> str:
        state = tor.get("state")
        if state == "ready":
            return "Conectado · nadie en la red conoce tu IP"
        if state == "error":
            return f"Error: {tor.get('error', '')}"
        if state == "publishing":
            return "Publicando tu dirección onion…"
        if state in ("starting", "bootstrapping"):
            return f"Conectando a Tor… {tor.get('progress', 0)} %"
        return "Parado"

    def _clear_status(self, st: dict) -> None:
        L = self.net_labels
        reach = st.get("reachable")
        ip = st.get("public_ip") or "desconocida"
        txt = {True: f"Sí ({ip}:{st.get('listen_port')})", False: f"No, detrás de NAT ({ip})",
               None: f"Comprobando… ({ip})"}[reach]
        if st.get("upnp"):
            txt += " · UPnP"
        L["reach"].setText(txt)
        if st.get("relay_addrs"):
            L["relay"].setText(f"Accesible a través de {len(st['relay_addrs'])} relay(s)")
        elif reach:
            L["relay"].setText(f"Ofreciendo relay · {st.get('relay_circuits', 0)} circuitos activos")
        else:
            L["relay"].setText("No hace falta" if reach is None else "Buscando relay…")

    def _render_rooms_info_only(self) -> None:
        if self.bridge.ready and not self._rooms and hasattr(self, "rooms_info"):
            st = self.bridge.last_status or {}
            tor = st.get("tor")
            if tor and tor.get("state") == "error":
                self.rooms_info.setText(f"No se puede conectar a Tor: {esc(tor.get('error'))}\n"
                                        f"{esc(tor.get('help', ''))}")
                return
            if tor and tor.get("state") != "ready":
                self.rooms_info.setText(self._tor_text(tor, None) + " (puede tardar un minuto)")
                return
            n = st.get("connections", 0)
            if n == 0:
                self.rooms_info.setText("Buscando nodos de la red P2P… Si tarda, revisa los nodos "
                                        "de arranque en Ajustes.")

    def _refresh_peers(self) -> None:
        if not hasattr(self, "peers_table") or not self.isVisible() or not self.bridge.ready:
            return
        self.bridge.call("peers", on_done=self._set_peers)

    def _set_peers(self, peers) -> None:
        t = self.peers_table
        t.setRowCount(len(peers))
        for i, p in enumerate(peers):
            kind = "relay" if p["relayed"] else ("saliente" if p["outbound"] else "entrante")
            if p.get("super"):
                kind += " · super-peer"
            for j, val in enumerate([p["id"], p["addr"], kind, fmt_kbps(p["rx_kbps"]), fmt_kbps(p["tx_kbps"])]):
                t.setItem(i, j, QTableWidgetItem(str(val)))

    # ── Pestaña Ajustes ──────────────────────────────────────────────────

    def _tab_settings(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(10, 10, 10, 10)
        g = QGroupBox("General")
        f = QFormLayout(g)
        self.s_nick = QLineEdit()
        self.s_nick.setMaxLength(32)
        self.s_quality = QComboBox()
        for label, val in (("Automática", "auto"), ("Original", "src"), ("Baja", "low")):
            self.s_quality.addItem(label, val)
        f.addRow("Apodo en el chat", self.s_nick)
        f.addRow("Calidad por defecto", self.s_quality)
        v.addWidget(g)

        g = QGroupBox("Contenido")
        f = QFormLayout(g)
        self.s_nsfw = QCheckBox("Ocultar salas para adultos (+18)")
        self.s_keywords = QLineEdit()
        self.s_keywords.setPlaceholderText("palabras separadas por comas")
        self.s_lists = QPlainTextEdit()
        self.s_lists.setPlaceholderText("Una por línea: https://…/lista.json#clave_del_firmante")
        self.s_lists.setFixedHeight(70)
        f.addRow("", self.s_nsfw)
        f.addRow("Ocultar títulos con", self.s_keywords)
        f.addRow("Listas de bloqueo", self.s_lists)
        f.addRow("", self._muted("Las salas bloqueadas no se muestran ni se reenvían a otros nodos. "
                                 "Las listas comunitarias se actualizan cada 6 horas."))
        v.addWidget(g)

        g = QGroupBox("Red")
        f = QFormLayout(g)
        self.s_tor_info = self._muted(
            "Katphi TV funciona sobre la red Tor: tu nodo es un servicio onion y te conectas a "
            "los demás a través de Tor. Nadie en la red, ni otros usuarios, conoce tu IP. "
            "A cambio hay más retraso respecto al directo y menos ancho de banda por conexión.")
        self.s_tor_binary = QLineEdit()
        self.s_tor_binary.setPlaceholderText("vacío = buscar «tor» en el sistema")
        self.s_tor_control = QLineEdit()
        self.s_tor_control.setPlaceholderText("opcional: 127.0.0.1:9051 de un Tor ya en marcha")
        self.s_relay = QCheckBox("Hacer de relay para nodos detrás de NAT")
        self.s_upnp = QCheckBox("Abrir el puerto en el router con UPnP")
        self.s_lan = QCheckBox("Buscar nodos en la red local")
        self.s_super = QComboBox()
        for label, val in (("Automático", "auto"), ("Siempre", "on"), ("Nunca", "off")):
            self.s_super.addItem(label, val)
        self.s_port = QSpinBox()
        self.s_port.setRange(0, 65535)
        self.s_rtmp_port = QSpinBox()
        self.s_rtmp_port.setRange(0, 65535)
        self.s_boot = QPlainTextEdit()
        self.s_boot.setPlaceholderText("id@xxxx.onion:47100, uno por línea")
        self.s_boot.setFixedHeight(70)
        self.net_settings_form = f
        f.addRow("", self.s_tor_info)
        f.addRow("Programa tor", self.s_tor_binary)
        f.addRow("Tor existente", self.s_tor_control)
        for cb in (self.s_relay, self.s_upnp, self.s_lan):
            cb.setStyleSheet("QCheckBox { padding: 2px 0; }")
            f.addRow("", cb)
        f.addRow("Super-peer", self.s_super)
        f.addRow("Puerto P2P", self.s_port)
        f.addRow("Puerto RTMP (OBS)", self.s_rtmp_port)
        f.addRow("Nodos de arranque", self.s_boot)
        v.addWidget(g)

        g = QGroupBox("Bóveda y mensajes")
        f = QFormLayout(g)
        self.s_vault_path = self._muted("")
        self.s_vault_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        f.addRow("Ubicación", self.s_vault_path)
        self.s_vault_size = QSpinBox()
        self.s_vault_size.setRange(1, 100000)
        self.s_vault_size.setSuffix(" GB")
        resize = QPushButton("Aplicar tamaño")
        resize.clicked.connect(self._apply_vault_size)
        rs = QHBoxLayout()
        rs.addWidget(self.s_vault_size, 1)
        rs.addWidget(resize)
        f.addRow("Tamaño máximo", rs)
        self.s_autolock = QSpinBox()
        self.s_autolock.setRange(0, 1440)
        self.s_autolock.setSuffix(" min")
        self.s_autolock.setSpecialValueText("Nunca")
        f.addRow("Bloquear tras", self.s_autolock)
        self.s_autodl = QSpinBox()
        self.s_autodl.setRange(0, 4096)
        self.s_autodl.setSuffix(" MB")
        self.s_autodl.setSpecialValueText("Nunca")
        f.addRow("Descargar solos hasta", self.s_autodl)
        chpw = QPushButton("Cambiar contraseña de la bóveda")
        chpw.clicked.connect(self._change_passphrase)
        f.addRow("", chpw)
        self.s_vault_msg = self._muted("")
        f.addRow("", self.s_vault_msg)
        v.addWidget(g)

        g = QGroupBox("Emisión")
        f = QFormLayout(g)
        self.s_low = QCheckBox("Generar calidad baja con ffmpeg (si está instalado)")
        self.s_low_h = QSpinBox()
        self.s_low_h.setRange(144, 1080)
        self.s_low_h.setSuffix(" p")
        self.s_low_kbps = QSpinBox()
        self.s_low_kbps.setRange(200, 5000)
        self.s_low_kbps.setSuffix(" kbps")
        f.addRow("", self.s_low)
        f.addRow("Altura", self.s_low_h)
        f.addRow("Bitrate", self.s_low_kbps)
        self.s_ffmpeg = self._muted("")
        f.addRow("", self.s_ffmpeg)
        v.addWidget(g)

        save = QPushButton("Guardar ajustes")
        save.setProperty("role", "primary")
        save.clicked.connect(self._save_settings)
        v.addWidget(save)
        self.s_result = self._muted("")
        v.addWidget(self.s_result)
        v.addStretch()
        return _scroll(w)

    def _load_settings(self) -> None:
        node = self.bridge.node
        if node is None or not hasattr(self, "s_nick"):
            return
        self.bridge.call("settings_dict", on_done=self._fill_settings)

    def _fill_settings(self, s: dict) -> None:
        self.s_nick.setText(s.get("nickname", ""))
        self.s_quality.setCurrentIndex(max(0, self.s_quality.findData(s.get("default_quality", "auto"))))
        self.s_nsfw.setChecked(s.get("hide_nsfw", True))
        self.s_keywords.setText(", ".join(s.get("blocked_keywords", [])))
        self.s_lists.setPlainText("\n".join(s.get("blocklists", [])))
        self.s_tor_binary.setText(s.get("tor_binary", ""))
        self.s_tor_control.setText(s.get("tor_control", ""))
        tor = s.get("network", "tor") == "tor"
        f = self.net_settings_form
        for w in (self.s_tor_info, self.s_tor_binary, self.s_tor_control):
            f.setRowVisible(w, tor)
        for w in (self.s_relay, self.s_upnp, self.s_lan):
            f.setRowVisible(w, not tor)
        self.s_relay.setChecked(s.get("relay_enabled", True))
        self.s_upnp.setChecked(s.get("upnp", True))
        self.s_lan.setChecked(s.get("lan_discovery", True))
        self.s_super.setCurrentIndex(max(0, self.s_super.findData(s.get("super_peer", "auto"))))
        self.s_port.setValue(int(s.get("listen_port", 47100)))
        self.s_rtmp_port.setValue(int(s.get("rtmp_port", 1935)))
        self.s_boot.setPlainText("\n".join(s.get("bootstrap", [])))
        self.s_low.setChecked(s.get("low_quality", True))
        self.s_low_h.setValue(int(s.get("low_quality_height", 480)))
        self.s_low_kbps.setValue(int(s.get("low_quality_kbps", 900)))
        self.s_ffmpeg.setText("ffmpeg encontrado." if s.get("_ffmpeg") else
                              "ffmpeg no está instalado: solo se emitirá la calidad original.")
        self.s_autolock.setValue(int(s.get("vault_autolock_min", 30)))
        self.s_autodl.setValue(int(s.get("auto_download_mb", 5)))
        self.bridge.call("vault_info", on_done=self._fill_vault)

    def _fill_vault(self, info: dict) -> None:
        self.s_vault_path.setText(info.get("path", ""))
        if info.get("quota"):
            self.s_vault_size.setValue(max(1, round(info["quota"] / 1024 ** 3)))
        if info.get("unlocked"):
            from .style import fmt_size
            self.s_vault_msg.setText(f"En uso: {fmt_size(info.get('used', 0))} de {fmt_size(info['quota'])}")
        else:
            self.s_vault_msg.setText("La bóveda está bloqueada." if info.get("exists")
                                     else "Aún no has creado la bóveda (pestaña Mensajes o Bóveda).")

    def _apply_vault_size(self) -> None:
        self.bridge.call("vault_set_quota", self.s_vault_size.value() * 1024, on_done=self._fill_vault,
                         on_error=lambda e: self.s_vault_msg.setText(str(e)))

    def _change_passphrase(self) -> None:
        from .common import FormDialog
        dlg = FormDialog(self, "Cambiar contraseña", "Cambiar")
        old = dlg.add("Contraseña actual", QLineEdit())
        new = dlg.add("Contraseña nueva", QLineEdit())
        rep_ = dlg.add("Repite la contraseña nueva", QLineEdit())
        for w in (old, new, rep_):
            w.setEchoMode(QLineEdit.Password)
        if not dlg.exec():
            return
        if new.text() != rep_.text():
            self.s_vault_msg.setText("Las contraseñas nuevas no coinciden.")
            return
        self.bridge.call("vault_change_passphrase", old.text(), new.text(),
                         on_done=lambda _r: self.s_vault_msg.setText("Contraseña cambiada."),
                         on_error=lambda e: self.s_vault_msg.setText(str(e)))
        self._settings_loaded = True

    def _save_settings(self) -> None:
        if not self._settings_loaded:
            return
        values = {
            "nickname": self.s_nick.text().strip(),
            "default_quality": self.s_quality.currentData(),
            "hide_nsfw": self.s_nsfw.isChecked(),
            "blocked_keywords": [k.strip() for k in self.s_keywords.text().split(",") if k.strip()],
            "blocklists": [x.strip() for x in self.s_lists.toPlainText().splitlines() if x.strip()],
            "tor_binary": self.s_tor_binary.text().strip(),
            "tor_control": self.s_tor_control.text().strip(),
            "relay_enabled": self.s_relay.isChecked(),
            "upnp": self.s_upnp.isChecked(),
            "lan_discovery": self.s_lan.isChecked(),
            "super_peer": self.s_super.currentData(),
            "listen_port": self.s_port.value(),
            "rtmp_port": self.s_rtmp_port.value(),
            "bootstrap": [x.strip() for x in self.s_boot.toPlainText().splitlines() if x.strip()],
            "low_quality": self.s_low.isChecked(),
            "low_quality_height": self.s_low_h.value(),
            "low_quality_kbps": self.s_low_kbps.value(),
            "vault_autolock_min": self.s_autolock.value(),
            "auto_download_mb": self.s_autodl.value(),
        }
        self.bridge.call("update_settings", values, on_done=self._saved, on_error=self._show_error)

    def _saved(self, restart) -> None:
        if restart:
            self.s_result.setText("Guardado. Algunos cambios se aplicarán al reiniciar el navegador.")
        else:
            self.s_result.setText("Guardado.")
        QTimer.singleShot(5000, lambda: self.s_result.setText(""))

    # ── Varios ───────────────────────────────────────────────────────────

    def _on_started(self) -> None:
        self._refresh_own()
        self._load_settings()
        self._render_rooms()

    def _on_failed(self, error: str) -> None:
        if hasattr(self, "rooms_info"):
            self.rooms_info.setText(f"No se pudo arrancar Katphi TV: {esc(error)}")

    def _show_error(self, err) -> None:
        QMessageBox.warning(self, "Katphi TV", str(err))
