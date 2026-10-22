"""
Filtros locales de contenido.

Sin moderación central, cada usuario decide qué no quiere ver ni reenviar:

- Bloqueos propios: salas, usuarios del chat y palabras en el título.
- Ocultar salas para adultos (marcadas como NSFW por el emisor).
- Listas comunitarias suscribibles (URL https o fichero local) en JSON:

      {"name": "...", "rooms": [ids], "users": [ids], "keywords": [...],
       "signer": "<clave pública>", "sig": "<firma>"}

  Si al suscribirse se fija la clave del firmante (``url#clave``), la lista
  solo se acepta con una firma válida de esa clave sobre el JSON canónico
  sin el campo ``sig``.

Las salas bloqueadas tampoco se reenvían a otros nodos.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Set

from katnet.identity import b64, parse_key, unb64, verify
from katnet.wire import canonical

logger = logging.getLogger(__name__)

REFRESH = 6 * 3600
MAX_LIST_BYTES = 4 * 1024 * 1024


def _norm(id_text: str) -> Optional[str]:
    """IDs en base32 o base64 → base64 (como van en los mensajes)."""
    try:
        return b64(parse_key(id_text))
    except Exception:
        return None


class Blocklist:
    def __init__(self, settings):
        self.settings = settings
        self.lists: Dict[str, dict] = {}       # fuente -> {"rooms", "users", "keywords", "name", "ts"}

    # ── Comprobaciones ───────────────────────────────────────────────────

    def _all(self, key: str) -> Set[str]:
        out = set()
        for lst in self.lists.values():
            out.update(lst.get(key, ()))
        return out

    def room_blocked(self, ann: dict) -> bool:
        """No mostrar en la lista: bloqueada o NSFW con el filtro activo."""
        return self._hard_blocked(ann) or bool(self.settings.hide_nsfw and ann.get("nsfw"))

    def _hard_blocked(self, ann: dict) -> bool:
        room = ann.get("room", "")
        if room in self.settings.blocked_rooms or room in self._all("rooms"):
            return True
        title = str(ann.get("title", "")).lower()
        words = [w.lower() for w in self.settings.blocked_keywords] + list(self._all("keywords"))
        return any(w and w in title for w in words)

    def should_relay(self, ann: dict) -> bool:
        return not self._hard_blocked(ann)

    def user_blocked(self, user_b64: str) -> bool:
        return user_b64 in self.settings.blocked_users or user_b64 in self._all("users")

    # ── Edición ──────────────────────────────────────────────────────────

    def block_room(self, room_id: str) -> None:
        key = _norm(room_id)
        if key and key not in self.settings.blocked_rooms:
            self.settings.blocked_rooms.append(key)
            self.settings.save()

    def unblock_room(self, room_id: str) -> None:
        key = _norm(room_id)
        if key in self.settings.blocked_rooms:
            self.settings.blocked_rooms.remove(key)
            self.settings.save()

    def block_user(self, user: str) -> None:
        key = _norm(user) or user
        if key not in self.settings.blocked_users:
            self.settings.blocked_users.append(key)
            self.settings.save()

    # ── Listas suscritas ─────────────────────────────────────────────────

    @staticmethod
    def parse_list(raw: bytes, signer: Optional[bytes]) -> dict:
        if len(raw) > MAX_LIST_BYTES:
            raise ValueError("lista demasiado grande")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("formato no válido")
        if signer is not None:
            try:
                sig = unb64(data.get("sig", ""))
            except Exception:
                raise ValueError("lista sin firma") from None
            body = canonical({k: v for k, v in data.items() if k != "sig"})
            if not verify(signer, sig, body):
                raise ValueError("firma de la lista no válida")
        out = {"name": str(data.get("name", ""))[:80], "ts": time.time(),
               "rooms": {r for r in (_norm(x) for x in data.get("rooms", []) if isinstance(x, str)) if r},
               "users": {u for u in (_norm(x) for x in data.get("users", []) if isinstance(x, str)) if u},
               "keywords": {str(k).lower()[:60] for k in data.get("keywords", []) if isinstance(k, str) and k}}
        return out

    def refresh(self, force: bool = False) -> List[str]:
        """Descarga las listas suscritas (bloqueante). Devuelve errores."""
        errors = []
        for entry in list(self.settings.blocklists):
            source, _, signer_text = entry.partition("#")
            current = self.lists.get(entry)
            if current and not force and time.time() - current["ts"] < REFRESH:
                continue
            try:
                signer = parse_key(signer_text) if signer_text else None
                if source.startswith(("https://", "http://")):
                    req = urllib.request.Request(source, headers={"User-Agent": "KatphiTV/1.0"})
                    with urllib.request.urlopen(req, timeout=15) as r:
                        raw = r.read(MAX_LIST_BYTES + 1)
                else:
                    raw = Path(source).expanduser().read_bytes()
                self.lists[entry] = self.parse_list(raw, signer)
            except Exception as e:
                errors.append(f"{source}: {e}")
                logger.warning("Lista de bloqueo %s: %s", source, e)
        for entry in [e for e in self.lists if e not in self.settings.blocklists]:
            del self.lists[entry]
        return errors

    def summary(self) -> List[dict]:
        return [{"source": k.partition("#")[0], "signed": bool(k.partition("#")[2]),
                 "name": v.get("name", ""), "rooms": len(v["rooms"]), "users": len(v["users"]),
                 "keywords": len(v["keywords"])} for k, v in self.lists.items()]
