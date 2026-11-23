"""Direcciones y datos conocidos de otros nodos, persistidos entre sesiones."""
from __future__ import annotations

from katnet._tr import tr
import json
import logging
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .identity import b64, unb64, write_secret

logger = logging.getLogger(__name__)

MAX_ADDRS = 8
MAX_SAVED = 200


@dataclass
class PeerInfo:
    peer_id: bytes
    addrs: List[str] = field(default_factory=list)
    caps: dict = field(default_factory=dict)
    last_seen: float = 0.0
    last_ok: float = 0.0
    failures: int = 0
    banned_until: float = 0.0


class Peerstore:
    def __init__(self, path: Optional[Path] = None, only_fixed: bool = False):
        self.path = Path(path) if path else None
        # En Tor solo se recuerdan nodos de dirección fija: los demás cambian de
        # onion en cada sesión, y guardarlos dejaría en disco con quién se ha
        # estado conectado sin ninguna utilidad.
        self.only_fixed = only_fixed
        self.peers: Dict[bytes, PeerInfo] = {}

    def get(self, peer_id: bytes) -> PeerInfo:
        info = self.peers.get(peer_id)
        if info is None:
            info = self.peers[peer_id] = PeerInfo(peer_id)
        return info

    def add_addrs(self, peer_id: bytes, addrs: Iterable[str]) -> None:
        info = self.get(peer_id)
        for a in addrs:
            if not isinstance(a, str) or len(a) > 120:
                continue
            if a in info.addrs:
                info.addrs.remove(a)
            info.addrs.insert(0, a)
        del info.addrs[MAX_ADDRS:]
        info.last_seen = time.time()

    def addrs(self, peer_id: bytes) -> List[str]:
        info = self.peers.get(peer_id)
        return list(info.addrs) if info else []

    def mark_ok(self, peer_id: bytes) -> None:
        info = self.get(peer_id)
        info.last_ok = info.last_seen = time.time()
        info.failures = 0

    def mark_failure(self, peer_id: bytes) -> None:
        info = self.get(peer_id)
        info.failures += 1

    def ban(self, peer_id: bytes, seconds: float) -> None:
        self.get(peer_id).banned_until = time.time() + seconds

    def is_banned(self, peer_id: bytes) -> bool:
        info = self.peers.get(peer_id)
        return bool(info and info.banned_until > time.time())

    def candidates(self, n: int, exclude: Iterable[bytes] = ()) -> List[PeerInfo]:
        """Nodos a los que intentar conectar: primero los que funcionaron."""
        excl = set(exclude)
        pool = [p for p in self.peers.values()
                if p.addrs and p.peer_id not in excl and not self.is_banned(p.peer_id)
                and p.failures < 5]
        random.shuffle(pool)
        pool.sort(key=lambda p: (p.failures, -p.last_ok))
        return pool[:n]

    def load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text("utf-8"))
            for item in data.get("peers", []):
                if self.only_fixed and not item.get("fix"):
                    continue
                pid = unb64(item["id"])
                info = self.get(pid)
                if item.get("fix"):
                    info.caps = {"fix": True}
                info.addrs = [a for a in item.get("addrs", []) if isinstance(a, str)][:MAX_ADDRS]
                info.last_ok = float(item.get("last_ok", 0))
        except Exception as e:
            logger.warning(tr("No se pudo leer el peerstore: %s"), e)

    def save(self) -> None:
        if not self.path:
            return
        good = sorted((p for p in self.peers.values() if p.last_ok and p.addrs
                       and (p.caps.get("fix") or not self.only_fixed)),
                      key=lambda p: -p.last_ok)[:MAX_SAVED]
        data = {"peers": [{"id": b64(p.peer_id), "addrs": p.addrs, "last_ok": p.last_ok,
                           **({"fix": True} if p.caps.get("fix") else {})} for p in good]}
        try:
            write_secret(self.path, json.dumps(data).encode("utf-8"))
        except Exception as e:
            logger.warning(tr("No se pudo guardar el peerstore: %s"), e)
