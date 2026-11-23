"""
Katphi Net Plus: el nivel de pago sobre Katphi Net (que es gratuito).

Katphi TV, Chat y Files son gratis. Con Plus se desbloquean funciones extra
(grupos privados, archivos grandes, emisión en alta calidad...). El navegador
sabe si la cuenta tiene la licencia ``katphi_net_plus`` y se lo pasa al nodo
(``NetNode.set_plus``); cada módulo aplica sus límites en ``on_plus``.

Para que los demás lo comprueben, el servidor de Katphi firma "a ciegas" un
ticket para cada clave propia (la de usuario y la de cada sala de TV; ver
plus_ticket.py). Los clientes oficiales rechazan los grupos privados, los
archivos de más de 100 MB y las emisiones de más de 720p que no lo lleven.
"""
from __future__ import annotations

from katnet._tr import tr
LICENSE_ID = "katphi_net_plus"
NAME = "Katphi Net Plus"
PRICE = tr("5 € al mes")
# Dónde se contrata (se muestra junto a cada límite)
WHERE = tr("Se contrata en katphi.com, en el panel de tu cuenta (Tu plan).")

# Sin Plus
FREE_MAX_FILE_BYTES = 100 * 1024 * 1024      # archivo más grande que se puede enviar
FREE_MAX_BROADCAST_HEIGHT = 720              # resolución máxima de emisión en TV


class PlusRequired(PermissionError):
    """La acción necesita Katphi Net Plus."""

    def __init__(self, what: str):
        super().__init__(f"{what} necesita {NAME}. {WHERE}")
        self.what = what


class PlusUnverified(PlusRequired):
    """Hay Plus en la cuenta, pero todavía no hay ticket firmado para esta clave:
    los demás nodos no lo aceptarían."""

    def __init__(self, what: str):
        PermissionError.__init__(
            self, tr("{what}: {NAME} está activo, pero aún no se ha verificado con el servidor de Katphi. Espera un minuto (con la sesión iniciada en el navegador) y vuelve a intentarlo.", what=what, NAME=NAME))
        self.what = what


def fmt_mb(n: int) -> str:
    return f"{n // (1024 * 1024)} MB"
