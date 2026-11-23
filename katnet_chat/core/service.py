"""
Katphi Chat: bóveda cifrada y mensajería sobre el nodo común de Katphi Net.

Todos los métodos se ejecutan en el bucle del nodo (la interfaz los llama a
través de NodeThread/NodeBridge). Las operaciones de disco pesadas
(importar, exportar, abrir) van a un executor.

Los adjuntos necesitan Katphi Files: si está instalado se engancha a la
mensajería (FilesFeature.on_feature_added) y lo recibido se guarda en la
bóveda.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import logging
import time
from pathlib import Path
from typing import List, Optional

from katnet.feature import Feature

from .groupdir import GroupDirectory
from .messenger import Messenger
from .vault import Vault, VaultLocked

logger = logging.getLogger(__name__)


class ChatFeature(Feature):
    name = "chat"
    live_settings = ("vault_autolock_min",)

    def attach(self, node) -> None:
        super().attach(node)
        self.settings = node.settings
        self.vault = Vault(self._vault_path())
        self.directory = GroupDirectory(node.host, node.pubsub)
        self.messenger = Messenger(node.host, node.dht, node.pubsub, node.mailbox, self.vault,
                                   node.users, directory=self.directory)
        self.messenger.plus = node.plus
        self.messenger.plus_ticket = node.plus_ticket
        self.directory.listeners.append(lambda: self.emit("net", {"event": "public_groups", "data": None}))
        self.messenger.listeners.append(lambda ev, data: self.emit("net", {"event": ev, "data": data}))
        self.vault.listeners.append(self._on_vault_event)
        self.vault_listeners = []            # otros módulos (Files) que siguen a la bóveda

    def emit(self, event: str, data) -> None:
        self.node.emit(event, data)

    async def start(self) -> None:
        self.node.users.start()
        self.directory.start()

    async def stop(self) -> None:
        self.directory.stop()
        self.messenger.stop()
        if self.vault.unlocked:
            self.vault.lock()

    def tick(self, n: int) -> None:
        self._autolock_check()

    def on_plus(self, active: bool) -> None:
        self.messenger.plus = active

    def _vault_path(self) -> Path:
        return Path(self.settings.vault_dir).expanduser() if self.settings.vault_dir \
            else self.node.data_dir / "vault"

    def _on_vault_event(self, what: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Viene de un executor (crear/abrir la bóveda): al bucle del nodo
            loop = getattr(self.node, "_loop", None)
            if loop is not None:
                loop.call_soon_threadsafe(self._on_vault_event, what)
            return
        if what == "unlocked":
            self.messenger.start()
        elif what == "locked":
            self.messenger.stop()
        for cb in list(self.vault_listeners):
            try:
                cb(what)
            except Exception:
                logger.exception(tr("Error en un oyente de la bóveda"))
        self.emit("net", {"event": "vault", "data": self.vault_info()})

    def _autolock_check(self) -> None:
        minutes = int(self.settings.vault_autolock_min or 0)
        if minutes and self.vault.unlocked and \
                time.monotonic() - self.node.last_ui_activity > minutes * 60:
            logger.info(tr("Bóveda bloqueada por inactividad"))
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
                for cb in list(self.vault_listeners):
                    cb("replaced")
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.vault.create, passphrase, int(quota_mb) * 1024 * 1024)
        self._on_vault_event("unlocked")
        return self.vault_info()

    async def vault_unlock(self, passphrase: str) -> dict:
        await asyncio.get_running_loop().run_in_executor(None, self.vault.unlock, passphrase)
        self._on_vault_event("unlocked")
        self.node.touch()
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

    def profile_extra(self) -> dict:
        return {"vault": self.vault_info()}

    def _require_messenger(self) -> Messenger:
        if not self.messenger.active:
            raise VaultLocked(tr("abre la bóveda para usar la mensajería"))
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
                           about: str = "", public: Optional[bool] = None) -> dict:
        return await self._require_messenger().create_group(name, members, kind, about, public)

    def group_info(self, gid: str) -> dict:
        return self._require_messenger().group_info(gid)

    async def group_add(self, gid: str, user_ids: List[str]) -> List[str]:
        return await self._require_messenger().group_add(gid, user_ids)

    async def group_remove(self, gid: str, user_id: str) -> None:
        await self._require_messenger().group_remove(gid, user_id)

    async def group_set_role(self, gid: str, user_id: str, role: str) -> None:
        await self._require_messenger().group_set_role(gid, user_id, role)

    async def group_update(self, gid: str, name: Optional[str] = None, about: Optional[str] = None,
                           invite: Optional[str] = None, public: Optional[bool] = None) -> None:
        await self._require_messenger().group_update(gid, name, about, invite, public)

    def public_groups(self, query: str = "") -> List[dict]:
        """Grupos públicos anunciados en la red (no necesita la bóveda abierta)."""
        return self.messenger.public_groups(query)

    async def join_public(self, gid: str) -> str:
        return await self._require_messenger().join_public(gid)

    async def group_leave(self, gid: str) -> None:
        await self._require_messenger().group_leave(gid)

    def invite_link(self, gid: str) -> str:
        return self._require_messenger().create_invite_link(gid)

    def revoke_invite_links(self, gid: str) -> None:
        self._require_messenger().revoke_invite_links(gid)

    async def join_link(self, code: str) -> str:
        return await self._require_messenger().join_by_link(code)
