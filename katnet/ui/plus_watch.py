"""
Vigilancia de la licencia de Katphi Net Plus en el navegador.

Lee las licencias que el navegador ya tiene cargadas (``backend_integration``)
sin hacer peticiones de red desde el hilo de la interfaz, y avisa al runtime
cuando cambia: al iniciar o cerrar sesión, al renovarse o caducar la
licencia, y cada minuto por si acaso.

Solo hay una vigilancia por proceso aunque estén instalados los tres plugins
(se guarda en el runtime).
"""
from __future__ import annotations

from katnet._tr import tr
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone

from PySide6.QtCore import QObject, QTimer, Signal

from .. import plus_ticket
from ..identity import unb64
from ..plus import LICENSE_ID

logger = logging.getLogger(__name__)

CHECK_MS = 60_000
TICKET_RETRY_S = 10 * 60          # tras un fallo al pedir tickets
TICKET_BATCH = 8                  # claves por petición (límite del servidor)


def _expired(expires_at) -> bool:
    if not expires_at:
        return False                    # sin fecha = de por vida
    try:
        when = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return True
    now = datetime.now(when.tzinfo or None) if when.tzinfo else datetime.now()
    return now >= when


def dev_override():
    """KATNET_PLUS=1/0 fuerza Plus, solo ejecutando desde el código fuente con KATPHI_DEV=1."""
    if getattr(sys, "frozen", False) or os.environ.get("KATPHI_DEV") != "1":
        return None
    value = os.environ.get("KATNET_PLUS")
    if value in ("0", "1"):
        return value == "1"
    return None


def browser_has_plus() -> bool:
    forced = dev_override()
    if forced is not None:
        return forced
    try:
        from backend_integration import backend_integration as bi
    except Exception:
        return False
    try:
        # Sin llamar a is_authenticated(): puede renovar el token por red.
        if not getattr(bi, "current_user", None) or not getattr(bi, "access_token", None):
            return False
        lic = (getattr(bi, "plugin_licenses", None) or {}).get(LICENSE_ID)
        if lic is None or not getattr(lic, "is_licensed", False):
            return False
        return not _expired(getattr(lic, "expires_at", None))
    except Exception:
        logger.exception(tr("No se pudo leer la licencia de Katphi Net Plus"))
        return False


class TicketFetcher(QObject):
    """Pide al servidor de Katphi los tickets Plus que necesita el nodo.

    Las claves salen cegadas (plus_ticket.blind): el servidor comprueba que la
    cuenta tiene Plus y las firma sin poder ver cuáles son. La red va en un hilo
    aparte con la sesión del navegador (backend_integration)."""

    done = Signal(object)

    def __init__(self, runtime):
        super().__init__(runtime)
        self.runtime = runtime
        self.busy = False
        self.next_try = 0.0
        self.done.connect(self._deliver)

    def maybe_fetch(self) -> None:
        bridge = self.runtime.bridge
        if self.busy or time.time() < self.next_try or not getattr(bridge, "ready", False):
            return
        self.busy = True
        bridge.call("plus_ticket_needs", on_done=self._got_needs, on_error=self._failed)

    def _failed(self, _err) -> None:
        self.busy = False

    def _got_needs(self, needs) -> None:
        if not needs:
            self.busy = False
            return
        threading.Thread(target=self._fetch, args=(list(needs),), daemon=True,
                         name="katnet-plus-tickets").start()

    def _fetch(self, needs) -> None:
        try:
            from backend_integration import backend_integration as bi
            r = bi._make_request("GET", "/katnet/ticket/key")
            if not r.success or not isinstance(r.data, dict):
                raise RuntimeError(r.message or tr("sin certificado"))
            cert = r.data["cert"]
            tickets = {}
            for i in range(0, len(needs), TICKET_BATCH):
                part = needs[i:i + TICKET_BATCH]
                states = [plus_ticket.blind(cert, unb64(k)) for k in part]
                r = bi._make_request("POST", "/katnet/ticket",
                                     json={"kid": cert["kid"], "blinded": [b for b, _ in states]})
                if not r.success or not isinstance(r.data, dict):
                    raise RuntimeError(r.message or f"error {r.status_code}")
                for k, (_b, st), sig in zip(part, states, r.data.get("signatures", [])):
                    tickets[k] = plus_ticket.unblind(st, sig)
            self.done.emit(tickets)
        except Exception as e:
            logger.warning(tr("No se pudieron obtener los tickets de Katphi Net Plus: %s"), e)
            self.done.emit(None)

    def _deliver(self, tickets) -> None:
        self.busy = False
        if not tickets:
            self.next_try = time.time() + TICKET_RETRY_S
            return
        self.next_try = 0.0
        self.runtime.bridge.call("add_plus_tickets", tickets)


class PlusWatch(QObject):
    def __init__(self, runtime):
        super().__init__(runtime)
        self.runtime = runtime
        self.timer = QTimer(self)
        self.timer.setInterval(CHECK_MS)
        self.timer.timeout.connect(self.check)
        self.timer.start()
        self.tickets = TicketFetcher(runtime)
        self._connect_backend()
        self.check()

    def _connect_backend(self) -> None:
        try:
            from backend_integration import backend_integration as bi
        except Exception:
            return
        for name in ("login_successful", "plugins_loaded", "license_expired", "license_renewed",
                     "session_restore_failed"):
            sig = getattr(bi, name, None)
            if sig is not None:
                try:
                    # Diferido: las licencias se cargan justo después de estas señales
                    sig.connect(lambda *_a: QTimer.singleShot(1500, self.check))
                except Exception:
                    pass

    def check(self) -> None:
        active = browser_has_plus()
        self.runtime.set_plus(active)
        if active:
            # Diferido: set_plus llega al nodo antes de preguntarle qué le falta
            QTimer.singleShot(2000, self.tickets.maybe_fetch)


def ensure_watch(runtime) -> None:
    if getattr(runtime, "plus_watch", None) is None:
        runtime.plus_watch = PlusWatch(runtime)
    else:
        runtime.plus_watch.check()
