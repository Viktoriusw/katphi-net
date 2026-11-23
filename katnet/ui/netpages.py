"""
Páginas comunes de la ventana de Katphi Net: Red y Ajustes.

Ajustes se compone de secciones: las comunes (General, Red) y las que
registra cada plugin instalado (TV, Bóveda y mensajes, Archivos).
"""
from __future__ import annotations

from katnet._tr import tr
from typing import Dict, List, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView,
                               QLabel, QLineEdit, QPlainTextEdit, QPushButton, QScrollArea,
                               QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .common import label
from .style import esc, fmt_kbps
from ..plus import FREE_MAX_BROADCAST_HEIGHT, FREE_MAX_FILE_BYTES, NAME as PLUS_NAME, PRICE as PLUS_PRICE, \
    WHERE as PLUS_WHERE, fmt_mb

P2P_NOTE = (
    tr("Katphi Net no tiene servidores: cada nodo reenvía datos a otros (vídeo de las salas, "
    "mensajes guardados en buzones, archivos). Este límite es lo máximo que tu conexión subirá.")
)

TOR_NOTE = (
    tr("Katphi Net funciona sobre la red Tor: tu nodo es un servicio onion y te conectas a los "
    "demás a través de Tor. Nadie en la red, ni otros usuarios, conoce tu IP. A cambio hay más "
    "retraso y menos ancho de banda por conexión.")
)


def page_header(title: str, subtitle: str = "") -> QWidget:
    header = QWidget()
    header.setObjectName("knHeader")
    hh = QHBoxLayout(header)
    hh.setContentsMargins(16, 12, 16, 12)
    hh.addWidget(label(title, "knTitle"))
    hh.addStretch()
    if subtitle:
        hh.addWidget(label(subtitle, "knMuted"))
    return header


def muted(text: str = "") -> QLabel:
    return label(text, "knMuted", wrap=True)


