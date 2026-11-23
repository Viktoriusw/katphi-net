"""
Puente entre la interfaz Qt (hilo principal) y el nodo (su propio hilo asyncio).

- ``call(nombre, *args, on_done=..., on_error=...)`` ejecuta un método del
  NetNode (o de uno de sus módulos) en su bucle y entrega el resultado en el
  hilo de Qt.
- Los eventos del nodo (salas, chat, estado...) llegan como señales Qt.
- Los módulos de producto (TV, Chat, Files) se añaden con ``add_feature``,
  antes o después de arrancar el nodo: cada plugin aporta el suyo.
"""
from __future__ import annotations

from katnet._tr import tr
import logging
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QObject, Qt, Signal

from ..node import NetNode, NodeThread

logger = logging.getLogger(__name__)


class FeatureMissing(RuntimeError):
    pass


class NodeBridge(QObject):
    rooms_changed = Signal(object)          # list[dict]
    status_changed = Signal(object)         # dict
    chat_event = Signal(str, str, object)   # sala, evento, datos
    broadcast_changed = Signal(object)      # dict
    watch_changed = Signal(object)          # dict
    net_event = Signal(str, object)         # bóveda, mensajería, archivos
    features_changed = Signal(object)       # list[str]
    node_started = Signal()
    node_failed = Signal(str)
    _deliver = Signal(object, object, object, object)   # on_done, on_error, resultado, error
    _started = Signal(str)
    _features = Signal(object)

    def __init__(self, data_dir: Optional[Path] = None, parent=None):
        super().__init__(parent)
        self.data_dir = data_dir
        self.thread: Optional[NodeThread] = None
        self.ready = False
        self.last_status: dict = {}
        self.last_rooms: list = []
        self.features: List[str] = []
        self.plus = False               # Katphi Net Plus según el navegador
        self._factories: Dict[str, Callable] = {}
        self._lock = threading.Lock()
        self._in_node: set = set()
        self._deliver.connect(self._on_deliver, Qt.QueuedConnection)
        self._started.connect(self._on_started, Qt.QueuedConnection)
        self._features.connect(self._set_features, Qt.QueuedConnection)

    @property
    def node(self) -> Optional[NetNode]:
        return self.thread.node if self.thread else None

    def has(self, feature: str) -> bool:
        return feature in self.features

    # ── Módulos ──────────────────────────────────────────────────────────

    def add_feature(self, name: str, factory: Callable) -> None:
        """Añade un módulo (lo crea ``factory`` dentro del hilo del nodo)."""
        with self._lock:
            self._factories[name] = factory
            pending = self.ready and name not in self._in_node
            if pending:
                self._in_node.add(name)
        if pending:
            self.call("add_feature", factory)

    def remove_feature(self, name: str) -> None:
        with self._lock:
            self._factories.pop(name, None)
            present = name in self._in_node
            self._in_node.discard(name)
        if present and self.ready:
            self.call("remove_feature", name)

    @property
    def wanted(self) -> List[str]:
        return list(self._factories)

    # ── Ciclo de vida ────────────────────────────────────────────────────

    def start(self) -> None:
        """Arranca el nodo sin bloquear la interfaz."""
        if self.thread is not None:
            return

        def factory():
            with self._lock:
                specs = list(self._factories.items())
                self._in_node = {name for name, _ in specs}
            node = NetNode(self.data_dir, features=[f for _, f in specs])
            node.listeners.append(self._on_event)
            return node

        self.thread = NodeThread(factory)

        def boot():
            try:
                self.thread.start()
                self._started.emit("")
            except Exception as e:
                self._started.emit(str(e) or type(e).__name__)

        threading.Thread(target=boot, name="katnet-boot", daemon=True).start()

    def _on_started(self, error: str) -> None:
        if error:
            self.node_failed.emit(error)
            return
        self.ready = True
        # Plugins cargados mientras arrancaba el nodo
        with self._lock:
            late = [(n, f) for n, f in self._factories.items() if n not in self._in_node]
            self._in_node |= {n for n, _ in late}
        for _name, factory in late:
            self.call("add_feature", factory)
        self._set_features(self.node.feature_list())
        if self.plus:
            self.call("set_plus", True)
        self.node_started.emit()
        if self.has("tv"):
            self.call("list_rooms", on_done=self._set_rooms)
        self.call("status", on_done=self._set_status)

    def set_plus(self, active: bool) -> None:
        """Katphi Net Plus activo o no (se aplica al nodo en cuanto arranca)."""
        self.plus = bool(active)
        if self.ready:
            self.call("set_plus", self.plus)

    def _set_features(self, features) -> None:
        self.features = list(features or [])
        self.features_changed.emit(self.features)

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
                on_error(RuntimeError(tr("Katphi Net todavía está arrancando")))
            return
        try:
            fn = getattr(self.node, method)
        except AttributeError:
            err = FeatureMissing(tr("esta función necesita otro plugin de Katphi Net ({method})", method=method))
            if on_error:
                on_error(err)
            else:
                logger.warning(tr("Katphi Net: %s"), err)
            return
        if method not in ("status", "peers", "transfers", "set_plus", "plus_ticket_needs",
                          "add_plus_tickets"):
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
                logger.warning(tr("Katphi Net: %s"), error)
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
        elif event == "features":
            self._features.emit(list(data))
