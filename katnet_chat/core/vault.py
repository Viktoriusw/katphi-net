"""
Bóveda cifrada en el disco del usuario.

Todo lo que Katphi Net guarda de forma privada vive aquí: archivos propios,
archivos recibidos de otros usuarios e historial de mensajes.

Diseño:

- ``vault.json`` (en claro): parámetros de scrypt, la clave maestra
  envuelta (cifrada) con la clave derivada de la contraseña, y la cuota.
  Cambiar la contraseña solo vuelve a envolver la clave maestra.
- ``index.bin``: índice cifrado (nombres, carpetas, tamaños, origen).
- ``objects/xx/<id>``: cada archivo, cifrado por bloques de 1 MiB con
  ChaCha20-Poly1305 y una clave propia (HKDF de la maestra y el id). El
  nonce es el número de bloque y el último bloque va marcado, así que no se
  pueden reordenar, truncar ni mezclar bloques de otro archivo. Permite
  leer y escribir bloques sueltos (descargas desde varias fuentes).
- ``messages.db``: SQLite con cada fila cifrada (ver MessageStore).

En el disco no hay nombres, tamaños exactos ni contenido en claro. La cuota
la elige el usuario y nada se escribe si no cabe.
"""
from __future__ import annotations

from katnet._tr import tr
import hashlib
import json
import logging
import mimetypes
import os
import secrets
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from katnet.identity import b64, unb64
from katnet.blobs import CHUNK, chunk_count  # noqa: F401  (se reexportan)

logger = logging.getLogger(__name__)

TAG = 16
ENC_CHUNK = CHUNK + TAG
SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}
MIN_QUOTA = 64 * 1024 * 1024


class VaultError(Exception):
    pass


class VaultLocked(VaultError):
    pass


class QuotaExceeded(VaultError):
    pass


def _kdf(passphrase: str, salt: bytes, params: dict) -> bytes:
    return hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=params["n"], r=params["r"],
                          p=params["p"], maxmem=128 * 1024 * 1024, dklen=32)


def _subkey(master: bytes, label: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"katphi-vault " + label
                ).derive(master)


def _chunk_nonce(index: int, last: bool) -> bytes:
    return struct.pack("<QI", index, 1 if last else 0)


def norm_folder(path: str) -> str:
    """Ruta de carpeta virtual normalizada: "/", "/fotos", "/fotos/2026"."""
    parts = [p.strip()[:120] for p in (path or "").replace("\\", "/").split("/")]
    return "/" + "/".join(p for p in parts if p and p not in (".", ".."))


def encrypted_size(size: int) -> int:
    return size + chunk_count(size) * TAG


@dataclass
class VaultFile:
    fid: str
    name: str
    folder: str
    size: int
    created: float
    modified: float
    mime: str
    sha256: str
    source: Optional[dict] = None       # {"user": id, "nick": ..., "conv": ...} si se recibió

    def to_dict(self) -> dict:
        return {"id": self.fid, "name": self.name, "folder": self.folder, "size": self.size,
                "created": self.created, "modified": self.modified, "mime": self.mime,
                "sha256": self.sha256, "source": self.source}

    @classmethod
    def from_dict(cls, d: dict) -> "VaultFile":
        return cls(d["id"], d["name"], d["folder"], int(d["size"]), d.get("created", 0),
                   d.get("modified", 0), d.get("mime", ""), d.get("sha256", ""), d.get("source"))


