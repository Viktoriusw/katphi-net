"""
API de Katphi Net (bóveda, mensajería y archivos) para la interfaz.

TVNode hereda de NetApi. Todos los métodos se ejecutan en el bucle del nodo
(la interfaz los llama a través de NodeThread/NodeBridge). Las operaciones
de disco pesadas (importar, exportar, abrir) van a un executor.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import List, Optional

from .files import FileService
from .identity import b32
from .mailbox import MailboxService
from .messenger import Messenger
from .vault import Vault, VaultLocked

logger = logging.getLogger(__name__)


class NetApi:
    """Se mezcla en TVNode; usa self.host, self.dht, self.pubsub, self.settings..."""

    def _build_net(self) -> None:
        self.vault = Vault(self._vault_path())
        self.mailbox = MailboxService(self.host, self.dht)
        self.messenger = Messenger(self.host, self.dht, self.pubsub, self.mailbox, self.vault,
                                   self.user_key)
        self.messenger.nick = self.chat.nick
        self.files = FileService(self.host, self.vault, self.messenger)
        self.files.auto_download = max(0, int(self.settings.auto_download_mb)) * 1024 * 1024
        self.messenger.listeners.append(lambda ev, data: self.emit("net", {"event": ev, "data": data}))
        self.files.listeners.append(lambda ev, data: self.emit("net", {"event": ev, "data": data}))
        self.vault.listeners.append(self._on_vault_event)
        self.last_ui_activity = time.monotonic()

    def _vault_path(self) -> Path:
        return Path(self.settings.vault_dir).expanduser() if self.settings.vault_dir \
            else self.data_dir / "vault"

    def _on_vault_event(self, what: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Viene de un executor (crear/abrir la bóveda): al bucle del nodo
            loop = getattr(self, "_loop", None)
            if loop is not None:
                loop.call_soon_threadsafe(self._on_vault_event, what)
            return
        if what == "unlocked":
            self.messenger.start()
            self.files.start()
        elif what == "locked":
            self.files.stop()
            self.messenger.stop()
        self.emit("net", {"event": "vault", "data": self.vault_info()})

    def touch(self) -> None:
        """La interfaz avisa de actividad (para el bloqueo automático)."""
        self.last_ui_activity = time.monotonic()

    def _autolock_check(self) -> None:
        minutes = int(self.settings.vault_autolock_min or 0)
        if minutes and self.vault.unlocked and \
                time.monotonic() - self.last_ui_activity > minutes * 60:
            logger.info("Bóveda bloqueada por inactividad")
            self.vault_lock()

    # ── Bóveda ───────────────────────────────────────────────────────────

    def vault_info(self) -> dict:
        info = self.vault.info()
        info["autolock_min"] = self.settings.vault_autolock_min
        return info

    async def vault_create(self, passphrase: str, quota_mb: int, path: str = "") -> dict:
        if path:
            target = Path(path).expanduser()
            if target != self._vault_path():
                self.settings.update({"vault_dir": str(target)})
                self.vault = Vault(target)
                self.vault.listeners.append(self._on_vault_event)
                self.messenger.vault = self.vault
                self.files.vault = self.vault
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.vault.create, passphrase, int(quota_mb) * 1024 * 1024)
        self._on_vault_event("unlocked")
        return self.vault_info()

    async def vault_unlock(self, passphrase: str) -> dict:
        await asyncio.get_running_loop().run_in_executor(None, self.vault.unlock, passphrase)
        self._on_vault_event("unlocked")
        self.touch()
        return self.vault_info()

    def vault_lock(self) -> None:
        self.vault.lock()

    async def vault_change_passphrase(self, old: str, new: str) -> None:
        await asyncio.get_running_loop().run_in_executor(None, self.vault.change_passphrase, old, new)

    def vault_set_quota(self, quota_mb: int) -> dict:
        self.vault.set_quota(int(quota_mb) * 1024 * 1024)
        return self.vault_info()

    def vault_list(self, folder: str = "/") -> dict:
        return self.vault.listdir(folder)

    def vault_folders(self) -> List[str]:
        return self.vault.all_folders()

    def vault_search(self, text: str) -> List[dict]:
        return self.vault.search(text)

    async def vault_import(self, paths: List[str], folder: str = "/") -> List[dict]:
        loop = asyncio.get_running_loop()
        out = []
        for p in paths:
            vf = await loop.run_in_executor(None, self.vault.import_file, p, folder)
            out.append(vf.to_dict())
        return out

    async def vault_export(self, fid: str, dest: str) -> str:
        return await asyncio.get_running_loop().run_in_executor(None, self.vault.export_file, fid, dest)

    async def vault_open(self, fid: str) -> str:
        return await asyncio.get_running_loop().run_in_executor(None, self.vault.open_temp, fid)

    def vault_delete(self, fids: List[str]) -> None:
        for fid in fids:
            self.vault.delete(fid)

    def vault_rename(self, fid: str, name: str) -> dict:
        return self.vault.rename(fid, name).to_dict()

    def vault_move(self, fids: List[str], folder: str) -> None:
        for fid in fids:
            self.vault.move(fid, folder)

    def vault_mkdir(self, folder: str) -> str:
        return self.vault.mkdir(folder)

    def vault_rmdir(self, folder: str) -> None:
        self.vault.rmdir(folder)

    def vault_rename_folder(self, folder: str, name: str) -> str:
        return self.vault.rename_folder(folder, name)

    # ── Perfil y contactos ───────────────────────────────────────────────

    def profile(self) -> dict:
        return {"user_id": b32(self.user_key.public), "nick": self.chat.nick,
                "online": bool(self.host.listen_addrs()), "vault": self.vault_info()}

    def _require_messenger(self) -> Messenger:
        if not self.messenger.active:
            raise VaultLocked("abre la bóveda para usar la mensajería")
        return self.messenger

    def contacts(self) -> List[dict]:
        return self._require_messenger().contacts()

    async def add_contact(self, user_id: str, alias: str = "") -> dict:
        return await self._require_messenger().add_contact(user_id, alias)

    def remove_contact(self, user_id: str) -> None:
        self._require_messenger().remove_contact(user_id)

    def block_user(self, user_id: str, blocked: bool = True) -> None:
        self._require_messenger().set_blocked(user_id, blocked)

    # ── Conversaciones ───────────────────────────────────────────────────

    def conversations(self) -> List[dict]:
        return self._require_messenger().conversations()

    def messages(self, conv_id: str, limit: int = 80, before: Optional[int] = None) -> List[dict]:
        return self._require_messenger().messages(conv_id, limit, before)

    def open_dm(self, user_id: str) -> dict:
        return self._require_messenger().open_dm(user_id)

    def accept_request(self, conv_id: str) -> None:
        self._require_messenger().accept_request(conv_id)

    async def send_message(self, conv_id: str, text: str, reply: Optional[str] = None) -> dict:
        return await self._require_messenger().send_text(conv_id, text, reply)

    async def send_file(self, conv_id: str, fid: Optional[str] = None, path: Optional[str] = None,
                        caption: str = "") -> dict:
        return await self._require_messenger().send_file(conv_id, fid, path, caption)

    async def edit_message(self, conv_id: str, mid: str, text: str) -> None:
        await self._require_messenger().edit_message(conv_id, mid, text)

    async def delete_message(self, conv_id: str, mid: str, for_all: bool = True) -> None:
        await self._require_messenger().delete_message(conv_id, mid, for_all)

    def mark_read(self, conv_id: str) -> None:
        self._require_messenger().mark_read(conv_id)

    def delete_conversation(self, conv_id: str) -> None:
        self._require_messenger().delete_conversation(conv_id)

    # ── Grupos ───────────────────────────────────────────────────────────

    async def create_group(self, name: str, members: List[str], kind: str = "group",
                           about: str = "") -> dict:
        return await self._require_messenger().create_group(name, members, kind, about)

    def group_info(self, gid: str) -> dict:
        return self._require_messenger().group_info(gid)

    async def group_add(self, gid: str, user_ids: List[str]) -> List[str]:
        return await self._require_messenger().group_add(gid, user_ids)

    async def group_remove(self, gid: str, user_id: str) -> None:
        await self._require_messenger().group_remove(gid, user_id)

    async def group_set_role(self, gid: str, user_id: str, role: str) -> None:
        await self._require_messenger().group_set_role(gid, user_id, role)

    async def group_update(self, gid: str, name: Optional[str] = None, about: Optional[str] = None,
                           invite: Optional[str] = None) -> None:
        await self._require_messenger().group_update(gid, name, about, invite)

    async def group_leave(self, gid: str) -> None:
        await self._require_messenger().group_leave(gid)

    def invite_link(self, gid: str) -> str:
        return self._require_messenger().create_invite_link(gid)

    def revoke_invite_links(self, gid: str) -> None:
        self._require_messenger().revoke_invite_links(gid)

    async def join_link(self, code: str) -> str:
        return await self._require_messenger().join_by_link(code)

    # ── Transferencias ───────────────────────────────────────────────────

    def transfers(self) -> List[dict]:
        return self.files.list_transfers() if self.files.active else []

    def download_file(self, conv_id: str, msg_id: str, folder: Optional[str] = None) -> dict:
        self._require_messenger()
        return self.files.download(conv_id, msg_id, folder)

    def transfer_pause(self, xfer: str) -> None:
        self.files.pause(xfer)

    def transfer_resume(self, xfer: str) -> None:
        self.files.resume(xfer)

    def transfer_cancel(self, xfer: str) -> None:
        self.files.cancel(xfer)