def scroll(widget: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setObjectName("knScroll")
    area.setWidgetResizable(True)
    area.setFrameShape(QScrollArea.NoFrame)
    widget.setObjectName("knBody")
    area.setWidget(widget)
    return area


def tor_text(tor: dict) -> str:
    state = tor.get("state")
    if state == "ready":
        return tr("Conectado · nadie en la red conoce tu IP")
    if state == "error":
        return f"Error: {tor.get('error', '')}"
    if state == "publishing":
        return tr("Publicando tu dirección onion…")
    if state in ("starting", "bootstrapping"):
        return tr("Conectando a Tor… {value} %", value=tor.get('progress', 0))
    return tr("Parado")


# ── Red ──────────────────────────────────────────────────────────────────

class NetworkPage(QWidget):
    def __init__(self, bridge, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(page_header("Red", tr("Sin servidores: tu nodo es parte de la red")))
        body = QWidget()
        b = QVBoxLayout(body)
        b.setContentsMargins(16, 12, 16, 12)
        g = QGroupBox(tr("Este nodo"))
        self.form = QFormLayout(g)
        self.labels: Dict[str, QLabel] = {}
        for key, text in (("tor", tr("Red Tor")), ("user_id", tr("Tu ID de usuario")), ("node_id", tr("ID del nodo")),
                          ("connections", tr("Conexiones")), ("dht_peers", tr("Nodos en la DHT")),
                          ("reach", tr("Desde Internet")), ("relay", "Relay"), ("super_peer", "Super-peer"),
                          ("traffic", tr("Tráfico")), ("rooms_online", tr("Salas en la red")),
                          ("features", tr("Plugins activos"))):
            lbl = QLabel("—")
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.labels[key] = lbl
            self.form.addRow(text, lbl)
        b.addWidget(g)

        gc = QGroupBox(tr("Conectar con otros usuarios"))
        gcv = QVBoxLayout(gc)
        gcv.addWidget(muted(
            tr("Para entrar en la red basta con la dirección de nodo de cualquier usuario conectado. "
            "Pásale la tuya o pídele la suya y pégala aquí. Desde ese nodo se encuentran los demás.")))
        ar = QHBoxLayout()
        self.my_addr = QLineEdit()
        self.my_addr.setReadOnly(True)
        self.my_addr.setPlaceholderText(tr("Disponible cuando Tor esté conectado"))
        copy_addr = QPushButton(tr("Copiar mi dirección"))
        copy_addr.clicked.connect(self._copy_addr)
        ar.addWidget(self.my_addr, 1)
        ar.addWidget(copy_addr)
        gcv.addLayout(ar)
        cr = QHBoxLayout()
        self.peer_addr = QLineEdit()
        self.peer_addr.setPlaceholderText("id@xxxx.onion:47100")
        self.peer_addr.returnPressed.connect(self._connect_peer)
        self.remember = QCheckBox(tr("Recordar"))
        self.remember.setToolTip(tr("Guardarlo como nodo de arranque para las próximas sesiones"))
        self.remember.setChecked(True)
        go = QPushButton(tr("Conectar"))
        go.clicked.connect(self._connect_peer)
        cr.addWidget(self.peer_addr, 1)
        cr.addWidget(self.remember)
        cr.addWidget(go)
        gcv.addLayout(cr)
        self.connect_msg = muted("")
        gcv.addWidget(self.connect_msg)
        b.addWidget(gc)

        g2 = QGroupBox(tr("Subida máxima"))
        g2v = QVBoxLayout(g2)
        row = QHBoxLayout()
        self.upload = QSpinBox()
        self.upload.setRange(0, 1_000_000)
        self.upload.setSingleStep(500)
        self.upload.setSuffix(tr(" kbps"))
        self.upload.setSpecialValueText(tr("Sin límite"))
        apply = QPushButton(tr("Aplicar"))
        apply.clicked.connect(lambda: bridge.call("update_settings", {"upload_kbps": self.upload.value()}))
        row.addWidget(self.upload, 1)
        row.addWidget(apply)
        g2v.addLayout(row)
        g2v.addWidget(muted(P2P_NOTE))
        b.addWidget(g2)
        b.addWidget(label(tr("Conexiones"), "knTitle"))
        self.peers = QTableWidget(0, 5)
        self.peers.setObjectName("knTable")
        self.peers.setHorizontalHeaderLabels([tr("Nodo"), tr("Dirección"), tr("Tipo"), tr("Bajada"), tr("Subida")])
        self.peers.verticalHeader().setVisible(False)
        self.peers.setEditTriggers(QTableWidget.NoEditTriggers)
        self.peers.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.peers.setMinimumHeight(180)
        b.addWidget(self.peers, 1)
        v.addWidget(scroll(body), 1)
        self._upload_set = False
        bridge.status_changed.connect(self._status)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh_peers)
        if bridge.last_status:
            self._status(bridge.last_status)

    def showEvent(self, e) -> None:
        self._refresh_peers()
        self.timer.start(4000)
        super().showEvent(e)

    def hideEvent(self, e) -> None:
        self.timer.stop()
        super().hideEvent(e)

    def _copy_addr(self) -> None:
        if self.my_addr.text():
            from PySide6.QtGui import QGuiApplication
            QGuiApplication.clipboard().setText(self.my_addr.text())

    def _connect_peer(self) -> None:
        entry = self.peer_addr.text().strip()
        if not entry:
            return
        self.connect_msg.setText(tr("Conectando… (por Tor puede tardar hasta un minuto)"))
        self.bridge.call("connect_peer", entry, self.remember.isChecked(),
                         on_done=lambda _r: (self.connect_msg.setText(tr("Conectado.")), self.peer_addr.clear()),
                         on_error=lambda e: self.connect_msg.setText(esc(str(e))))

    def _status(self, st: dict) -> None:
        L = self.labels
        if self.my_addr.text() != st.get("node_address", ""):
            self.my_addr.setText(st.get("node_address", ""))
        L["node_id"].setText(st.get("node_id", "")[:20] + "…")
        L["node_id"].setToolTip(st.get("node_id", ""))
        L["user_id"].setText(st.get("user_id", ""))
        rel = st.get("relayed_connections", 0)
        L["connections"].setText(f"{st.get('connections', 0)}" + (tr(" ({rel} vía relay)", rel=rel) if rel else ""))
        L["dht_peers"].setText(str(st.get("dht_peers", 0)))
        tor = st.get("tor")
        for key in ("reach", "relay"):
            self.form.setRowVisible(L[key], not tor)
        self.form.setRowVisible(L["tor"], bool(tor))
        if tor:
            L["tor"].setText(tor_text(tor))
            L["tor"].setToolTip(st.get("onion") or "")
        else:
            self._clear_status(st)
        for key in ("super_peer", "rooms_online"):
            self.form.setRowVisible(L[key], key in st)
        L["super_peer"].setText(tr("Sí") if st.get("super_peer") else tr("No"))
        L["rooms_online"].setText(str(st.get("rooms_online", 0)))
        L["traffic"].setText(tr("bajada {value} · subida {value2}", value=fmt_kbps(st.get('rx_kbps')), value2=fmt_kbps(st.get('tx_kbps'))))
        names = {"tv": "Katphi TV", "chat": "Katphi Chat", "files": "Katphi Files"}
        L["features"].setText(", ".join(names.get(f, f) for f in st.get("features", [])) or "—")
        if not self.upload.hasFocus() and not self._upload_set:
            self.upload.setValue(int(st.get("upload_limit_kbps", 0)))
            self._upload_set = True

    def _clear_status(self, st: dict) -> None:
        L = self.labels
        reach = st.get("reachable")
        ip = st.get("public_ip") or tr("desconocida")
        txt = {True: tr("Sí ({ip}:{value})", ip=ip, value=st.get('listen_port')), False: tr("No, detrás de NAT ({ip})", ip=ip),
               None: tr("Comprobando… ({ip})", ip=ip)}[reach]
        if st.get("upnp"):
            txt += " · UPnP"
        L["reach"].setText(txt)
        if st.get("relay_addrs"):
            L["relay"].setText(tr("Accesible a través de {count} relay(s)", count=len(st['relay_addrs'])))
        elif reach:
            L["relay"].setText(tr("Ofreciendo relay · {value} circuitos activos", value=st.get('relay_circuits', 0)))
        else:
            L["relay"].setText(tr("No hace falta") if reach is None else tr("Buscando relay…"))

    def _refresh_peers(self) -> None:
        if self.isVisible() and self.bridge.ready:
            self.bridge.call("peers", on_done=self._set_peers)

    def _set_peers(self, peers: List[dict]) -> None:
        t = self.peers
        t.setRowCount(len(peers))
        for i, p in enumerate(peers):
            kind = "relay" if p["relayed"] else (tr("saliente") if p["outbound"] else tr("entrante"))
            if p.get("super"):
                kind += " · super-peer"
            for j, val in enumerate([p["id"], p["addr"], kind, fmt_kbps(p["rx_kbps"]), fmt_kbps(p["tx_kbps"])]):
                t.setItem(i, j, QTableWidgetItem(str(val)))


# ── Ajustes ──────────────────────────────────────────────────────────────

class SettingsSection(QGroupBox):
    """Un grupo de la página de Ajustes. Los plugins registran las suyas."""

    def __init__(self, bridge, title: str, parent=None):
        super().__init__(title, parent)
        self.bridge = bridge
        self.form = QFormLayout(self)

    def fill(self, s: dict) -> None:
        pass

    def values(self) -> dict:
        return {}


class GeneralSection(SettingsSection):
    def __init__(self, bridge, parent=None):
        super().__init__(bridge, "General", parent)
        self.nick = QLineEdit()
        self.nick.setMaxLength(32)
        self.nick.setPlaceholderText(tr("cómo te ven los demás"))
        self.form.addRow(tr("Tu nombre"), self.nick)
        self.nick_hint = muted("")
        self.form.addRow("", self.nick_hint)
        idrow = QWidget()
        ih = QHBoxLayout(idrow)
        ih.setContentsMargins(0, 0, 0, 0)
        self.user_id = QLabel("—")
        self.user_id.setWordWrap(True)
        self.user_id.setTextInteractionFlags(Qt.TextSelectableByMouse)
        ih.addWidget(self.user_id, 1)
        copy = QPushButton(tr("Copiar"))
        copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(
            (self.bridge.last_status or {}).get("user_id", "")))
        ih.addWidget(copy, 0, Qt.AlignTop)
        self.form.addRow(tr("Tu ID de usuario"), idrow)
        self.form.addRow("", muted(tr("El ID es fijo: es tu identidad en Katphi Net. El nombre lo puedes "
                                   "cambiar cuando quieras; los demás lo ven junto a las primeras "
                                   "letras de tu ID (#XXXX) para no confundirte con otro.")))
        self.discoverable = QCheckBox(tr("Aparecer en el buscador de usuarios"))
        self.discoverable.setToolTip(tr("Publica tu nombre, tu ID y tu frase para que otros te encuentren. "
                                     "Desactivado, solo te encuentra quien ya tiene tu ID."))
        self.form.addRow("", self.discoverable)
        self.bio = QLineEdit()
        self.bio.setMaxLength(160)
        self.bio.setPlaceholderText(tr("frase de tu perfil (opcional)"))
        self.form.addRow(tr("Tu frase"), self.bio)
        self.plus = muted("")
        self.plus.setWordWrap(True)
        self.form.addRow(PLUS_NAME, self.plus)
        bridge.status_changed.connect(self._show_plus)
        self._show_plus(bridge.last_status or {})

    def _show_plus(self, st: dict) -> None:
        st = st or {}
        if st.get("user_id"):
            self.user_id.setText(st["user_id"])
            self.nick_hint.setText(tr("Te ven como: {value}  ·  #{value2}", value=st.get('nickname', ''), value2=st.get('user_tag', '')))
        active = bool(st.get("plus", self.bridge.plus))
        verified = bool(st.get("plus_verified"))
        self.plus.setText((tr("Activo y verificado.") if verified else
                           tr("Activo. Verificándolo con el servidor de Katphi (necesita la sesión "
                           "iniciada en el navegador).")) if active else
                          tr("No activo. Sin Plus puedes enviar archivos de hasta {value} y emitir en TV hasta {FREE_MAX_BROADCAST_HEIGHT}p. Con Plus ({PLUS_PRICE}) no hay límites y puedes crear grupos privados. {PLUS_WHERE}", value=fmt_mb(FREE_MAX_FILE_BYTES), FREE_MAX_BROADCAST_HEIGHT=FREE_MAX_BROADCAST_HEIGHT, PLUS_PRICE=PLUS_PRICE, PLUS_WHERE=PLUS_WHERE))

    def fill(self, s: dict) -> None:
        self.nick.setText(s.get("nickname", ""))
        self.discoverable.setChecked(bool(s.get("discoverable", False)))
        self.bio.setText(s.get("bio", ""))

    def values(self) -> dict:
        return {"nickname": self.nick.text().strip(), "discoverable": self.discoverable.isChecked(),
                "bio": self.bio.text().strip()[:160]}


