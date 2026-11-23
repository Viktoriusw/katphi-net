"""
Katphi Files sobre el nodo común de Katphi Net.

Funciona solo (envía archivos del disco y guarda lo recibido en una carpeta)
y, si Katphi Chat está instalado, se integra con él: adjuntos en los
mensajes, envío desde la bóveda y descargas guardadas cifradas en ella.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import List, Optional

from katnet.feature import Feature
from katnet.plus import FREE_MAX_FILE_BYTES

from .files import FileService, VaultUnavailable

logger = logging.getLogger(__name__)


def default_downloads_dir() -> Path:
    home = Path.home()
    for name in ("Downloads", tr("Descargas")):
        if (home / name).is_dir():
            return home / name / "Katphi"
    if sys.platform.startswith("linux"):
        xdg = os.environ.get("XDG_DOWNLOAD_DIR")
        if xdg:
            return Path(xdg) / "Katphi"
    return home / "Downloads" / "Katphi"


class FilesFeature(Feature):
    name = "files"
    live_settings = ("auto_download_mb", "files_dir")

    def attach(self, node) -> None:
        super().attach(node)
        self.files = FileService(node.host, node.users, node.data_dir, self.downloads_dir)
        self.files.auto_download = max(0, int(node.settings.auto_download_mb)) * 1024 * 1024
        self.files.plus_ticket = node.plus_ticket
        self.on_plus(node.plus)
        self.files.listeners.append(lambda ev, data: node.emit("net", {"event": ev, "data": data}))
        self._chat = None

    def downloads_dir(self) -> Path:
        d = (self.node.settings.files_dir or "").strip()
        return Path(d).expanduser() if d else default_downloads_dir()

    async def start(self) -> None:
        self.node.users.start()
        self.files.start()

    async def stop(self) -> None:
        self.files.stop()

    def on_plus(self, active: bool) -> None:
        # Sin Katphi Net Plus: archivos de hasta FREE_MAX_FILE_BYTES
        self.files.max_share_size = None if active else FREE_MAX_FILE_BYTES

    def status(self) -> dict:
        return {"files_max_bytes": self.files.max_share_size}

    def on_settings(self, values: dict) -> None:
        self.files.auto_download = max(0, int(self.node.settings.auto_download_mb)) * 1024 * 1024

    # ── Integración con Katphi Chat ──────────────────────────────────────

    def on_feature_added(self, feature) -> None:
        if feature.name == "chat":
            self._chat = feature
            self.files.attach_chat(feature.vault, feature.messenger)
            feature.vault_listeners.append(self._on_vault)

    def on_feature_removed(self, feature) -> None:
        if feature is self._chat:
            self._chat = None
            self.files.detach_chat()

    def _on_vault(self, what: str) -> None:
        if self._chat is not None:
            self.files.vault = self._chat.vault
        self.files.on_vault_event("locked" if what == "replaced" else what)

    # ── API para la interfaz ─────────────────────────────────────────────

    def files_info(self) -> dict:
        return {"downloads_dir": str(self.downloads_dir()), "chat": self._chat is not None,
                "vault": self.files.vault_ready, "user_id": self.node.profile()["user_id"]}

    def transfers(self) -> List[dict]:
        return self.files.list_transfers() if self.files.active else []

    def download_file(self, conv_id: str, msg_id: str, folder: Optional[str] = None) -> dict:
        return self.files.download(conv_id, msg_id, folder)

    def transfer_pause(self, xfer: str) -> None:
        self.files.pause(xfer)

    def transfer_resume(self, xfer: str) -> None:
        self.files.resume(xfer)

    def transfer_cancel(self, xfer: str) -> None:
        self.files.cancel(xfer)

    def transfers_clear(self) -> None:
        self.files.clear_finished()

    async def send_files(self, user_id: str, paths: Optional[List[str]] = None,
                         fids: Optional[List[str]] = None, note: str = "") -> List[dict]:
        return await self.files.send_to_user(user_id, paths, fids, note)

    def file_offers(self) -> List[dict]:
        return self.files.offers()

    def sent_files(self) -> List[dict]:
        return self.files.sent_offers()

    def accept_offer(self, oid: str, target: str = "folder") -> dict:
        return self.files.accept_offer(oid, target)

    def decline_offer(self, oid: str) -> None:
        self.files.decline_offer(oid)

    def cancel_sent(self, oid: str) -> None:
        self.files.cancel_sent(oid)

    def block_sender(self, user_id: str) -> None:
        self.files.block_sender(user_id)

    def recent_peers(self) -> List[dict]:
        return self.files.recent_peers()

    async def open_received(self, xfer: str) -> str:
        """Ruta local de un archivo recibido (de la carpeta o descifrado de la bóveda)."""
        t = self.files.transfers.get(xfer)
        if t is None or t.r["state"] != "done":
            raise ValueError(tr("la descarga no ha terminado"))
        if t.r.get("target") == "vault":
            if not self.files.vault_ready:
                raise VaultUnavailable(tr("abre la bóveda para ver el archivo"))
            return await asyncio.get_running_loop().run_in_executor(
                None, self.files.vault.open_temp, t.r["vault_id"])
        return t.r.get("path", "")
