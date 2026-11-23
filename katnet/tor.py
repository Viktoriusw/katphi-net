"""
Transporte por la red Tor: ningún usuario conoce la IP de otro.

Cada nodo se publica como servicio onion v3 (``xxxx.onion``) que apunta a su
puerto P2P en 127.0.0.1, y se conecta a los demás solo a través del SOCKS5
de Tor. Entre dos usuarios hay siempre 6 saltos de Tor (3 de cada lado):
nadie, ni los otros usuarios ni los relays de Tor, ve a la vez las dos IPs.

Se habla con Tor por su protocolo de control (texto, puerto de control) y
por SOCKS5, sin dependencias externas. El plugin lanza su propio proceso
``tor`` (carpeta y puertos propios, independiente del Tor del navegador), o
se conecta a uno existente si se configura su puerto de control.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import binascii
import logging
import os
import platform
import re
import secrets
import shutil
import struct
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

ONION_RE = re.compile(r"^[a-z2-7]{56}\.onion$")
BOOTSTRAP_TIMEOUT = 180
DESCRIPTOR_TIMEOUT = 120


class TorError(Exception):
    pass


def is_onion(host: str) -> bool:
    return bool(ONION_RE.match(host or ""))


def find_tor_binary(custom: str = "") -> Optional[str]:
    """El binario ``tor``: configurado, junto al plugin, o del sistema."""
    if custom and os.path.isfile(custom):
        return custom
    exe = "tor.exe" if sys.platform == "win32" else "tor"
    here = Path(__file__).resolve().parent.parent / "bin" / exe
    candidates = [str(here), "/usr/bin/tor", "/usr/sbin/tor", "/usr/local/bin/tor",
                  "/opt/homebrew/bin/tor"]
    if platform.system() == "Windows":
        candidates += [os.path.expandvars(r"%LOCALAPPDATA%\Tor\tor.exe"),
                       r"C:\Program Files\Tor\tor.exe"]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return shutil.which("tor")


def install_help() -> str:
    system = platform.system()
    if system == "Linux":
        return "Instala Tor: sudo apt install tor (Debian/Ubuntu), dnf install tor o pacman -S tor."
    if system == "Darwin":
        return "Instala Tor: brew install tor."
    if system == "Windows":
        return (tr("Descarga el Tor Expert Bundle de torproject.org y deja tor.exe en "
                "%LOCALAPPDATA%\\Tor\\ (o indica su ruta en Ajustes)."))
    return tr("Instala Tor desde https://www.torproject.org/download/tor/")


# ── SOCKS5 ───────────────────────────────────────────────────────────────────

async def socks_connect(socks: Tuple[str, int], host: str, port: int, timeout: float = 60.0,
                        isolation: Optional[str] = None):
    """Abre una conexión TCP a ``host:port`` a través del SOCKS5 de Tor.

    ``isolation``: con el aislamiento por credenciales de Tor (IsolateSOCKSAuth,
    activo por defecto) cada valor distinto usa circuitos distintos."""
    async def go():
        reader, writer = await asyncio.open_connection(*socks)
        try:
            if isolation:
                writer.write(b"\x05\x01\x02")
            else:
                writer.write(b"\x05\x01\x00")
            await writer.drain()
            ver, method = await reader.readexactly(2)
            if ver != 5 or method == 0xFF:
                raise TorError(tr("el proxy SOCKS rechazó la conexión"))
            if method == 2:
                user = isolation.encode()[:255]
                pwd = b"ktv"
                writer.write(bytes([1, len(user)]) + user + bytes([len(pwd)]) + pwd)
                await writer.drain()
                _, status = await reader.readexactly(2)
                if status != 0:
                    raise TorError(tr("autenticación SOCKS rechazada"))
            name = host.encode("idna")
            writer.write(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + struct.pack(">H", port))
            await writer.drain()
            head = await reader.readexactly(4)
            if head[1] != 0:
                raise TorError(_SOCKS_ERRORS.get(head[1], f"error SOCKS {head[1]}"))
            atyp = head[3]
            if atyp == 1:
                await reader.readexactly(4 + 2)
            elif atyp == 4:
                await reader.readexactly(16 + 2)
            elif atyp == 3:
                n = (await reader.readexactly(1))[0]
                await reader.readexactly(n + 2)
            return reader, writer
        except BaseException:
            writer.close()
            raise
    try:
        return await asyncio.wait_for(go(), timeout)
    except asyncio.TimeoutError:
        raise TorError(tr("tiempo agotado conectando con {value}… por Tor", value=host[:12])) from None


_SOCKS_ERRORS = {1: tr("fallo general de Tor"), 2: tr("conexión no permitida"), 3: tr("red inalcanzable"),
                 4: tr("servicio onion inalcanzable"), 5: tr("conexión rechazada"), 6: tr("TTL expirado"),
                 7: tr("comando no soportado"), 8: tr("tipo de dirección no soportado")}


# ── Protocolo de control ─────────────────────────────────────────────────────

def _unquote(s: str) -> str:
    if len(s) >= 2 and s[0] == s[-1] == '"':
        return bytes(s[1:-1], "utf-8").decode("unicode_escape")
    return s


class TorControl:
    def __init__(self):
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self._lock = asyncio.Lock()

    async def connect(self, host: str, port: int, password: str = "") -> None:
        self.reader, self.writer = await asyncio.wait_for(asyncio.open_connection(host, port), 10)
        await self.authenticate(password)

    async def command(self, line: str) -> List[str]:
        """Envía un comando y devuelve las líneas de la respuesta (sin el código)."""
        async with self._lock:
            self.writer.write(line.encode() + b"\r\n")
            await self.writer.drain()
            out: List[str] = []
            while True:
                raw = await asyncio.wait_for(self.reader.readline(), 30)
                if not raw:
                    raise TorError(tr("Tor cerró el puerto de control"))
                text = raw.decode("utf-8", "replace").rstrip("\r\n")
                code, sep, rest = text[:3], text[3:4], text[4:]
                if code.startswith("6"):        # evento asíncrono: no se piden
                    continue
                if sep == "+":                  # bloque de datos hasta "."
                    data = [rest]
                    while True:
                        d = (await self.reader.readline()).decode("utf-8", "replace").rstrip("\r\n")
                        if d == ".":
                            break
                        data.append(d)
                    out.append("\n".join(data))
                    continue
                if not code.startswith("2"):
                    raise TorError(f"Tor: {text}")
                out.append(rest)
                if sep == " ":
                    return out

    async def authenticate(self, password: str = "") -> None:
        info = await self.command("PROTOCOLINFO 1")
        methods, cookie = "", ""
        for line in info:
            m = re.search(r"METHODS=(\S+)", line)
            if m:
                methods = m.group(1)
            c = re.search(r'COOKIEFILE=("(?:[^"\\]|\\.)*")', line)
            if c:
                cookie = _unquote(c.group(1))
        if "NULL" in methods:
            await self.command("AUTHENTICATE")
        elif "COOKIE" in methods and cookie and os.path.exists(cookie):
            data = Path(cookie).read_bytes()
            await self.command("AUTHENTICATE " + binascii.hexlify(data).decode())
        elif "HASHEDPASSWORD" in methods and password:
            await self.command('AUTHENTICATE "%s"' % password.replace('"', '\\"'))
        else:
            raise TorError(tr("no se puede autenticar con Tor (métodos: {methods})", methods=methods))

    async def getinfo(self, key: str) -> str:
        for line in await self.command(f"GETINFO {key}"):
            if line.startswith(key + "="):
                return line[len(key) + 1:].lstrip("\n")
        return ""

    async def bootstrap_progress(self) -> Tuple[int, str]:
        phase = await self.getinfo("status/bootstrap-phase")
        m = re.search(r"PROGRESS=(\d+)", phase)
        s = re.search(r'SUMMARY=("(?:[^"\\]|\\.)*")', phase)
        return (int(m.group(1)) if m else 0, _unquote(s.group(1)) if s else "")

    async def socks_listener(self) -> Tuple[str, int]:
        val = await self.getinfo("net/listeners/socks")
        first = _unquote(val.split()[0]) if val.strip() else ""
        host, _, port = first.rpartition(":")
        if not port.isdigit():
            raise TorError("Tor no tiene puerto SOCKS")
        return host.strip("[]") or "127.0.0.1", int(port)

    async def add_onion(self, virt_port: int, target_port: int, key: Optional[str] = None,
                        keep_key: bool = False) -> Tuple[str, Optional[str]]:
        """Publica un servicio onion. ``key``: "ED25519-V3:<base64>" o None
        (nueva). Devuelve (service_id, clave privada si era nueva y keep_key)."""
        spec = key or "NEW:ED25519-V3"
        flags = "" if (key is None and keep_key) else " Flags=DiscardPK"
        lines = await self.command(f"ADD_ONION {spec}{flags} Port={virt_port},127.0.0.1:{target_port}")
        sid, pk = None, None
        for line in lines:
            if line.startswith("ServiceID="):
                sid = line.split("=", 1)[1]
            elif line.startswith("PrivateKey="):
                pk = line.split("=", 1)[1]
        if not sid:
            raise TorError(tr("Tor no devolvió el servicio onion"))
        return sid, pk

    async def del_onion(self, sid: str) -> None:
        await self.command(f"DEL_ONION {sid}")

    async def descriptor_published(self, sid: str) -> bool:
        """True cuando el descriptor del servicio está en algún HSDir."""
        try:
            await self.getinfo(f"hs/service/desc/id/{sid}")
            return True
        except TorError:
            return False

    def close(self) -> None:
        if self.writer:
            try:
                self.writer.close()
            except Exception:
                pass


class TorService:
    """Lanza (o reutiliza) Tor y publica el servicio onion del nodo."""

    def __init__(self, data_dir: Path, binary: str = "", control: str = "",
                 control_password: str = "", extra_config: Optional[Dict[str, str]] = None,
                 key_file: Optional[Path] = None):
        self.data_dir = Path(data_dir)
        self.binary = binary
        self.control_addr = control          # "host:puerto" de un Tor ya en marcha
        self.control_password = control_password
        self.extra_config = dict(extra_config or {})
        self.key_file = key_file             # None = dirección onion nueva en cada sesión
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.ctl: Optional[TorControl] = None
        self.socks: Optional[Tuple[str, int]] = None
        self.service_id: Optional[str] = None
        self.progress = 0
        self.summary = ""
        self.state = "stopped"               # stopped | starting | bootstrapping | publishing | ready | error
        self.error = ""
        self._stderr_task: Optional[asyncio.Task] = None

    @property
    def onion(self) -> Optional[str]:
        return f"{self.service_id}.onion" if self.service_id else None

    async def start(self, local_port: int, virt_port: int,
                    on_progress: Optional[Callable[[], None]] = None) -> str:
        self.state = "starting"
        try:
            if self.control_addr:
                host, _, port = self.control_addr.rpartition(":")
                self.ctl = TorControl()
                await self.ctl.connect(host or "127.0.0.1", int(port), self.control_password)
            else:
                await self._launch()
            self.state = "bootstrapping"
            deadline = time.monotonic() + BOOTSTRAP_TIMEOUT
            while True:
                self.progress, self.summary = await self.ctl.bootstrap_progress()
                if on_progress:
                    on_progress()
                if self.progress >= 100:
                    break
                if time.monotonic() > deadline:
                    raise TorError(tr("Tor no termina de conectar ({progress} %: {summary})", progress=self.progress, summary=self.summary))
                await asyncio.sleep(1)
            self.socks = await self.ctl.socks_listener()
            if self.socks[0] in ("0.0.0.0", "::"):
                self.socks = ("127.0.0.1", self.socks[1])
            self.state = "publishing"
            if on_progress:
                on_progress()
            key = None
            if self.key_file and self.key_file.exists():
                key = self.key_file.read_text().strip()
            sid, new_key = await self.ctl.add_onion(virt_port, local_port, key,
                                                    keep_key=self.key_file is not None)
            if self.key_file and new_key:
                from .identity import write_secret
                write_secret(self.key_file, new_key.encode())
            self.service_id = sid
            self.state = "ready"
            logger.info(tr("Servicio onion publicado: %s…onion"), sid[:10])
            if on_progress:
                on_progress()
            return self.onion
        except Exception as e:
            self.state = "error"
            self.error = str(e)
            if on_progress:
                on_progress()
            raise

    async def _launch(self) -> None:
        exe = find_tor_binary(self.binary)
        if not exe:
            raise TorError(tr("No se encuentra Tor. ") + install_help())
        tor_dir = self.data_dir / "tor"
        tor_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(tor_dir, 0o700)
        except OSError:
            pass
        port_file = tor_dir / "control_port"
        if port_file.exists():
            port_file.unlink()
        config = {
            "DataDirectory": str(tor_dir),
            "SocksPort": "127.0.0.1:auto",
            "ControlPort": "127.0.0.1:auto",
            "ControlPortWriteToFile": str(port_file),
            "CookieAuthentication": "1",
            "__OwningControllerProcess": str(os.getpid()),
            "Log": "notice stderr",
            "AvoidDiskWrites": "1",
        }
        config.update(self.extra_config)
        args = [exe, "-f", os.devnull, "--ignore-missing-torrc"]
        for k, v in config.items():
            for value in (v if isinstance(v, list) else [v]):
                args += ["--" + k, value]
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x08000000      # CREATE_NO_WINDOW
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE, **kwargs)
        self._stderr_task = asyncio.ensure_future(self._drain_stderr())
        deadline = time.monotonic() + 30
        while not port_file.exists() or not port_file.read_text().strip():
            if self.proc.returncode is not None:
                raise TorError(tr("Tor terminó al arrancar (código {returncode}). {error}", returncode=self.proc.returncode, error=self.error))
            if time.monotonic() > deadline:
                raise TorError(tr("Tor no abrió su puerto de control"))
            await asyncio.sleep(0.2)
        m = re.search(r"PORT=([\d.]+):(\d+)", port_file.read_text())
        if not m:
            raise TorError(tr("puerto de control de Tor no válido"))
        self.ctl = TorControl()
        await self.ctl.connect(m.group(1), int(m.group(2)))
        # Tor sigue vivo solo mientras este controlador esté conectado
        await self.ctl.command("TAKEOWNERSHIP")

    async def _drain_stderr(self) -> None:
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", "replace").strip()
                if "[warn]" in text or "[err]" in text:
                    logger.debug("tor: %s", text)
                    if "[err]" in text:
                        self.error = text
        except asyncio.CancelledError:
            pass

    async def stop(self) -> None:
        if self.ctl:
            try:
                if self.service_id and self.control_addr:
                    await self.ctl.del_onion(self.service_id)
                if self.proc is not None:
                    await self.ctl.command("SIGNAL HALT")
            except Exception:
                pass
            self.ctl.close()
            self.ctl = None
        if self.proc is not None:
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
            self.proc = None
        if self._stderr_task:
            self._stderr_task.cancel()
        self.state = "stopped"
        self.service_id = None

    def info(self) -> dict:
        return {"state": self.state, "progress": self.progress, "summary": self.summary,
                "onion": self.onion, "error": self.error}


def random_isolation() -> str:
    return secrets.token_hex(8)
