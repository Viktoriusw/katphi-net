"""
Katphi Net Plus: el nivel de pago sobre Katphi Net (que es gratuito).

Katphi TV, Chat y Files son gratis. Con Plus se desbloquean funciones extra
(grupos privados, archivos grandes, emisión en alta calidad...). El navegador
sabe si la cuenta tiene la licencia ``katphi_net_plus`` y se lo pasa al nodo
(``NetNode.set_plus``); cada módulo aplica sus límites en ``on_plus``.

Mientras no haya tickets firmados por el servidor, el límite lo aplica el
propio cliente (igual que el resto de licencias del navegador).
"""
from __future__ import annotations

LICENSE_ID = "katphi_net_plus"
NAME = "Katphi Net Plus"
PRICE = "5 € al mes"
# Dónde se contrata (se muestra junto a cada límite)
WHERE = "Se contrata en katphi.com, en el panel de tu cuenta (Tu plan)."

# Sin Plus
FREE_MAX_FILE_BYTES = 100 * 1024 * 1024      # archivo más grande que se puede enviar
FREE_MAX_BROADCAST_HEIGHT = 720              # resolución máxima de emisión en TV


class PlusRequired(PermissionError):
    """La acción necesita Katphi Net Plus."""

    def __init__(self, what: str):
        super().__init__(f"{what} necesita {NAME}. {WHERE}")
        self.what = what


def fmt_mb(n: int) -> str:
    return f"{n // (1024 * 1024)} MB"