class NetworkSection(SettingsSection):
    def __init__(self, bridge, parent=None):
        super().__init__(bridge, "Red", parent)
        f = self.form
        self.tor_info = muted(TOR_NOTE)
        self.tor_binary = QLineEdit()
        self.tor_binary.setPlaceholderText(tr("vacío = buscar «tor» en el sistema"))
        self.tor_control = QLineEdit()
        self.tor_control.setPlaceholderText(tr("opcional: 127.0.0.1:9051 de un Tor ya en marcha"))
        self.relay = QCheckBox(tr("Hacer de relay para nodos detrás de NAT"))
        self.upnp = QCheckBox(tr("Abrir el puerto en el router con UPnP"))
        self.lan = QCheckBox(tr("Buscar nodos en la red local"))
        self.fixed = QCheckBox(tr("Dirección fija (la misma en cada sesión)"))
        self.fixed.setToolTip(tr("Útil para que otros te usen como nodo de arranque. A cambio, "
                              "se puede reconocer a tu nodo entre sesiones."))
        self.port = QSpinBox()
        self.port.setRange(0, 65535)
        self.boot = QPlainTextEdit()
        self.boot.setPlaceholderText(tr("id@xxxx.onion:47100, uno por línea"))
        self.boot.setFixedHeight(70)
        f.addRow("", self.tor_info)
        f.addRow(tr("Programa tor"), self.tor_binary)
        f.addRow(tr("Tor existente"), self.tor_control)
        for cb in (self.relay, self.upnp, self.lan):
            f.addRow("", cb)
        f.addRow("", self.fixed)
        f.addRow(tr("Puerto P2P"), self.port)
        f.addRow(tr("Nodos de arranque"), self.boot)
        f.addRow("", muted(tr("En la red Tor se usan siempre los nodos oficiales de Katphi, además de los "
                           "que añadas aquí.")))

    def fill(self, s: dict) -> None:
        self.tor_binary.setText(s.get("tor_binary", ""))
        self.tor_control.setText(s.get("tor_control", ""))
        tor = s.get("network", "tor") == "tor"
        for w in (self.tor_info, self.tor_binary, self.tor_control):
            self.form.setRowVisible(w, tor)
        for w in (self.relay, self.upnp, self.lan):
            self.form.setRowVisible(w, not tor)
        self.relay.setChecked(s.get("relay_enabled", True))
        self.upnp.setChecked(s.get("upnp", True))
        self.lan.setChecked(s.get("lan_discovery", True))
        self.fixed.setChecked(bool(s.get("persistent_identity", False)))
        self.port.setValue(int(s.get("listen_port", 47100)))
        self.boot.setPlainText("\n".join(s.get("bootstrap", [])))

    def values(self) -> dict:
        return {"tor_binary": self.tor_binary.text().strip(),
                "tor_control": self.tor_control.text().strip(),
                "relay_enabled": self.relay.isChecked(), "upnp": self.upnp.isChecked(),
                "lan_discovery": self.lan.isChecked(), "listen_port": self.port.value(),
                "persistent_identity": self.fixed.isChecked(),
                "bootstrap": [x.strip() for x in self.boot.toPlainText().splitlines() if x.strip()]}


