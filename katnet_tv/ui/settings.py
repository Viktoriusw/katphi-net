"""Secciones de Ajustes de Katphi TV (se añaden a la página común de Ajustes)."""
from __future__ import annotations

from katnet._tr import tr
from PySide6.QtWidgets import QCheckBox, QComboBox, QLineEdit, QPlainTextEdit, QSpinBox

from katnet.ui.netpages import SettingsSection, muted


class TVContentSection(SettingsSection):
    def __init__(self, bridge, parent=None):
        super().__init__(bridge, tr("TV: reproducción y contenido"), parent)
        f = self.form
        self.quality = QComboBox()
        for text, val in ((tr("Automática"), "auto"), ("Original", "src"), (tr("Baja"), "low")):
            self.quality.addItem(text, val)
        self.nsfw = QCheckBox(tr("Ocultar salas para adultos (+18)"))
        self.keywords = QLineEdit()
        self.keywords.setPlaceholderText(tr("palabras separadas por comas"))
        self.lists = QPlainTextEdit()
        self.lists.setPlaceholderText(tr("Una por línea: https://…/lista.json#clave_del_firmante"))
        self.lists.setFixedHeight(70)
        f.addRow(tr("Calidad por defecto"), self.quality)
        f.addRow("", self.nsfw)
        f.addRow(tr("Ocultar títulos con"), self.keywords)
        f.addRow(tr("Listas de bloqueo"), self.lists)
        f.addRow("", muted(tr("Las salas bloqueadas no se muestran ni se reenvían a otros nodos. "
                           "Las listas comunitarias se actualizan cada 6 horas.")))

    def fill(self, s: dict) -> None:
        self.quality.setCurrentIndex(max(0, self.quality.findData(s.get("default_quality", "auto"))))
        self.nsfw.setChecked(s.get("hide_nsfw", True))
        self.keywords.setText(", ".join(s.get("blocked_keywords", [])))
        self.lists.setPlainText("\n".join(s.get("blocklists", [])))

    def values(self) -> dict:
        return {"default_quality": self.quality.currentData(), "hide_nsfw": self.nsfw.isChecked(),
                "blocked_keywords": [k.strip() for k in self.keywords.text().split(",") if k.strip()],
                "blocklists": [x.strip() for x in self.lists.toPlainText().splitlines() if x.strip()]}


class TVBroadcastSection(SettingsSection):
    def __init__(self, bridge, parent=None):
        super().__init__(bridge, tr("TV: emisión y reparto"), parent)
        f = self.form
        self.super = QComboBox()
        for text, val in ((tr("Automático"), "auto"), (tr("Siempre"), "on"), (tr("Nunca"), "off")):
            self.super.addItem(text, val)
        self.rtmp_port = QSpinBox()
        self.rtmp_port.setRange(0, 65535)
        self.low = QCheckBox(tr("Generar calidad baja con ffmpeg (si está instalado)"))
        self.low_h = QSpinBox()
        self.low_h.setRange(144, 1080)
        self.low_h.setSuffix(" p")
        self.low_kbps = QSpinBox()
        self.low_kbps.setRange(200, 5000)
        self.low_kbps.setSuffix(tr(" kbps"))
        self.ffmpeg = muted("")
        f.addRow("Super-peer", self.super)
        f.addRow(tr("Puerto RTMP (OBS)"), self.rtmp_port)
        f.addRow("", self.low)
        f.addRow(tr("Altura"), self.low_h)
        f.addRow(tr("Bitrate"), self.low_kbps)
        f.addRow("", self.ffmpeg)

    def fill(self, s: dict) -> None:
        self.super.setCurrentIndex(max(0, self.super.findData(s.get("super_peer", "auto"))))
        self.rtmp_port.setValue(int(s.get("rtmp_port", 1935)))
        self.low.setChecked(s.get("low_quality", True))
        self.low_h.setValue(int(s.get("low_quality_height", 480)))
        self.low_kbps.setValue(int(s.get("low_quality_kbps", 900)))
        self.ffmpeg.setText(tr("ffmpeg encontrado.") if s.get("_ffmpeg") else
                            tr("ffmpeg no está instalado: solo se emitirá la calidad original."))

    def values(self) -> dict:
        return {"super_peer": self.super.currentData(), "rtmp_port": self.rtmp_port.value(),
                "low_quality": self.low.isChecked(), "low_quality_height": self.low_h.value(),
                "low_quality_kbps": self.low_kbps.value()}
