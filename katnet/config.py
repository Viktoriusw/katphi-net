"""Ajustes de Katphi Net (JSON en la carpeta de datos) y rutas de datos."""
from __future__ import annotations

from katnet._tr import tr
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

# Puertas de entrada de la red: direcciones onion (``id@xxxx.onion:47100``) de
# nodos ejecutando core/headless.py. Cualquiera puede montar una y añadirla en
# Ajustes; la lista oficial se rellena al desplegar los nodos de Katphi.
# Nodos de arranque oficiales de Katphi (servicios onion, red Tor). Se usan
# siempre además de los que añada cada usuario (use_default_bootstrap).
DEFAULT_BOOTSTRAP: List[str] = [
    "4wjytjimcmrn73qhluzpn65dwrlhgfyk2zdrphha2bg6zjxkkptq"
    "@g6ms5i7he6yhezrvishmhyfhxr6w66b5mkd6evtwmbaauh3siwyatmid.onion:47100",
    "xypxwjiwp45vmuxmpobojwy3qx3d3dok7fv7m2if4btmxgv4iubq"
    "@xwf4h7c345m774i2jasnjt3dya62hnwqjyrhyrachiqcbz3q3sjfwlid.onion:47100",
]
DEFAULT_DNS_SEEDS: List[str] = []      # solo red "clear" (en Tor no se resuelve DNS)


def default_data_dir() -> Path:
    if sys.platform.startswith("win"):
        root = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        root = str(Path.home() / "Library" / "Application Support")
    else:
        root = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    new = Path(root) / "Katphi" / "katnet"
    old = Path(root) / "Katphi" / "katphi_tv"      # versiones 1.0 (un solo plugin)
    if old.is_dir() and not new.exists():
        try:
            old.rename(new)
        except OSError:
            return old
    return new


@dataclass
class Settings:
    # Red
    # "tor": nadie conoce la IP de nadie (servicio onion + SOCKS de Tor).
    # "clear": TCP directo (solo para pruebas y redes locales).
    network: str = "tor"
    tor_binary: str = ""              # vacío = buscar "tor" en el sistema
    tor_control: str = ""             # "127.0.0.1:9051" para usar un Tor ya en marcha
    tor_control_password: str = ""
    tor_config: dict = field(default_factory=dict)   # opciones extra de torrc
    persistent_identity: bool = False  # misma dirección onion/ID de nodo entre sesiones
    listen_host: str = "0.0.0.0"
    listen_port: int = 47100
    upload_kbps: int = 6000           # límite de subida (0 = sin límite)
    relay_enabled: bool = True        # hacer de relay si somos alcanzables
    upnp: bool = True
    lan_discovery: bool = True
    hole_punching: bool = True
    super_peer: str = "auto"          # auto | on | off
    max_connections: int = 160
    bootstrap: List[str] = field(default_factory=list)     # nodos añadidos por el usuario
    use_default_bootstrap: bool = True                       # más los oficiales (DEFAULT_BOOTSTRAP)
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
    default_quality: str = "auto"     # auto | src | low (en Tor, auto prefiere la baja)
    # Chat y mensajería
    nickname: str = ""
    discoverable: bool = False        # aparecer en el buscador de usuarios (por nick)
    bio: str = ""                     # frase del perfil público (máx. 160)
    # Bóveda cifrada
    vault_dir: str = ""               # vacío = <carpeta de datos>/vault
    vault_autolock_min: int = 30      # 0 = no bloquear sola
    files_dir: str = ""               # vacío = Descargas/Katphi (Katphi Files sin bóveda)
    auto_download_mb: int = 5         # descargar solos los archivos recibidos de hasta N MB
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
                logger.warning(tr("Ajustes de Katphi Net no válidos (%s); se usan los de fábrica"), e)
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
            logger.warning(tr("No se pudieron guardar los ajustes: %s"), e)
