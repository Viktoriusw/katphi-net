"""
Ventana de reproducción de una sala: vídeo + chat + estado de la malla.

El flujo (H.264/AAC, lo que envía OBS) llega del servidor HTTP local del
nodo. Katphi no distribuye decodificadores H.264/AAC, así que se usan los del
sistema, igual que el reproductor integrado del navegador (native_player.py):

  - Linux: libmpv del sistema (paquete libmpv2), a través de native_player.
  - Windows/macOS: QtMultimedia con el backend nativo (Media Foundation /
    AVFoundation), que el navegador activa al arrancar.

Si libmpv no está, se intenta con QtMultimedia; si este tampoco puede
decodificar el vídeo, se explica qué instalar. Siempre quedan el reproductor
HTML (MSE) en una pestaña o mpv/VLC externos.

KATNET_PLAYER=qt fuerza QtMultimedia (tests).
"""
from __future__ import annotations

from katnet._tr import tr
import logging
import os
import shutil
import subprocess
import sys

from PySide6.QtCore import QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMenu, QMessageBox, QPushButton, QSlider,
                               QSplitter, QVBoxLayout, QWidget)

from katnet.ui.style import esc, fmt_duration, fmt_kbps, theme_colors, widget_qss

logger = logging.getLogger(__name__)

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
    from PySide6.QtMultimediaWidgets import QVideoWidget
    MULTIMEDIA = True
except Exception as e:     # pragma: no cover - depende de la instalación
    logger.warning(tr("QtMultimedia no disponible: %s"), e)
    MULTIMEDIA = False


def _native_player_module():
    """native_player del navegador (Katphi 3.6+), o None."""
    try:
        import native_player
    except Exception:
        return None
    return native_player


def _make_mpv(parent):
    """Motor libmpv del navegador (solo Linux), o None si no se puede usar."""
    if not sys.platform.startswith("linux") or os.environ.get("KATNET_PLAYER") == "qt":
        return None
    np = _native_player_module()
    if np is None or not hasattr(np, "_MpvBackend"):
        return None
    ok, reason = np.is_available()
    if not ok:
        logger.info(tr("Reproductor: libmpv no disponible (%s); se usa QtMultimedia"), reason)
        return None
    # yt-dlp se decide al crear libmpv y aquí nunca hace falta: solo se reproduce
    # el flujo local, y es un programa que saldría a Internet sin pasar por Tor
    page_urls = np.accepts_page_urls
    np.accepts_page_urls = lambda: False
    try:
        mpv = np._MpvBackend(parent)
    except Exception as e:
        logger.warning(tr("Reproductor: no se pudo iniciar libmpv: %s"), e)
        return None
    finally:
        np.accepts_page_urls = page_urls
    # En directo: al acabarse el flujo hay que reconectar, no quedarse en el
    # último fotograma
    mpv._set("keep-open", "no")
    if not _lock_down_mpv(np, mpv):
        logger.warning(tr("Reproductor: no se pudo restringir libmpv; no se usa"))
        mpv.shutdown()
        return None
    return mpv


# Solo MP4: sin esto, libmpv detecta el formato por el contenido y una lista de
# reproducción le haría conectarse a otra dirección fuera de Tor. El flujo ya
# viene validado por el nodo; esta es una segunda barrera independiente.
MPV_LOCKDOWN = {"demuxer": "lavf", "demuxer-lavf-format": "mov", "load-unsafe-playlists": "no"}


def _lock_down_mpv(np, mpv) -> bool:
    for name, value in MPV_LOCKDOWN.items():
        err = np._libmpv.mpv_set_property_string(mpv.handle, name.encode(), value.encode())
        if err < 0:
            logger.warning(tr("libmpv rechazó %s=%s (%s)"), name, value, err)
            return False
    return True


def decoder_hint() -> str:
    np = _native_player_module()
    hint = np.install_hint() if np is not None else ""
    if not hint and sys.platform.startswith("linux"):
        hint = tr("Instala libmpv desde tu distribución (Debian/Ubuntu: sudo apt install libmpv2).")
    return hint


def external_players():
    out = []
    for label, exe in (("mpv", "mpv"), ("VLC", "vlc")):
        path = shutil.which(exe)
        if path:
            out.append((label, path))
    return out