class IncomingFile:
    """Archivo que se está escribiendo por bloques (en cualquier orden)."""

    def __init__(self, vault: "Vault", fid: str, size: int, name: str, folder: str,
                 source: Optional[dict], sha256: str):
        self.vault = vault
        self.fid = fid
        self.size = size
        self.name = name
        self.folder = folder
        self.source = source
        self.sha256 = sha256
        self.chunks = chunk_count(size)
        self.done: set = set()
        self.path = vault._partial_path(fid)

    def chunk_len(self, index: int) -> int:
        if index == self.chunks - 1:
            return self.size - CHUNK * (self.chunks - 1)
        return CHUNK

    def write_chunk(self, index: int, data: bytes) -> None:
        if not 0 <= index < self.chunks or len(data) != self.chunk_len(index):
            raise VaultError(tr("bloque no válido"))
        ct = self.vault._encrypt_chunk(self.fid, index, index == self.chunks - 1, data)
        with open(self.path, "r+b") as f:
            f.seek(index * ENC_CHUNK)
            f.write(ct)
        self.done.add(index)

    @property
    def complete(self) -> bool:
        return len(self.done) == self.chunks

    def finalize(self) -> VaultFile:
        if not self.complete:
            raise VaultError(tr("faltan bloques"))
        return self.vault._finish_incoming(self)

    def abort(self) -> None:
        self.vault._abort_incoming(self)