class SettingsPage(QWidget):
    def __init__(self, bridge, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.sections: Dict[str, SettingsSection] = {}
        self._loaded = False
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(page_header(tr("Ajustes")))
        body = QWidget()
        self.body = QVBoxLayout(body)
        self.body.setContentsMargins(16, 12, 16, 12)
        self.body.setSpacing(12)
        self.footer = QWidget()
        fl = QHBoxLayout(self.footer)
        fl.setContentsMargins(0, 0, 0, 0)
        save = QPushButton(tr("Guardar ajustes"))
        save.setProperty("role", "primary")
        save.clicked.connect(self.save)
        self.result = muted("")
        fl.addWidget(save)
        fl.addWidget(self.result, 1)
        self.body.addWidget(self.footer)
        self.body.addStretch()
        v.addWidget(scroll(body), 1)
        bridge.node_started.connect(self.reload)

    def set_sections(self, specs) -> None:
        """Pone las secciones registradas (en orden), creando o quitando las que cambien."""
        wanted = [s.key for s in specs]
        for key in [k for k in self.sections if k not in wanted]:
            w = self.sections.pop(key)
            self.body.removeWidget(w)
            w.deleteLater()
        for i, spec in enumerate(specs):
            w = self.sections.get(spec.key)
            if w is None:
                w = self.sections[spec.key] = spec.factory(self.bridge)
            self.body.removeWidget(w)
            self.body.insertWidget(i, w)
        self.reload()

    def reload(self) -> None:
        if self.bridge.ready:
            self.bridge.call("settings_dict", on_done=self._fill)

    def _fill(self, s: dict) -> None:
        for sec in self.sections.values():
            sec.fill(s)
        self._loaded = True

    def save(self) -> None:
        if not self._loaded:
            return
        values = {}
        for sec in self.sections.values():
            values.update(sec.values())
        self.bridge.call("update_settings", values, on_done=self._saved,
                         on_error=lambda e: self.result.setText(esc(str(e))))

    def _saved(self, restart: Optional[list]) -> None:
        self.result.setText(tr("Guardado. Algunos cambios se aplicarán al reiniciar el navegador.")
                            if restart else tr("Guardado."))
        QTimer.singleShot(5000, lambda: self.result.setText(""))