class PlayerWindow(QWidget):
    closed = Signal(str)

    def __init__(self, bridge, room_id: str, title: str = "", own: bool = False,
                 open_url=None, parent=None):
        super().__init__(parent, Qt.Window)
        self.bridge = bridge
        self.room_id = room_id
        self.title = title or room_id[:8]
        self.own = own
        self.open_url = open_url
        self.info: dict = {}
        self.quality = "auto"
        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.timeout.connect(self._reload)
        self._msg_ids = {}
        self._rejected = False
        self.setWindowTitle(tr("{title} — Katphi TV", title=self.title))
        self.resize(1280, 760)
        self._build()
        bridge.chat_event.connect(self._on_chat_event)
        bridge.status_changed.connect(self._on_status)
        self._apply_style()

    # ── Interfaz ─────────────────────────────────────────────────────────

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        split = QSplitter(Qt.Horizontal)
        root.addWidget(split)

        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(10, 10, 6, 10)
        top = QHBoxLayout()
        self.live_lbl = QLabel(tr("EN DIRECTO"))
        self.live_lbl.setProperty("role", "live")
        self.title_lbl = QLabel(esc(self.title))
        self.title_lbl.setProperty("role", "title")
        self.viewers_lbl = QLabel("")
        self.viewers_lbl.setProperty("role", "muted")
        top.addWidget(self.live_lbl)
        top.addWidget(self.title_lbl, 1)
        top.addWidget(self.viewers_lbl)
        lv.addLayout(top)

        self.mpv = _make_mpv(self)
        self.player = None
        self._decoder_missing = False
        if self.mpv is not None:
            self.video = self.mpv.widget()
            self.video.setMinimumSize(320, 180)
            self.mpv.errorOccurred.connect(self._on_mpv_error)
            self.mpv.finished.connect(self._on_mpv_finished)
            self.mpv.positionChanged.connect(self._on_mpv_position)
            lv.addWidget(self.video, 1)
        elif MULTIMEDIA:
            self.video = QVideoWidget()
            self.video.setStyleSheet("QWidget { background: #000; }")
            self.player = QMediaPlayer(self)
            self.audio = QAudioOutput(self)
            self.player.setAudioOutput(self.audio)
            self.player.setVideoOutput(self.video)
            self.player.errorOccurred.connect(self._on_error)
            self.player.mediaStatusChanged.connect(self._on_media_status)
            lv.addWidget(self.video, 1)
        else:
            self.video = QLabel(tr("QtMultimedia no está disponible en esta instalación.\n"
                                "Usa «Abrir en pestaña» o un reproductor externo."))
            self.video.setAlignment(Qt.AlignCenter)
            self.video.setStyleSheet("QWidget { background: #000; color: #ccc; }")
            lv.addWidget(self.video, 1)

        controls = QHBoxLayout()
        self.state_lbl = QLabel(tr("Conectando con la sala…"))
        self.state_lbl.setProperty("role", "muted")
        controls.addWidget(self.state_lbl, 1)
        if self.mpv is not None or self.player is not None:
            self.mute_btn = QPushButton(tr("Silenciar"))
            self.mute_btn.setCheckable(True)
            self.mute_btn.toggled.connect(self._set_muted)
            controls.addWidget(self.mute_btn)
            self.volume = QSlider(Qt.Horizontal)
            self.volume.setRange(0, 100)
            self.volume.setValue(80)
            self.volume.setFixedWidth(100)
            self.volume.valueChanged.connect(self._set_volume)
            self._set_volume(80)
            controls.addWidget(self.volume)
        self.quality_box = QComboBox()
        self.quality_box.addItem(tr("Calidad automática"), "auto")
        self.quality_box.addItem(tr("Original"), "src")
        self.quality_box.addItem(tr("Baja (480p)"), "low")
        self.quality_box.currentIndexChanged.connect(self._on_quality)
        controls.addWidget(self.quality_box)
        full = QPushButton(tr("Pantalla completa"))
        full.clicked.connect(self._toggle_fullscreen)
        controls.addWidget(full)
        more = QPushButton(tr("Abrir en…"))
        menu = QMenu(more)
        if self.open_url:
            menu.addAction(tr("Pestaña del navegador (MSE)"), self._open_tab)
        for label, exe in external_players():
            menu.addAction(label, lambda e=exe: self._open_external(e))
        menu.addAction(tr("Copiar URL del flujo"), self._copy_url)
        menu.addAction(tr("Copiar ID de la sala"), lambda: QGuiApplication.clipboard().setText(self.room_id))
        more.setMenu(menu)
        controls.addWidget(more)
        lv.addLayout(controls)
        self.stats_lbl = QLabel("")
        self.stats_lbl.setProperty("role", "muted")
        lv.addWidget(self.stats_lbl)
        split.addWidget(left)

        right = QWidget()
        right.setMinimumWidth(260)
        rv = QVBoxLayout(right)
        rv.setContentsMargins(6, 10, 10, 10)
        chat_title = QLabel(tr("Chat de la sala"))
        chat_title.setProperty("role", "title")
        rv.addWidget(chat_title)
        self.chat = QListWidget()
        self.chat.setWordWrap(True)
        self.chat.setContextMenuPolicy(Qt.CustomContextMenu)
        self.chat.customContextMenuRequested.connect(self._chat_menu)
        rv.addWidget(self.chat, 1)
        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText(tr("Escribe un mensaje…"))
        self.input.setMaxLength(500)
        self.input.returnPressed.connect(self._send)
        send = QPushButton(tr("Enviar"))
        send.setProperty("role", "primary")
        send.clicked.connect(self._send)
        row.addWidget(self.input, 1)
        row.addWidget(send)
        rv.addLayout(row)
        hint = QLabel(tr("Los mensajes van firmados con una clave solo de esta sala y viajan por la red P2P."))
        hint.setProperty("role", "muted")
        hint.setWordWrap(True)
        rv.addWidget(hint)
        split.addWidget(right)
        split.setStretchFactor(0, 4)
        split.setStretchFactor(1, 1)
        split.setSizes([960, 320])

        esc_action = QAction(self)
        esc_action.setShortcut(QKeySequence(Qt.Key_Escape))
        esc_action.triggered.connect(lambda: self.showNormal() if self.isFullScreen() else None)
        self.addAction(esc_action)
        f_action = QAction(self)
        f_action.setShortcut(QKeySequence(Qt.Key_F11))
        f_action.triggered.connect(self._toggle_fullscreen)
        self.addAction(f_action)

    def _apply_style(self) -> None:
        c = theme_colors()
        self.setStyleSheet(f"QWidget {{ background: {c['surface_0']}; color: {c['text_primary']}; }}"
                           + widget_qss(c))

    # ── Reproducción ─────────────────────────────────────────────────────

    def start(self, quality: str = "auto") -> None:
        self.quality = quality
        self.state_lbl.setText(tr("Buscando la sala en la red…"))
        self.bridge.call("watch", self.room_id, quality, on_done=self._on_watch,
                         on_error=self._on_watch_error)
        self.bridge.call("chat_history", self.room_id, on_done=self._load_history)

    def _on_watch(self, info: dict) -> None:
        self.info = info
        if info.get("title"):
            self.title = info["title"]
            self.title_lbl.setText(esc(self.title))
            self.setWindowTitle(tr("{title} — Katphi TV", title=self.title))
        if not info.get("found"):
            self.state_lbl.setText(tr("La sala no aparece en el directorio; probando por su ID…"))
        else:
            self.state_lbl.setText(tr("Uniéndose a la malla de espectadores…"))
        self._reload()

    def _on_watch_error(self, err) -> None:
        self.state_lbl.setText(tr("No se pudo entrar en la sala: {err}", err=err))

    def _set_muted(self, muted: bool) -> None:
        if self.mpv is not None:
            self.mpv.set_muted(muted)
        elif self.player is not None:
            self.audio.setMuted(muted)
        self.mute_btn.setText(tr("Activar sonido") if muted else tr("Silenciar"))

    def _set_volume(self, value: int) -> None:
        if self.mpv is not None:
            self.mpv.set_volume(value)
        elif self.player is not None:
            self.audio.setVolume(value / 100)

    def _reload(self) -> None:
        url = self.info.get("url")
        if not url or self._rejected:
            return
        if self.mpv is not None:
            self.mpv.play(url)
            return
        if self.player is None:
            return
        self.player.stop()
        self.player.setSource(QUrl())
        self.player.setSource(QUrl(url))
        self.player.play()

    def _on_error(self, error, text="") -> None:
        if self.player is None or error == QMediaPlayer.NoError:
            return
        text = text or self.player.errorString()
        logger.info(tr("Reproductor: %s"), text)
        low = text.lower()
        if "decoder" in low or "codec" in low:
            # QtMultimedia sin H.264 (builds sin códecs patentados): reintentar
            # no sirve de nada hasta que haya un decodificador en el sistema
            if not self._decoder_missing:
                self._decoder_missing = True
                hint = decoder_hint()
                self.state_lbl.setText(
                    tr("Este equipo no tiene un decodificador de vídeo H.264 que Katphi pueda usar.")
                    + (f"\n{hint}" if hint else "")
                    + tr("\nMientras tanto puedes usar «Abrir en…»."))
                self.state_lbl.setWordWrap(True)
            return
        self.state_lbl.setText(tr("Esperando vídeo… (reintentando)"))
        self._retry.start(3000)

    def _on_mpv_error(self, text: str) -> None:
        logger.info(tr("Reproductor (libmpv): %s"), text)
        self.state_lbl.setText(tr("Esperando vídeo… (reintentando)"))
        self._retry.start(3000)

    def _on_mpv_finished(self) -> None:
        self.state_lbl.setText(tr("Reconectando…"))
        self._retry.start(1500)

    def _on_mpv_position(self, _seconds: float) -> None:
        if self.state_lbl.text() != tr("En directo"):
            self.state_lbl.setText(tr("En directo"))

    def _on_media_status(self, status) -> None:
        if status in (QMediaPlayer.EndOfMedia, QMediaPlayer.InvalidMedia):
            self.state_lbl.setText(tr("Reconectando…"))
            self._retry.start(1500)
        elif status in (QMediaPlayer.BufferedMedia, QMediaPlayer.LoadedMedia):
            self.state_lbl.setText(tr("En directo"))
        elif status == QMediaPlayer.StalledMedia:
            self.state_lbl.setText(tr("Cargando…"))

    def _on_quality(self) -> None:
        q = self.quality_box.currentData()
        if q != self.quality:
            self.start(q)

    def _toggle_fullscreen(self) -> None:
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    def _open_tab(self) -> None:
        url = self.info.get("watch_url")
        if url and self.open_url:
            self.open_url(url)

    def _open_external(self, exe: str) -> None:
        url = self.info.get("url")
        if not url:
            return
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
        try:
            args = [exe, url]
            if os.path.basename(exe).lower().startswith("mpv"):
                args[1:1] = ["--demuxer=lavf", "--demuxer-lavf-format=mov", "--ytdl=no"]
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
        except Exception as e:
            QMessageBox.warning(self, tr("Katphi TV"), tr("No se pudo abrir el reproductor: {e}", e=e))

    def _copy_url(self) -> None:
        if self.info.get("url"):
            QGuiApplication.clipboard().setText(self.info["url"])

    # ── Estado ───────────────────────────────────────────────────────────

    def _block_playback(self) -> None:
        """El emisor envía datos que no son vídeo: se corta y se explica."""
        self._rejected = True
        self._retry.stop()
        if self.mpv is not None:
            self.mpv._command("stop")
        elif self.player is not None:
            self.player.stop()
        self.state_lbl.setWordWrap(True)
        self.state_lbl.setText(tr("Sala bloqueada por seguridad: su emisor envía datos que no son "
                               "vídeo. No se ha reproducido nada y no se reenvía a otros."))

    def _on_status(self, st: dict) -> None:
        if self.room_id in st.get("rejected_rooms", {}):
            if not self._rejected:
                self._block_playback()
            return
        bc = st.get("broadcasts", {}).get(self.room_id)
        watching = st.get("watching", {}).get(self.room_id, {})
        sw = None
        if watching:
            sw = next(iter(watching.values()))
        elif bc:
            sw = bc.get("swarm")
        if bc:
            self.viewers_lbl.setText(tr("{value} espectadores · {value2}", value=bc.get('viewers', 0), value2=fmt_duration(bc.get('started'))))
        if not sw:
            return
        parts = [tr("Calidad: {value}", value='original' if sw['rendition'] == 'src' else tr('baja')),
                 f"{fmt_kbps(sw.get('bitrate_kbps'))}"]
        if sw.get("source"):
            parts.append(tr("origen · {value} vecinos directos", value=sw['neighbours']))
        else:
            dist = sw.get("dist", 255)
            parts.append(tr("sin camino al emisor") if dist >= 255 else tr("{dist} saltos del emisor", dist=dist))
            parts.append(tr("{value} vecinos", value=sw['neighbours']))
            if sw.get("buffer_pieces") is not None:
                parts.append(tr("búfer {value} trozos", value=sw['buffer_pieces']))
        parts.append(tr("bajada {value} · subida {value2}", value=fmt_kbps(sw.get('rx_kbps')), value2=fmt_kbps(sw.get('tx_kbps'))))
        if sw.get("super_peer"):
            parts.append("super-peer")
        self.stats_lbl.setText(" · ".join(parts))

    # ── Chat ─────────────────────────────────────────────────────────────

    def _load_history(self, msgs) -> None:
        for m in msgs or []:
            self._add_message(m)

    def _on_chat_event(self, room_id: str, event: str, data) -> None:
        if room_id != self.room_id:
            return
        if event == "message":
            self._add_message(data)
        elif event == "delete":
            item = self._msg_ids.get(data.get("id"))
            if item is not None:
                item.setText(tr("(mensaje borrado por un moderador)"))
                item.setForeground(Qt.gray)
        elif event == "system":
            self._add_system(data.get("text", ""))
        elif event == "ban":
            self._add_system(tr("Un usuario ha sido baneado."))

    def _add_message(self, m: dict) -> None:
        if m.get("id") in self._msg_ids:
            return
        badge = tr("[emisor] ") if m.get("owner") else ("[mod] " if m.get("mod") else "")
        text = tr("(mensaje borrado)") if m.get("deleted") else m.get("text", "")
        item = QListWidgetItem(f"{badge}{m.get('nick') or m.get('author_short')}: {text}")
        item.setData(Qt.UserRole, m)
        item.setToolTip(tr("ID de usuario: {value}", value=m.get('author_short')))
        c = theme_colors()
        if m.get("owner"):
            item.setForeground(QColor(c["warning"]))
        elif m.get("mod"):
            item.setForeground(QColor(c["accent"]))
        self.chat.addItem(item)
        self._msg_ids[m.get("id")] = item
        while self.chat.count() > 400:
            old = self.chat.takeItem(0)
            data = old.data(Qt.UserRole) or {}
            self._msg_ids.pop(data.get("id"), None)
        self.chat.scrollToBottom()

    def _add_system(self, text: str) -> None:
        item = QListWidgetItem(text)
        item.setForeground(Qt.gray)
        self.chat.addItem(item)
        self.chat.scrollToBottom()

    def _send(self) -> None:
        text = self.input.text().strip()
        if not text:
            return
        self.input.clear()
        self.bridge.call("send_chat", self.room_id, text)

    def _chat_menu(self, pos) -> None:
        item = self.chat.itemAt(pos)
        if item is None:
            return
        m = item.data(Qt.UserRole)
        if not m:
            return
        menu = QMenu(self)
        menu.addAction(tr("Copiar mensaje"), lambda: QGuiApplication.clipboard().setText(m.get("text", "")))
        menu.addAction(tr("Ocultar a este usuario (solo para mí)"),
                       lambda: self.bridge.call("blocklist_user", m["author"]))
        node = self.bridge.node
        can_mod = False
        try:
            from katnet.identity import parse_key
            can_mod = bool(node and node.chat.can_moderate(parse_key(self.room_id)))
        except Exception:
            pass
        if can_mod:
            menu.addSeparator()
            menu.addAction(tr("Borrar mensaje"), lambda: self.bridge.call("chat_delete", self.room_id, m["id"]))
            menu.addAction(tr("Banear 10 minutos"),
                           lambda: self.bridge.call("chat_ban", self.room_id, m["author"], 600))
            menu.addAction(tr("Banear para siempre"),
                           lambda: self.bridge.call("chat_ban", self.room_id, m["author"], 0))
            if self.own:
                menu.addAction(tr("Nombrar moderador"),
                               lambda: self.bridge.call("chat_add_mod", self.room_id, m["author"]))
        menu.exec(self.chat.mapToGlobal(pos))

    # ── Cierre ───────────────────────────────────────────────────────────

    def closeEvent(self, event) -> None:
        self._retry.stop()
        if self.mpv is not None:
            self.mpv.shutdown()
        if self.player is not None:
            self.player.stop()
            self.player.setSource(QUrl())
        try:
            self.bridge.chat_event.disconnect(self._on_chat_event)
            self.bridge.status_changed.disconnect(self._on_status)
        except (RuntimeError, TypeError):
            pass
        if not self.own:
            self.bridge.call("stop_watching", self.room_id)
        self.closed.emit(self.room_id)
        super().closeEvent(event)
