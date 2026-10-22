"""
Puente entre la interfaz Qt (hilo principal) y el nodo (su propio hilo asyncio).

- ``call(nombre, *args, on_done=..., on_error=...)`` ejecuta un método del
  TVNode en su bucle y entrega el resultado en el hilo de Qt.
- Los eventos del nodo (salas, chat, estado...) llegan como señales Qt.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, Qt, Signal

from ..core.node import NodeThread, TVNode

logger = logging.getLogger(__name__)


class NodeBridge(QObject):
    rooms_changed = Signal(object)          # list[dict]
    status_changed = Signal(object)         # dict
    chat_event = Signal(str, str, object)   # sala, evento, datos
    broadcast_changed = Signal(object)      # dict
    watch_changed = Signal(object)          # dict
    net_event = Signal(str, object)         # bóveda, mensajería, archivos
    node_started = Signal()
    node_failed = Signal(str)
    _deliver = Signal(object, object, object, object)   # on_done, on_error, resultado, error
    _started = Signal(str)

    def __init__(self, data_dir: Optional[Path] = None, parent=None):
        super().__init__(parent)
        self.data_dir = data_dir
        self.thread: Optional[NodeThread] = None
        self.ready = False
        self.last_status: dict = {}
        self.last_rooms: list = []
        self._deliver.connect(self._on_deliver, Qt.QueuedConnection)
        self._started.connect(self._on_started, Qt.QueuedConnection)

    @property
    def node(self) -> Optional[TVNode]:
        return self.thread.node if self.thread else None

    def start(self) -> None:
        """Arranca el nodo sin bloquear la interfaz."""
        if self.thread is not None:
            return

        def factory():
            node = TVNode(self.data_dir)
            node.listeners.append(self._on_event)
            return node

        self.thread = NodeThread(factory)

        def boot():
            try:
                self.thread.start()
                self._started.emit("")
            except Exception as e:
                self._started.emit(str(e) or type(e).__name__)

        threading.Thread(target=boot, name="katphi-tv-boot", daemon=True).start()

    def _on_started(self, error: str) -> None:
        if error:
            self.node_failed.emit(error)
            return
        self.ready = True
        self.node_started.emit()
        self.call("list_rooms", on_done=self._set_rooms)
        self.call("status", on_done=self._set_status)

    def _set_rooms(self, rooms) -> None:
        self.last_rooms = rooms
        self.rooms_changed.emit(rooms)

    def _set_status(self, status) -> None:
        self.last_status = status
        self.status_changed.emit(status)

    def stop(self) -> None:
        if self.thread is not None:
            thread, self.thread = self.thread, None
            self.ready = False
            thread.stop()

    def call(self, method: str, *args, on_done: Optional[Callable] = None,
             on_error: Optional[Callable] = None, **kwargs) -> None:
        if not self.ready or self.node is None:
            if on_error:
                on_error(RuntimeError("Katphi TV todavía está arrancando"))
            return
        fn = getattr(self.node, method)
        if method not in ("status", "peers", "transfers"):
            self.node.touch()       # actividad del usuario (bloqueo automático de la bóveda)
        fut = self.thread.call(fn, *args, **kwargs)

        def done(f):
            try:
                res, err = f.result(), None
            except BaseException as e:
                res, err = None, e
            self._deliver.emit(on_done, on_error, res, err)

        fut.add_done_callback(done)

    def _on_deliver(self, on_done, on_error, result, error) -> None:
        if error is not None:
            if on_error:
                on_error(error)
            else:
                logger.warning("Katphi TV: %s", error)
            return
        if on_done:
            on_done(result)

    def _on_event(self, event: str, data) -> None:
        """Se ejecuta en el hilo del nodo: solo emite señales (thread-safe)."""
        if event == "rooms":
            self.last_rooms = data
            self.rooms_changed.emit(data)
        elif event == "status":
            self.last_status = data
            self.status_changed.emit(data)
        elif event == "chat":
            self.chat_event.emit(data["room_id"], data["event"], data["data"])
        elif event == "broadcast":
            self.broadcast_changed.emit(data)
        elif event == "watch":
            self.watch_changed.emit(data)
        elif event == "net":
            self.net_event.emit(data["event"], data["data"])
