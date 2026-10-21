"""Ajustes de Katphi TV (JSON en la carpeta de datos) y rutas de datos."""
from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

# Puertas de entrada comunitarias. Cualquiera puede ejecutar un nodo de
# arranque (core/headless.py) y añadirlo aquí o publicarlo en la semilla DNS.
DEFAULT_BOOTSTRAP: List[str] = [
    "tv-boot1.katphi.com:47100",
    "tv-boot2.katphi.com:47100",
]
DEFAULT_DNS_SEEDS: List[str] = ["tv-seeds.katphi.com:47100"]


def default_data_dir() -> Path:
    if sys.platform.startswith("win"):
        root = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        root = str(Path.home() / "Library" / "Application Support")
    else:
        root = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(root) / "Katphi" / "katphi_tv"


@dataclass
class Settings:
    # Red
    listen_host: str = "0.0.0.0"
    listen_port: int = 47100
    upload_kbps: int = 6000           # límite de subida (0 = sin límite)
    relay_enabled: bool = True        # hacer de relay si somos alcanzables
    upnp: bool = True
    lan_discovery: bool = True
    hole_punching: bool = True
    privacy_relay_only: bool = False  # no revelar la IP: todo por relays
    super_peer: str = "auto"          # auto | on | off
    max_connections: int = 160
    bootstrap: List[str] = field(default_factory=lambda: list(DEFAULT_BOOTSTRAP))
    dns_seeds: List[str] = field(default_factory=lambda: list(DEFAULT_DNS_SEEDS))
    # Emisión
    rtmp_host: str = "127.0.0.1"
    rtmp_port: int = 1935
    chunk_ms: int = 500
    low_quality: bool = True          # calidad baja con ffmpeg si está instalado
    low_quality_height: int = 480
    low_quality_kbps: int = 900
    # Reproducción
    http_port: int = 0
    default_quality: str = "auto"     # auto | src | low
    # Chat
    nickname: str = ""
    # Filtros
    hide_nsfw: bool = True
    blocked_rooms: List[str] = field(default_factory=list)
    blocked_users: List[str] = field(default_factory=list)
    blocked_keywords: List[str] = field(default_factory=list)
    blocklists: List[str] = field(default_factory=list)
    # Interno
    announce_loopback: bool = False

    _path: Path = field(default=None, repr=False, compare=False)

    @classmethod
    def load(cls, data_dir: Path) -> "Settings":
        path = Path(data_dir) / "settings.json"
        s = cls()
        if path.exists():
            try:
                data = json.loads(path.read_text("utf-8"))
                names = {f.name: f for f in fields(cls) if not f.name.startswith("_")}
                for k, v in data.items():
                    if k in names:
                        default = getattr(s, k)
                        if isinstance(default, bool) and not isinstance(v, bool):
                            continue
                        if isinstance(default, int) and not isinstance(default, bool) \
                                and not isinstance(v, int):
                            continue
                        if isinstance(default, list) and not isinstance(v, list):
                            continue
                        setattr(s, k, v)
            except Exception as e:
                logger.warning("Ajustes de Katphi TV no válidos (%s); se usan los de fábrica", e)
        s._path = path
        return s

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if not k.startswith("_")}

    def update(self, values: dict) -> None:
        names = {f.name for f in fields(self) if not f.name.startswith("_")}
        for k, v in values.items():
            if k in names:
                setattr(self, k, v)
        self.save()

    def save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False), "utf-8")
            tmp.replace(self._path)
        except Exception as e:
            logger.warning("No se pudieron guardar los ajustes: %s", e)
