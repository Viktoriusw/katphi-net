"""
Módulos de producto sobre el nodo común (Katphi TV, Chat, Files).

Cada plugin premium aporta un Feature. Todos comparten un único NetNode por
proceso (una sola identidad, una sola conexión a Tor), da igual cuántos
plugins de Katphi Net estén instalados.

El nodo delega en los módulos los métodos que no tiene: la interfaz llama a
``node.create_room(...)`` o ``node.vault_info()`` sin saber qué módulo los
implementa.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, List

if TYPE_CHECKING:
    from .node import NetNode


class Feature:
    name = ""
    # Ajustes que se aplican en caliente (el resto necesita reiniciar)
    live_settings: Iterable[str] = ()

    def __init__(self) -> None:
        self.node: "NetNode" = None  # type: ignore[assignment]

    def attach(self, node: "NetNode") -> None:
        """Crea los servicios del módulo (se llama dentro del bucle del nodo)."""
        self.node = node

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def status(self) -> dict:
        """Campos que se añaden al estado del nodo."""
        return {}

    def caps(self) -> dict:
        """Capacidades que se anuncian a los demás nodos."""
        return {}

    def settings_extra(self) -> dict:
        return {}

    def on_settings(self, values: dict) -> None:
        pass

    def on_nick(self, nick: str) -> None:
        pass

    def on_plus(self, active: bool) -> None:
        """Ha cambiado Katphi Net Plus (``self.node.plus``): aplicar o quitar límites."""

    def plus_keys(self) -> list:
        """Claves propias (bytes) que necesitan un ticket de Katphi Net Plus."""
        return []

    def on_plus_tickets(self) -> None:
        """Han llegado tickets Plus nuevos (``self.node.plus_ticket(clave)``)."""

    def tick(self, n: int) -> None:
        """Mantenimiento periódico (cada 30 s)."""

    def on_feature_added(self, feature: "Feature") -> None:
        """Otro módulo se ha unido al nodo (para integrarse con él)."""

    def on_feature_removed(self, feature: "Feature") -> None:
        pass


def feature_names(features: Iterable[Feature]) -> List[str]:
    return [f.name for f in features]
