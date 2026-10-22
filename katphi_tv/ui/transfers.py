"""Transferencias de archivos en curso (entrantes y servidas)."""
from __future__ import annotations

from typing import Dict, List

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QListWidget, QListWidgetItem, QProgressBar,
                               QVBoxLayout, QWidget)

from . import icons
from .common import EmptyState, IconButton, IconLabel, label
from .style import fmt_size

STATE_TEXT = {"queued": "En cola", "downloading": "Descargando", "paused": "En pausa",
              "error": "Error", "done": "En tu bóveda", "serving": "Compartiendo"}


class TransferRow(QWidget):
    def __init__(self, page: "TransfersPage", t: dict, parent=None):
        super().__init__(parent)
        self.page = page
        h = QHBoxLayout(self)
        h.setContentsMargins(14, 8, 14, 8)
        h.setSpacing(12)
        self.icon = IconLabel("download", 22, "accent")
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
        self.toggle = IconButton("pause", "Pausar", self._toggle)
        self.cancel = IconButton("close", "Cancelar", lambda: page.bridge.call("transfer_cancel", self.t["xfer"]))
        h.addWidget(self.toggle)
        h.addWidget(self.cancel)
        self.update_t(t)

    def update_t(self, t: dict) -> None:
        self.t = t
        out = t.get("direction") == "out"
        self.icon.set_icon_name("upload" if out else "download")
        self.name.setText(t.get("name", ""))
        state = t.get("state", "")
        if out:
            self.meta.setText(f"Compartido {fmt_size(t.get('sent', 0))} · {fmt_size(t.get('speed', 0))}/s")
            self.bar.hide()
            self.toggle.hide()
            self.cancel.hide()
            return
        pct = t.get("progress", 0)
        parts = [STATE_TEXT.get(state, state), f"{pct * 100:.0f} % de {fmt_size(t.get('size', 0))}"]
        if state == "downloading":
            parts.append(f"{fmt_size(t.get('speed', 0))}/s")
        if t.get("from"):
            parts.append("de " + t["from"])
        if t.get("error"):
            parts.append(t["error"])
        self.meta.setText(" · ".join(parts))
        self.bar.setValue(int(pct * 1000))
        self.bar.setVisible(state != "done")
        self.toggle.setVisible(state in ("queued", "downloading", "paused", "error"))
        self.toggle.set_icon_name("pause" if state in ("queued", "downloading") else "play")
        self.toggle.setToolTip("Pausar" if state in ("queued", "downloading") else "Reanudar")
        self.cancel.setVisible(state != "done")

    def _toggle(self) -> None:
        method = "transfer_pause" if self.t.get("state") in ("queued", "downloading") else "transfer_resume"
        self.page.bridge.call(method, self.t["xfer"])


class TransfersPage(QWidget):
    def __init__(self, bridge, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.rows: Dict[str, QListWidgetItem] = {}
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        header = QWidget()
        header.setObjectName("knHeader")
        hh = QHBoxLayout(header)
        hh.setContentsMargins(16, 12, 16, 12)
        hh.addWidget(label("Transferencias", "knTitle"))
        hh.addStretch()
        hh.addWidget(label("Los archivos recibidos se guardan cifrados en tu bóveda.", "knMuted"))
        v.addWidget(header)
        self.list = QListWidget()
        self.list.setObjectName("knList")
        self.list.setFocusPolicy(Qt.NoFocus)
        v.addWidget(self.list, 1)
        self.empty = EmptyState("transfer", "Sin transferencias",
                                "Cuando envíes o recibas archivos en una conversación, aparecerán aquí.")
        v.addWidget(self.empty, 1)
        bridge.net_event.connect(self._on_event)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.reload)

    def showEvent(self, e) -> None:
        self.reload()
        self.timer.start(2000)
        super().showEvent(e)

    def hideEvent(self, e) -> None:
        self.timer.stop()
        super().hideEvent(e)

    def reload(self) -> None:
        self.bridge.call("transfers", on_done=self._fill)

    def _on_event(self, event: str, data) -> None:
        if event in ("transfer", "transfers") and self.isVisible():
            self.reload()

    def _fill(self, transfers: List[dict]) -> None:
        seen = set()
        for t in sorted(transfers, key=lambda t: (t.get("direction") == "out", t.get("name", ""))):
            key = t.get("direction", "in") + t["xfer"]
            seen.add(key)
            item = self.rows.get(key)
            if item is None:
                item = QListWidgetItem()
                item.setSizeHint(QSize(10, 74))
                self.list.addItem(item)
                self.list.setItemWidget(item, TransferRow(self, t))
                self.rows[key] = item
            else:
                self.list.itemWidget(item).update_t(t)
        for key in [k for k in self.rows if k not in seen]:
            self.list.takeItem(self.list.row(self.rows.pop(key)))
        self.list.setVisible(bool(self.rows))
        self.empty.setVisible(not self.rows)
