"""
Páginas comunes de la ventana de Katphi Net: Red y Ajustes.

Ajustes se compone de secciones: las comunes (General, Red) y las que
registra cada plugin instalado (TV, Bóveda y mensajes, Archivos).
"""
from __future__ import annotations

from typing import Dict, List, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView,
                               QLabel, QLineEdit, QPlainTextEdit, QPushButton, QScrollArea,
                               QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .common import label
from .style import esc, fmt_kbps

P2P_NOTE = (
    "Katphi Net no tiene servidores: cada nodo reenvía datos a otros (vídeo de las salas, "
    "mensajes guardados en buzones, archivos). Este límite es lo máximo que tu conexión subirá."
)

TOR_NOTE = (
    "Katphi Net funciona sobre la red Tor: tu nodo es un servicio onion y te conectas a los "
    "demás a través de Tor. Nadie en la red, ni otros usuarios, conoce tu IP. A cambio hay más "
    "retraso y menos ancho de banda por conexión."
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
        return "Conectado · nadie en la red conoce tu IP"
    if state == "error":
        return f"Error: {tor.get('error', '')}"
    if state == "publishing":
        return "Publicando tu dirección onion…"
    if state in ("starting", "bootstrapping"):
        return f"Conectando a Tor… {tor.get('progress', 0)} %"
    return "Parado"


# ── Red ──────────────────────────────────────────────────────────────────

class NetworkPage(QWidget):
    def __init__(self, bridge, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(page_header("Red", "Sin servidores: tu nodo es parte de la red"))
        body = QWidget()
        b = QVBoxLayout(body)
        b.setContentsMargins(16, 12, 16, 12)
        g = QGroupBox("Este nodo")
        self.form = QFormLayout(g)
        self.labels: Dict[str, QLabel] = {}
        for key, text in (("tor", "Red Tor"), ("user_id", "Tu ID de usuario"), ("node_id", "ID del nodo"),
                          ("connections", "Conexiones"), ("dht_peers", "Nodos en la DHT"),
                          ("reach", "Desde Internet"), ("relay", "Relay"), ("super_peer", "Super-peer"),
                          ("traffic", "Tráfico"), ("rooms_online", "Salas en la red"),
                          ("features", "Plugins activos")):
            lbl = QLabel("—")
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.labels[key] = lbl
            self.form.addRow(text, lbl)
        b.addWidget(g)

        gc = QGroupBox("Conectar con otros usuarios")
        gcv = QVBoxLayout(gc)
        gcv.addWidget(muted(
            "Para entrar en la red basta con la dirección de nodo de cualquier usuario conectado. "
            "Pásale la tuya o pídele la suya y pégala aquí. Desde ese nodo se encuentran los demás."))
        ar = QHBoxLayout()
        self.my_addr = QLineEdit()
        self.my_addr.setReadOnly(True)
        self.my_addr.setPlaceholderText("Disponible cuando Tor esté conectado")
        copy_addr = QPushButton("Copiar mi dirección")
        copy_addr.clicked.connect(self._copy_addr)
        ar.addWidget(self.my_addr, 1)
        ar.addWidget(copy_addr)
        gcv.addLayout(ar)
        cr = QHBoxLayout()
        self.peer_addr = QLineEdit()
        self.peer_addr.setPlaceholderText("id@xxxx.onion:47100")
        self.peer_addr.returnPressed.connect(self._connect_peer)
        self.remember = QCheckBox("Recordar")
        self.remember.setToolTip("Guardarlo como nodo de arranque para las próximas sesiones")
        self.remember.setChecked(True)
        go = QPushButton("Conectar")
        go.clicked.connect(self._connect_peer)
        cr.addWidget(self.peer_addr, 1)
        cr.addWidget(self.remember)
        cr.addWidget(go)
        gcv.addLayout(cr)
        self.connect_msg = muted("")
        gcv.addWidget(self.connect_msg)
        b.addWidget(gc)

        g2 = QGroupBox("Subida máxima")
        g2v = QVBoxLayout(g2)
        row = QHBoxLayout()
        self.upload = QSpinBox()
        self.upload.setRange(0, 1_000_000)
        self.upload.setSingleStep(500)
        self.upload.setSuffix(" kbps")
        self.upload.setSpecialValueText("Sin límite")
        apply = QPushButton("Aplicar")
        apply.clicked.connect(lambda: bridge.call("update_settings", {"upload_kbps": self.upload.value()}))
        row.addWidget(self.upload, 1)
        row.addWidget(apply)
        g2v.addLayout(row)
        g2v.addWidget(muted(P2P_NOTE))
        b.addWidget(g2)
        b.addWidget(label("Conexiones", "knTitle"))
        self.peers = QTableWidget(0, 5)
        self.peers.setObjectName("knTable")
        self.peers.setHorizontalHeaderLabels(["Nodo", "Dirección", "Tipo", "Bajada", "Subida"])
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
        self.connect_msg.setText("Conectando… (por Tor puede tardar hasta un minuto)")
        self.bridge.call("connect_peer", entry, self.remember.isChecked(),
                         on_done=lambda _r: (self.connect_msg.setText("Conectado."), self.peer_addr.clear()),
                         on_error=lambda e: self.connect_msg.setText(esc(str(e))))

    def _status(self, st: dict) -> None:
        L = self.labels
        if self.my_addr.text() != st.get("node_address", ""):
            self.my_addr.setText(st.get("node_address", ""))
        L["node_id"].setText(st.get("node_id", "")[:20] + "…")
        L["node_id"].setToolTip(st.get("node_id", ""))
        L["user_id"].setText(st.get("user_id", ""))
        rel = st.get("relayed_connections", 0)
        L["connections"].setText(f"{st.get('connections', 0)}" + (f" ({rel} vía relay)" if rel else ""))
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
        L["super_peer"].setText("Sí" if st.get("super_peer") else "No")
        L["rooms_online"].setText(str(st.get("rooms_online", 0)))
        L["traffic"].setText(f"bajada {fmt_kbps(st.get('rx_kbps'))} · subida {fmt_kbps(st.get('tx_kbps'))}")
        names = {"tv": "Katphi TV", "chat": "Katphi Chat", "files": "Katphi Files"}
        L["features"].setText(", ".join(names.get(f, f) for f in st.get("features", [])) or "—")
        if not self.upload.hasFocus() and not self._upload_set:
            self.upload.setValue(int(st.get("upload_limit_kbps", 0)))
            self._upload_set = True

    def _clear_status(self, st: dict) -> None:
        L = self.labels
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

    def _refresh_peers(self) -> None:
        if self.isVisible() and self.bridge.ready:
            self.bridge.call("peers", on_done=self._set_peers)

    def _set_peers(self, peers: List[dict]) -> None:
        t = self.peers
        t.setRowCount(len(peers))
        for i, p in enumerate(peers):
            kind = "relay" if p["relayed"] else ("saliente" if p["outbound"] else "entrante")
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
        self.nick.setPlaceholderText("cómo te ven los demás")
        self.form.addRow("Tu nombre", self.nick)

    def fill(self, s: dict) -> None:
        self.nick.setText(s.get("nickname", ""))

    def values(self) -> dict:
        return {"nickname": self.nick.text().strip()}


class NetworkSection(SettingsSection):
    def __init__(self, bridge, parent=None):
        super().__init__(bridge, "Red", parent)
        f = self.form
        self.tor_info = muted(TOR_NOTE)
        self.tor_binary = QLineEdit()
        self.tor_binary.setPlaceholderText("vacío = buscar «tor» en el sistema")
        self.tor_control = QLineEdit()
        self.tor_control.setPlaceholderText("opcional: 127.0.0.1:9051 de un Tor ya en marcha")
        self.relay = QCheckBox("Hacer de relay para nodos detrás de NAT")
        self.upnp = QCheckBox("Abrir el puerto en el router con UPnP")
        self.lan = QCheckBox("Buscar nodos en la red local")
        self.fixed = QCheckBox("Dirección fija (la misma en cada sesión)")
        self.fixed.setToolTip("Útil para que otros te usen como nodo de arranque. A cambio, "
                              "se puede reconocer a tu nodo entre sesiones.")
        self.port = QSpinBox()
        self.port.setRange(0, 65535)
        self.boot = QPlainTextEdit()
        self.boot.setPlaceholderText("id@xxxx.onion:47100, uno por línea")
        self.boot.setFixedHeight(70)
        f.addRow("", self.tor_info)
        f.addRow("Programa tor", self.tor_binary)
        f.addRow("Tor existente", self.tor_control)
        for cb in (self.relay, self.upnp, self.lan):
            f.addRow("", cb)
        f.addRow("", self.fixed)
        f.addRow("Puerto P2P", self.port)
        f.addRow("Nodos de arranque", self.boot)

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
        v.addWidget(page_header("Ajustes"))
        body = QWidget()
        self.body = QVBoxLayout(body)
        self.body.setContentsMargins(16, 12, 16, 12)
        self.body.setSpacing(12)
        self.footer = QWidget()
        fl = QHBoxLayout(self.footer)
        fl.setContentsMargins(0, 0, 0, 0)
        save = QPushButton("Guardar ajustes")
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
        self.result.setText("Guardado. Algunos cambios se aplicarán al reiniciar el navegador."
                            if restart else "Guardado.")
        QTimer.singleShot(5000, lambda: self.result.setText(""))