class Vault:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._master: Optional[bytes] = None
        self._index: Dict = {"files": {}, "folders": ["/"]}
        self._lock = threading.RLock()
        self._reserved = 0
        self._incoming: Dict[str, IncomingFile] = {}
        self._temp_dir: Optional[Path] = None
        self.store: Optional["MessageStore"] = None
        self.last_activity = time.monotonic()
        self.listeners: List[Callable[[str], None]] = []

    # ── Estado ───────────────────────────────────────────────────────────

    @property
    def header_path(self) -> Path:
        return self.path / "vault.json"

    def exists(self) -> bool:
        return self.header_path.exists()

    @property
    def unlocked(self) -> bool:
        return self._master is not None

    def _require(self) -> bytes:
        if self._master is None:
            raise VaultLocked(tr("la bóveda está bloqueada"))
        self.last_activity = time.monotonic()
        return self._master

    def _header(self) -> dict:
        return json.loads(self.header_path.read_text("utf-8"))

    def _write_header(self, header: dict) -> None:
        tmp = self.header_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(header, indent=2), "utf-8")
        os.replace(tmp, self.header_path)

    def _notify(self, what: str) -> None:
        for cb in list(self.listeners):
            try:
                cb(what)
            except Exception:
                logger.exception(tr("Error notificando la bóveda"))

    @property
    def quota(self) -> int:
        try:
            return int(self._header().get("quota", 0))
        except Exception:
            return 0

    # ── Crear / abrir / cerrar ───────────────────────────────────────────

    def create(self, passphrase: str, quota: int) -> None:
        if self.exists():
            raise VaultError(tr("ya existe una bóveda en esa carpeta"))
        if len(passphrase) < 8:
            raise VaultError(tr("la contraseña debe tener al menos 8 caracteres"))
        quota = max(MIN_QUOTA, int(quota))
        self._check_disk(quota)
        self.path.mkdir(parents=True, exist_ok=True)
        (self.path / "objects").mkdir(exist_ok=True)
        (self.path / "partial").mkdir(exist_ok=True)
        master = secrets.token_bytes(32)
        self._write_header(self._wrap(master, passphrase, {"v": 1, "quota": quota,
                                                           "created": int(time.time())}))
        self._master = master
        self._index = {"files": {}, "folders": ["/"]}
        self._save_index()
        self._open_store()
        self._notify("unlocked")

    def _wrap(self, master: bytes, passphrase: str, header: dict) -> dict:
        salt = secrets.token_bytes(16)
        key = _kdf(passphrase, salt, SCRYPT)
        nonce = secrets.token_bytes(12)
        wrapped = ChaCha20Poly1305(key).encrypt(nonce, master, b"katphi-vault-master")
        header = dict(header)
        header["kdf"] = {"alg": "scrypt", "salt": b64(salt), **SCRYPT}
        header["master"] = b64(nonce + wrapped)
        return header

    def unlock(self, passphrase: str) -> None:
        if not self.exists():
            raise VaultError(tr("no hay bóveda"))
        header = self._header()
        kdf = header["kdf"]
        key = _kdf(passphrase, unb64(kdf["salt"]), kdf)
        blob = unb64(header["master"])
        try:
            master = ChaCha20Poly1305(key).decrypt(blob[:12], blob[12:], b"katphi-vault-master")
        except Exception:
            raise VaultError(tr("contraseña incorrecta")) from None
        with self._lock:
            self._master = master
            self._load_index()
            (self.path / "partial").mkdir(exist_ok=True)
            self._open_store()
        self.last_activity = time.monotonic()
        self._notify("unlocked")

    def lock(self) -> None:
        with self._lock:
            if self.store:
                self.store.close()
                self.store = None
            for inc in list(self._incoming.values()):
                inc.abort()
            self._master = None
            self._index = {"files": {}, "folders": ["/"]}
            self._wipe_temp()
        self._notify("locked")

    def change_passphrase(self, old: str, new: str) -> None:
        if len(new) < 8:
            raise VaultError(tr("la contraseña debe tener al menos 8 caracteres"))
        header = self._header()
        kdf = header["kdf"]
        key = _kdf(old, unb64(kdf["salt"]), kdf)
        blob = unb64(header["master"])
        try:
            master = ChaCha20Poly1305(key).decrypt(blob[:12], blob[12:], b"katphi-vault-master")
        except Exception:
            raise VaultError(tr("contraseña actual incorrecta")) from None
        self._write_header(self._wrap(master, new, {k: v for k, v in header.items()
                                                    if k not in ("kdf", "master")}))

    def set_quota(self, quota: int) -> None:
        self._require()
        quota = max(MIN_QUOTA, int(quota))
        if quota < self.usage():
            raise QuotaExceeded(tr("la bóveda ya ocupa más que ese tamaño"))
        if quota > self.quota:
            self._check_disk(quota - self.usage())
        header = self._header()
        header["quota"] = quota
        self._write_header(header)
        self._notify("quota")

    def _check_disk(self, needed: int) -> None:
        probe = self.path if self.path.exists() else self.path.parent
        while not probe.exists():
            probe = probe.parent
        free = shutil.disk_usage(probe).free
        if needed > free:
            raise QuotaExceeded(tr("no hay espacio libre suficiente en el disco ({value} MB libres)", value=free // (1024 ** 2)))

    # ── Índice ───────────────────────────────────────────────────────────

    def _index_key(self) -> bytes:
        return _subkey(self._require(), b"index")

    def _load_index(self) -> None:
        path = self.path / "index.bin"
        if not path.exists():
            self._index = {"files": {}, "folders": ["/"]}
            return
        blob = path.read_bytes()
        try:
            data = ChaCha20Poly1305(self._index_key()).decrypt(blob[:12], blob[12:], b"index")
        except Exception:
            raise VaultError(tr("el índice de la bóveda está dañado")) from None
        self._index = json.loads(data.decode("utf-8"))

    def _save_index(self) -> None:
        nonce = secrets.token_bytes(12)
        data = json.dumps(self._index, ensure_ascii=False).encode("utf-8")
        blob = nonce + ChaCha20Poly1305(self._index_key()).encrypt(nonce, data, b"index")
        tmp = self.path / "index.tmp"
        tmp.write_bytes(blob)
        os.replace(tmp, self.path / "index.bin")

    # ── Uso y cuota ──────────────────────────────────────────────────────

    def usage(self) -> int:
        total = 0
        for root in ("objects", "partial"):
            d = self.path / root
            if d.exists():
                for p in d.rglob("*"):
                    if p.is_file():
                        total += p.stat().st_size
        for name in ("index.bin", "messages.db", "messages.db-wal"):
            p = self.path / name
            if p.exists():
                total += p.stat().st_size
        return total

    def free_space(self) -> int:
        return max(0, self.quota - self.usage() - self._reserved)

    def _reserve(self, nbytes: int) -> None:
        if nbytes > self.free_space():
            raise QuotaExceeded(
                tr("no cabe en la bóveda: faltan {value} MB (amplía su tamaño en Ajustes)", value=(nbytes - self.free_space()) // (1024 ** 2) + 1))
        self._reserved += nbytes

    def info(self) -> dict:
        exists = self.exists()
        d = {"exists": exists, "unlocked": self.unlocked, "path": str(self.path),
             "quota": self.quota if exists else 0}
        if self.unlocked:
            d["used"] = self.usage()
            d["files"] = len(self._index["files"])
        return d

    # ── Cifrado por bloques ──────────────────────────────────────────────

    def _file_key(self, fid: str) -> bytes:
        return _subkey(self._require(), b"file " + fid.encode())

    def _encrypt_chunk(self, fid: str, index: int, last: bool, data: bytes) -> bytes:
        return ChaCha20Poly1305(self._file_key(fid)).encrypt(
            _chunk_nonce(index, last), data, fid.encode())

    def _object_path(self, fid: str) -> Path:
        return self.path / "objects" / fid[:2] / fid

    def _partial_path(self, fid: str) -> Path:
        return self.path / "partial" / fid

    def _write_object(self, fid: str, chunks: Iterator[bytes], size: int,
                      progress: Optional[Callable[[int], None]] = None) -> str:
        path = self._object_path(fid)
        path.parent.mkdir(parents=True, exist_ok=True)
        n = chunk_count(size)
        h = hashlib.sha256()
        tmp = path.with_suffix(".tmp")
        written = 0
        with open(tmp, "wb") as out:
            for i, data in enumerate(chunks):
                h.update(data)
                out.write(self._encrypt_chunk(fid, i, i == n - 1, data))
                written += len(data)
                if progress:
                    progress(written)
        if written != size:
            tmp.unlink()
            raise VaultError(tr("el archivo cambió mientras se importaba"))
        os.replace(tmp, path)
        return h.hexdigest()

    def read_chunk(self, fid: str, index: int) -> bytes:
        f = self._get(fid)
        n = chunk_count(f.size)
        if not 0 <= index < n:
            raise VaultError(tr("bloque fuera de rango"))
        with open(self._object_path(fid), "rb") as fh:
            fh.seek(index * ENC_CHUNK)
            ct = fh.read(ENC_CHUNK)
        try:
            return ChaCha20Poly1305(self._file_key(fid)).decrypt(
                _chunk_nonce(index, index == n - 1), ct, fid.encode())
        except Exception:
            raise VaultError(tr("el archivo {name} está dañado (bloque {index})", name=f.name, index=index)) from None

    def iter_chunks(self, fid: str) -> Iterator[bytes]:
        f = self._get(fid)
        for i in range(chunk_count(f.size)):
            yield self.read_chunk(fid, i)

    # ── Archivos ─────────────────────────────────────────────────────────

    def _get(self, fid: str) -> VaultFile:
        self._require()
        d = self._index["files"].get(fid)
        if d is None:
            raise VaultError(tr("el archivo no existe"))
        return VaultFile.from_dict(d)

    def get(self, fid: str) -> VaultFile:
        return self._get(fid)

    def _unique_name(self, folder: str, name: str, exclude: str = "") -> str:
        taken = {f["name"] for k, f in self._index["files"].items()
                 if f["folder"] == folder and k != exclude}
        if name not in taken:
            return name
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        i = 2
        while True:
            cand = f"{stem} ({i}){'.' + ext if ext else ''}"
            if cand not in taken:
                return cand
            i += 1

    def _add_entry(self, fid: str, name: str, folder: str, size: int, sha: str,
                   source: Optional[dict]) -> VaultFile:
        folder = norm_folder(folder)
        self._ensure_folder(folder)
        now = time.time()
        vf = VaultFile(fid, self._unique_name(folder, name), folder, size, now, now,
                       mimetypes.guess_type(name)[0] or "application/octet-stream", sha, source)
        self._index["files"][fid] = vf.to_dict()
        self._save_index()
        return vf

    def import_file(self, src: str, folder: str = "/", name: Optional[str] = None,
                    progress: Optional[Callable[[int], None]] = None) -> VaultFile:
        self._require()
        src_path = Path(src)
        size = src_path.stat().st_size
        name = (name or src_path.name)[:200]
        with self._lock:
            self._reserve(encrypted_size(size))
        fid = secrets.token_hex(16)
        try:
            def chunks():
                with open(src_path, "rb") as fh:
                    while True:
                        data = fh.read(CHUNK)
                        if not data:
                            break
                        yield data
                    if size == 0:
                        yield b""
            sha = self._write_object(fid, chunks(), size, progress)
            with self._lock:
                vf = self._add_entry(fid, name, folder, size, sha, None)
        finally:
            with self._lock:
                self._reserved -= encrypted_size(size)
        self._notify("files")
        return vf

    def import_bytes(self, data: bytes, name: str, folder: str = "/",
                     source: Optional[dict] = None) -> VaultFile:
        self._require()
        with self._lock:
            self._reserve(encrypted_size(len(data)))
        fid = secrets.token_hex(16)
        try:
            chunks = [data[i:i + CHUNK] for i in range(0, len(data), CHUNK)] or [b""]
            sha = self._write_object(fid, iter(chunks), len(data))
            with self._lock:
                vf = self._add_entry(fid, name, folder, len(data), sha, source)
        finally:
            with self._lock:
                self._reserved -= encrypted_size(len(data))
        self._notify("files")
        return vf

    def export_file(self, fid: str, dest: str) -> str:
        f = self._get(fid)
        dest_path = Path(dest)
        if dest_path.is_dir():
            dest_path = dest_path / f.name
        h = hashlib.sha256()
        tmp = dest_path.with_name(dest_path.name + ".part")
        with open(tmp, "wb") as out:
            for data in self.iter_chunks(fid):
                h.update(data)
                out.write(data)
        if f.sha256 and h.hexdigest() != f.sha256:
            tmp.unlink()
            raise VaultError(tr("el contenido no coincide con su huella"))
        os.replace(tmp, dest_path)
        return str(dest_path)

    def open_temp(self, fid: str) -> str:
        """Descifra a una carpeta temporal (se borra al bloquear la bóveda)."""
        f = self._get(fid)
        if self._temp_dir is None:
            self._temp_dir = Path(tempfile.mkdtemp(prefix="katphi-vault-"))
        target = self._temp_dir / fid[:8]
        target.mkdir(exist_ok=True)
        return self.export_file(fid, str(target / f.name))

    def _wipe_temp(self) -> None:
        if self._temp_dir and self._temp_dir.exists():
            for p in self._temp_dir.rglob("*"):
                if p.is_file():
                    try:
                        size = p.stat().st_size
                        with open(p, "r+b") as fh:
                            fh.write(b"\0" * min(size, 64 * 1024 * 1024))
                    except OSError:
                        pass
            shutil.rmtree(self._temp_dir, ignore_errors=True)
        self._temp_dir = None

    def delete(self, fid: str) -> None:
        self._get(fid)
        with self._lock:
            self._index["files"].pop(fid, None)
            self._save_index()
        try:
            self._object_path(fid).unlink()
        except FileNotFoundError:
            pass
        self._notify("files")

    def rename(self, fid: str, name: str) -> VaultFile:
        f = self._get(fid)
        name = name.strip().replace("/", "_")[:200]
        if not name:
            raise VaultError(tr("nombre vacío"))
        with self._lock:
            d = self._index["files"][fid]
            d["name"] = self._unique_name(f.folder, name, exclude=fid)
            d["modified"] = time.time()
            self._save_index()
        self._notify("files")
        return self._get(fid)

    def move(self, fid: str, folder: str) -> VaultFile:
        f = self._get(fid)
        folder = norm_folder(folder)
        with self._lock:
            self._ensure_folder(folder)
            d = self._index["files"][fid]
            d["folder"] = folder
            d["name"] = self._unique_name(folder, f.name, exclude=fid)
            self._save_index()
        self._notify("files")
        return self._get(fid)

    # ── Carpetas ─────────────────────────────────────────────────────────

    def _ensure_folder(self, folder: str) -> None:
        parts = folder.strip("/").split("/") if folder != "/" else []
        for i in range(len(parts) + 1):
            p = "/" + "/".join(parts[:i])
            if p not in self._index["folders"]:
                self._index["folders"].append(p)

    def mkdir(self, folder: str) -> str:
        self._require()
        folder = norm_folder(folder)
        with self._lock:
            self._ensure_folder(folder)
            self._save_index()
        self._notify("files")
        return folder

    def rmdir(self, folder: str) -> None:
        self._require()
        folder = norm_folder(folder)
        if folder == "/":
            raise VaultError(tr("no se puede borrar la carpeta raíz"))
        inside = [k for k, f in self._index["files"].items()
                  if f["folder"] == folder or f["folder"].startswith(folder + "/")]
        for fid in inside:
            self.delete(fid)
        with self._lock:
            self._index["folders"] = [p for p in self._index["folders"]
                                      if p != folder and not p.startswith(folder + "/")]
            self._save_index()
        self._notify("files")

    def rename_folder(self, folder: str, new_name: str) -> str:
        self._require()
        folder = norm_folder(folder)
        if folder == "/":
            raise VaultError(tr("no se puede renombrar la raíz"))
        parent = folder.rsplit("/", 1)[0] or "/"
        target = norm_folder(parent + "/" + new_name.replace("/", "_"))
        with self._lock:
            self._index["folders"] = [target + p[len(folder):] if (p == folder or p.startswith(folder + "/"))
                                      else p for p in self._index["folders"]]
            for f in self._index["files"].values():
                if f["folder"] == folder or f["folder"].startswith(folder + "/"):
                    f["folder"] = target + f["folder"][len(folder):]
            self._ensure_folder(target)
            self._save_index()
        self._notify("files")
        return target

    def listdir(self, folder: str = "/") -> dict:
        self._require()
        folder = norm_folder(folder)
        prefix = folder.rstrip("/") + "/"
        subfolders = sorted({p[len(prefix):].split("/")[0] for p in self._index["folders"]
                             if p.startswith(prefix) and p != folder and p != "/"})
        files = [VaultFile.from_dict(f).to_dict() for f in self._index["files"].values()
                 if f["folder"] == folder]
        files.sort(key=lambda f: f["name"].lower())
        return {"folder": folder, "folders": subfolders, "files": files}

    def search(self, text: str) -> List[dict]:
        self._require()
        q = text.lower()
        return [VaultFile.from_dict(f).to_dict() for f in self._index["files"].values()
                if q in f["name"].lower()]

    def all_folders(self) -> List[str]:
        self._require()
        return sorted(self._index["folders"])

    # ── Archivos entrantes (transferencias) ──────────────────────────────

    def begin_incoming(self, size: int, name: str, folder: str, sha256: str,
                       source: Optional[dict] = None, fid: Optional[str] = None) -> IncomingFile:
        self._require()
        with self._lock:
            if fid and fid in self._incoming:
                return self._incoming[fid]
            self._reserve(encrypted_size(size))
            fid = fid or secrets.token_hex(16)
            inc = IncomingFile(self, fid, size, name[:200], norm_folder(folder), source, sha256)
            path = inc.path
            path.parent.mkdir(exist_ok=True)
            if not path.exists():
                with open(path, "wb") as f:
                    f.truncate(encrypted_size(size))
            self._incoming[fid] = inc
            return inc

    def _finish_incoming(self, inc: IncomingFile) -> VaultFile:
        h = hashlib.sha256()
        n = inc.chunks
        key = ChaCha20Poly1305(self._file_key(inc.fid))
        with open(inc.path, "rb") as fh:
            for i in range(n):
                ct = fh.read(ENC_CHUNK if i < n - 1 else inc.chunk_len(i) + TAG)
                h.update(key.decrypt(_chunk_nonce(i, i == n - 1), ct, inc.fid.encode()))
        if inc.sha256 and h.hexdigest() != inc.sha256:
            self._abort_incoming(inc)
            raise VaultError(tr("el archivo recibido no coincide con su huella"))
        target = self._object_path(inc.fid)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(inc.path, target)
        with self._lock:
            self._incoming.pop(inc.fid, None)
            self._reserved -= encrypted_size(inc.size)
            vf = self._add_entry(inc.fid, inc.name, inc.folder, inc.size, h.hexdigest(), inc.source)
        self._notify("files")
        return vf

    def _abort_incoming(self, inc: IncomingFile) -> None:
        with self._lock:
            if self._incoming.pop(inc.fid, None) is not None:
                self._reserved -= encrypted_size(inc.size)
        try:
            inc.path.unlink()
        except FileNotFoundError:
            pass

    # ── Mensajes ─────────────────────────────────────────────────────────

    def _open_store(self) -> None:
        if self.store is None:
            self.store = MessageStore(self.path / "messages.db", _subkey(self._require(), b"messages"))


class MessageStore:
    """SQLite con cada valor cifrado. Las claves de fila son HMAC de los ids
    reales: en el disco no se ve con quién hablas ni qué dices."""

    def __init__(self, path: Path, key: bytes):
        self.key = key
        self.aead = ChaCha20Poly1305(key)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v BLOB);
                CREATE TABLE IF NOT EXISTS msgs (id TEXT PRIMARY KEY, conv TEXT, ts INTEGER, v BLOB);
                CREATE INDEX IF NOT EXISTS msgs_conv ON msgs(conv, ts);
            """)

    def _h(self, kind: str, value: str) -> str:
        import hmac
        return hmac.new(self.key, f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()[:40]

    def _enc(self, aad: str, obj) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + self.aead.encrypt(nonce, json.dumps(obj, ensure_ascii=False).encode(),
                                         aad.encode())

    def _dec(self, aad: str, blob: bytes):
        return json.loads(self.aead.decrypt(blob[:12], blob[12:], aad.encode()))

    def put(self, key: str, value) -> None:
        hk = self._h("kv", key)
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (hk, self._enc(hk, value)))
            self.db.commit()

    def get(self, key: str, default=None):
        hk = self._h("kv", key)
        with self.lock:
            row = self.db.execute("SELECT v FROM kv WHERE k=?", (hk,)).fetchone()
        return self._dec(hk, row[0]) if row else default

    def delete(self, key: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM kv WHERE k=?", (self._h("kv", key),))
            self.db.commit()

    def add_msg(self, conv: str, msg: dict) -> bool:
        """Guarda un mensaje (``msg["id"]`` único). False si ya existía."""
        hid = self._h("msg", msg["id"])
        hc = self._h("conv", conv)
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO msgs VALUES (?, ?, ?, ?)",
                                  (hid, hc, int(msg.get("ts", 0)), self._enc(hid, msg)))
            self.db.commit()
            return cur.rowcount > 0

    def update_msg(self, conv: str, msg: dict) -> None:
        hid = self._h("msg", msg["id"])
        with self.lock:
            self.db.execute("UPDATE msgs SET v=? WHERE id=?", (self._enc(hid, msg), hid))
            self.db.commit()

    def get_msg(self, msg_id: str) -> Optional[dict]:
        hid = self._h("msg", msg_id)
        with self.lock:
            row = self.db.execute("SELECT v FROM msgs WHERE id=?", (hid,)).fetchone()
        return self._dec(hid, row[0]) if row else None

    def msgs(self, conv: str, limit: int = 100, before: Optional[int] = None) -> List[dict]:
        hc = self._h("conv", conv)
        with self.lock:
            if before is None:
                rows = self.db.execute("SELECT id, v FROM msgs WHERE conv=? ORDER BY ts DESC LIMIT ?",
                                       (hc, limit)).fetchall()
            else:
                rows = self.db.execute("SELECT id, v FROM msgs WHERE conv=? AND ts<? "
                                       "ORDER BY ts DESC LIMIT ?", (hc, before, limit)).fetchall()
        return [self._dec(i, v) for i, v in reversed(rows)]

    def delete_conv(self, conv: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM msgs WHERE conv=?", (self._h("conv", conv),))
            self.db.commit()

    def close(self) -> None:
        with self.lock:
            self.db.close()
