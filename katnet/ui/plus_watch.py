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

import logging
import os
import sys
from datetime import datetime, timezone

from PySide6.QtCore import QObject, QTimer

from ..plus import LICENSE_ID

logger = logging.getLogger(__name__)

CHECK_MS = 60_000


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
        logger.exception("No se pudo leer la licencia de Katphi Net Plus")
        return False


class PlusWatch(QObject):
    def __init__(self, runtime):
        super().__init__(runtime)
        self.runtime = runtime
        self.timer = QTimer(self)
        self.timer.setInterval(CHECK_MS)
        self.timer.timeout.connect(self.check)
        self.timer.start()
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
        self.runtime.set_plus(browser_has_plus())


def ensure_watch(runtime) -> None:
    if getattr(runtime, "plus_watch", None) is None:
        runtime.plus_watch = PlusWatch(runtime)
    else:
        runtime.plus_watch.check()
