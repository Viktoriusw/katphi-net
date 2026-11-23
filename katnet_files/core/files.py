"""
Katphi Files: intercambio de archivos entre usuarios de Katphi Net.

Enviar
    Se crea una oferta: id de transferencia, nombre, tamaño, SHA-256 del
    archivo, raíz de las huellas de los bloques (``hroot``) y un token
    secreto. Quien tiene el token puede pedir bloques al remitente. La oferta
    viaja en un sobre cifrado de extremo a extremo: directamente a otro
    usuario (``k: foffer``) o, con Katphi Chat, como adjunto de un mensaje.

Recibir
    Se pide la lista de huellas de bloque (verificada contra ``hroot``) y se
    descargan los bloques en paralelo, verificando cada uno. Se puede pausar
    y reanudar, también tras reiniciar. El destino es:

    - una carpeta del disco (Descargas/Katphi por defecto), sin Katphi Chat;
    - la bóveda cifrada, si Katphi Chat está instalado (siempre para los
      adjuntos del chat; a elección para las ofertas directas).

El estado (ofertas, transferencias, archivos compartidos) se guarda cifrado
con una clave derivada de tu clave de usuario. Todo viaja por las conexiones
cifradas de la red (por Tor en modo Tor).
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from cryptography.hazmat.primitives import hashes as chashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from katnet.blobs import CHUNK, chunk_count
from katnet.host import Connection, Host, RequestError
from katnet.identity import KeyPair, b64, unb64, write_secret
from katnet.ratelimit import RateMeter
from katnet.plus import FREE_MAX_FILE_BYTES, PlusRequired, PlusUnverified, fmt_mb
from katnet.plus_ticket import ticket_valid
from katnet.users import Users, new_id, now_ms

logger = logging.getLogger(__name__)

PARALLEL = 4
AUTO_DOWNLOAD_DEFAULT = 5 * 1024 * 1024
OFFER_RETRY = 60
MAX_OFFERS = 300
OFFER_FIELDS = ("xfer", "name", "size", "sha256", "hroot", "chunks", "token", "mime", "plus")


class TransferError(Exception):
    pass


class VaultUnavailable(TransferError):
    pass


def hroot_of(hashes: bytes) -> str:
    return hashlib.sha256(b"katphi-net chunks\0" + hashes).hexdigest()


def _hash_path(path: Path):
    whole = hashlib.sha256()
    chunks = []
    with open(path, "rb") as fh:
        while True:
            data = fh.read(CHUNK)
            if not data:
                break
            whole.update(data)
            chunks.append(hashlib.sha256(data).digest())
    if not chunks:
        chunks.append(hashlib.sha256(b"").digest())
    return whole.hexdigest(), b"".join(chunks)


def clean_offer(f: dict, sender: str) -> dict:
    """Valida una oferta recibida (de un mensaje o una oferta directa)."""
    out = {k: f[k] for k in OFFER_FIELDS if k in f}
    out["name"] = os.path.basename(str(out.get("name", "archivo")).replace("\\", "/"))[:200] or "archivo"
    if out["name"] in (".", ".."):
        out["name"] = "archivo"
    out["size"] = max(0, int(out.get("size", 0)))
    out["chunks"] = int(out.get("chunks", chunk_count(out["size"])))
    out["sources"] = [s for s in f.get("sources", [sender])[:20] if isinstance(s, str)]
    return out


def offer_allowed(offer: dict, sender: str, at: Optional[float] = None) -> bool:
    """Los clientes oficiales solo aceptan archivos de más de 100 MB de quien
    tiene Katphi Net Plus: la oferta debe llevar su ticket, válido en ``at``
    (cuando llegó; ahora si es None)."""
    try:
        size = int(offer.get("size", 0) or 0)
    except (TypeError, ValueError):
        return False
    if size <= FREE_MAX_FILE_BYTES:
        return True
    try:
        key = unb64(sender)
    except Exception:
        return False
    return ticket_valid(offer.get("plus"), key, at=at)


def unique_path(folder: Path, name: str) -> Path:
    target = folder / name
    stem, suffix = os.path.splitext(name)
    n = 1
    while target.exists():
        n += 1
        target = folder / f"{stem} ({n}){suffix}"
    return target


# ── Estado cifrado ───────────────────────────────────────────────────────

class FileState:
    """Diccionario JSON cifrado en el disco (clave derivada de la de usuario)."""

    def __init__(self, path: Path, user_key: KeyPair):
        self.path = Path(path)
        key = HKDF(algorithm=chashes.SHA256(), length=32, salt=None,
                   info=b"katphi-files state v1").derive(user_key.seed())
        self._aead = ChaCha20Poly1305(key)
        self._lock = threading.Lock()
        self.data: dict = {}
        self.load()

    def load(self) -> None:
        try:
            raw = self.path.read_bytes()
            self.data = json.loads(self._aead.decrypt(raw[:12], raw[12:], b"katphi-files"))
        except FileNotFoundError:
            self.data = {}
        except Exception as e:
            logger.warning(tr("Estado de Katphi Files ilegible (%s): se empieza de cero"), e)
            self.data = {}

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def put(self, key: str, value) -> None:
        with self._lock:
            self.data[key] = value
            nonce = secrets.token_bytes(12)
            blob = json.dumps(self.data, separators=(",", ":")).encode()
            write_secret(self.path, nonce + self._aead.encrypt(nonce, blob, b"katphi-files"))


# ── Destino: carpeta del disco ───────────────────────────────────────────

class FolderIncoming:
    """Archivo que se descarga por bloques (en cualquier orden) a una carpeta."""

    def __init__(self, partial_dir: Path, dest: Path, fid: str, size: int, name: str, sha256: str):
        self.fid = fid
        self.size = size
        self.name = name
        self.sha256 = sha256
        self.dest = Path(dest)
        self.chunks = chunk_count(size)
        self.done: set = set()
        partial_dir.mkdir(parents=True, exist_ok=True)
        self.part = partial_dir / f"{fid}.part"
        if not self.part.exists():
            with open(self.part, "wb") as f:
                f.truncate(size)

    def chunk_len(self, i: int) -> int:
        return max(0, min(CHUNK, self.size - i * CHUNK))

    def write_chunk(self, i: int, data: bytes) -> None:
        if not 0 <= i < self.chunks or len(data) != self.chunk_len(i):
            raise TransferError(tr("bloque no válido"))
        with open(self.part, "r+b") as f:
            f.seek(i * CHUNK)
            f.write(data)
        self.done.add(i)

    def finalize(self) -> Path:
        if len(self.done) < self.chunks:
            raise TransferError(tr("faltan bloques"))
        sha, _ = _hash_path(self.part)
        if self.sha256 and sha != self.sha256:
            self.abort()
            raise TransferError(tr("el archivo recibido no coincide con su huella"))
        self.dest.mkdir(parents=True, exist_ok=True)
        target = unique_path(self.dest, self.name)
        os.replace(self.part, target)
        return target

    def abort(self) -> None:
        try:
            self.part.unlink()
        except FileNotFoundError:
            pass


class Transfer:
    def __init__(self, record: dict):
        self.r = record
        self.rx = RateMeter(3)
        self.task: Optional[asyncio.Task] = None
        self.incoming = None            # FolderIncoming o IncomingFile de la bóveda
        self.hashes: Optional[bytes] = None

    @property
    def xfer(self) -> str:
        return self.r["xfer"]

    def view(self) -> dict:
        r = self.r
        total = r["offer"]["chunks"]
        done = len(r.get("done", []))
        return {"xfer": r["xfer"], "name": r["offer"]["name"], "size": r["offer"]["size"],
                "state": r["state"], "progress": done / total if total else 0,
                "speed": round(self.rx.rate), "conv": r.get("conv"), "msg": r.get("msg"),
                "error": r.get("error", ""), "vault_id": r.get("vault_id"), "direction": "in",
                "from": Users.uid(r["from"]) if r.get("from") else "",
                "from_nick": r.get("from_nick", ""), "target": r.get("target", "folder"),
                "path": r.get("path", ""), "created": r.get("created", 0)}


class FileService:
    def __init__(self, host: Host, users: Users, data_dir: Path,
                 downloads_dir: Callable[[], Path]):
        self.host = host
        self.users = users
        self.state = FileState(Path(data_dir) / "files" / "state.bin", users.key)
        self.partial_dir = Path(data_dir) / "files" / "partial"
        self.downloads_dir = downloads_dir
        self.vault = None                   # bóveda de Katphi Chat, si está
        self.messenger = None               # mensajería de Katphi Chat, si está
        self.shares: Dict[str, dict] = {}   # xfer -> {kind, fid|path, token, hashes(b64)}
        self.transfers: Dict[str, Transfer] = {}
        self.uploads: Dict[str, dict] = {}  # xfer -> {name, sent, rate}
        self.max_share_size: Optional[int] = None    # None = sin límite (Katphi Net Plus)
        # Ticket Plus propio para una clave (lo fija FilesFeature: NetNode.plus_ticket)
        self.plus_ticket: Callable[..., Optional[dict]] = lambda key, at=None: None
        self.auto_download = AUTO_DOWNLOAD_DEFAULT
        self.listeners: List[Callable[[str, object], None]] = []
        self.active = False
        self._retry_task: Optional[asyncio.Task] = None
        host.set_handler("file.chunk", self._on_chunk)
        host.set_handler("file.hashes", self._on_hashes)
        users.dm_handlers["foffer"] = self._on_offer

    def emit(self, event: str, data) -> None:
        for cb in list(self.listeners):
            try:
                cb(event, data)
            except Exception:
                logger.exception(tr("Error en un oyente de archivos"))

    @property
    def vault_ready(self) -> bool:
        return self.vault is not None and self.vault.unlocked

    # ── Ciclo de vida ────────────────────────────────────────────────────

    def start(self) -> None:
        if self.active:
            return
        self.active = True
        self.shares = dict(self.state.get("shares", {}))
        for rec in self.state.get("transfers", []):
            t = Transfer(rec)
            self.transfers[t.xfer] = t
            if rec["state"] in ("downloading", "queued"):
                rec["state"] = "queued"
                self._spawn(t)
        self._retry_task = self.host.spawn(self._retry_loop())
        self.emit("transfers", self.list_transfers())

    def stop(self) -> None:
        if not self.active:
            return
        for t in self.transfers.values():
            if t.task:
                t.task.cancel()
        if self._retry_task:
            self._retry_task.cancel()
        self._save_transfers()
        self.active = False
        self.transfers.clear()
        self.shares.clear()

    def _save_transfers(self) -> None:
        self.state.put("transfers", [t.r for t in self.transfers.values()
                                     if t.r["state"] not in ("cancelled",)][-300:])

    def _save_shares(self) -> None:
        self.state.put("shares", self.shares)

    # ── Integración con Katphi Chat ──────────────────────────────────────

    def attach_chat(self, vault, messenger) -> None:
        self.vault = vault
        self.messenger = messenger
        messenger.files = self
        messenger.listeners.append(self._on_messenger_event)

    def detach_chat(self) -> None:
        if self.messenger is not None:
            self.messenger.files = None
            try:
                self.messenger.listeners.remove(self._on_messenger_event)
            except ValueError:
                pass
        self.vault = self.messenger = None
        self.on_vault_event("locked")

    def on_vault_event(self, what: str) -> None:
        """La bóveda se ha abierto o cerrado: las descargas a ella siguen o esperan."""
        if not self.active:
            return
        for t in list(self.transfers.values()):
            if t.r.get("target") != "vault":
                continue
            if what in ("locked", "replaced") and t.r["state"] in ("queued", "downloading"):
                t.r["wait_vault"] = True
                if t.task:
                    t.task.cancel()
            elif what == "unlocked" and t.r.pop("wait_vault", False) and t.r["state"] in ("paused", "error", "queued"):
                t.r["state"] = "queued"
                t.r.pop("error", None)
                self._spawn(t)
        self.emit("transfers", self.list_transfers())

    # ── Compartir ────────────────────────────────────────────────────────

    def _check_size(self, size: int) -> None:
        """Sin Katphi Net Plus solo se comparten archivos de hasta max_share_size."""
        limit = self.max_share_size
        if limit is not None and size > limit:
            raise PlusRequired(tr("Enviar archivos de más de {value}", value=fmt_mb(limit)))
        if size > FREE_MAX_FILE_BYTES and self._own_ticket() is None:
            # Con Plus pero sin ticket: los demás clientes oficiales rechazarían la oferta
            raise PlusUnverified(tr("Enviar archivos de más de {value}", value=fmt_mb(FREE_MAX_FILE_BYTES)))

    def _own_ticket(self) -> Optional[dict]:
        return self.plus_ticket(unb64(self.users.me))

    async def offer_from_vault(self, fid: str) -> dict:
        if not self.vault_ready:
            raise VaultUnavailable(tr("abre la bóveda para compartir sus archivos"))
        vault = self.vault
        f = vault.get(fid)
        self._check_size(f.size)

        def hashes():
            out = []
            whole = hashlib.sha256()
            for data in vault.iter_chunks(fid):
                whole.update(data)
                out.append(hashlib.sha256(data).digest())
            return whole.hexdigest(), b"".join(out)
        sha, hs = await asyncio.get_running_loop().run_in_executor(None, hashes)
        return self._register_share({"kind": "vault", "fid": fid}, f.name, f.size, sha, hs, f.mime)

    async def offer_from_path(self, path: str) -> dict:
        p = Path(path).expanduser()
        if not p.is_file():
            raise FileNotFoundError(path)
        self._check_size(p.stat().st_size)
        sha, hs = await asyncio.get_running_loop().run_in_executor(None, _hash_path, p)
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        st = p.stat()
        return self._register_share({"kind": "path", "path": str(p), "mtime": st.st_mtime},
                                    p.name, st.st_size, sha, hs, mime)

    def _register_share(self, src: dict, name: str, size: int, sha: str, hashes: bytes,
                        mime: str) -> dict:
        xfer = secrets.token_hex(12)
        token = b64(secrets.token_bytes(24))
        self.shares[xfer] = dict(src, token=token, hashes=b64(hashes), size=size, name=name,
                                 created=time.time())
        self._save_shares()
        offer = {"xfer": xfer, "name": name[:200], "size": size, "sha256": sha,
                 "hroot": hroot_of(hashes), "chunks": chunk_count(size), "token": token,
                 "mime": mime, "sources": [self.users.me]}
        if size > FREE_MAX_FILE_BYTES:
            ticket = self._own_ticket()
            if ticket is not None:
                offer["plus"] = ticket
        return offer

    def unshare(self, xfer: str) -> None:
        if self.shares.pop(xfer, None) is not None:
            self._save_shares()
        self.uploads.pop(xfer, None)

    def _share(self, h: dict) -> dict:
        share = self.shares.get(str(h.get("xfer", "")))
        if share is None or not secrets.compare_digest(share["token"], str(h.get("token", ""))):
            raise RequestError(tr("no autorizado"))
        return share

    async def _on_hashes(self, conn: Connection, h: dict, payload: bytes):
        if not self.active:
            raise RequestError(tr("no disponible"))
        share = self._share(h)
        return {"n": len(unb64(share["hashes"])) // 32}, unb64(share["hashes"])

    async def _on_chunk(self, conn: Connection, h: dict, payload: bytes):
        if not self.active:
            raise RequestError(tr("no disponible"))
        share = self._share(h)
        i = int(h.get("i", -1))
        n = chunk_count(share["size"])
        if not 0 <= i < n:
            raise RequestError(tr("bloque fuera de rango"))
        loop = asyncio.get_running_loop()
        if share["kind"] == "vault":
            if not self.vault_ready:
                raise RequestError(tr("el remitente tiene la bóveda cerrada"))
            data = await loop.run_in_executor(None, self.vault.read_chunk, share["fid"], i)
        else:
            def read():
                p = Path(share["path"])
                if abs(p.stat().st_mtime - share["mtime"]) > 1:
                    raise RequestError(tr("el archivo ha cambiado en el disco"))
                with open(p, "rb") as fh:
                    fh.seek(i * CHUNK)
                    return fh.read(CHUNK)
            data = await loop.run_in_executor(None, read)
        up = self.uploads.setdefault(h["xfer"], {"name": share["name"], "sent": 0, "rate": RateMeter(3)})
        up["sent"] += len(data)
        up["rate"].add(len(data))
        return {"i": i}, data

    # ── Ofertas directas (sin chat) ──────────────────────────────────────

    def _peers_seen(self, pub: str, nick: str) -> None:
        peers = self.state.get("peers", {})
        p = peers.get(pub, {})
        p["nick"] = (nick or p.get("nick", ""))[:32]
        p["ts"] = now_ms()
        peers[pub] = p
        if len(peers) > 200:
            peers = dict(sorted(peers.items(), key=lambda kv: -kv[1].get("ts", 0))[:200])
        self.state.put("peers", peers)

    def recent_peers(self) -> List[dict]:
        out = [{"user_id": Users.uid(pub), "nick": p.get("nick", ""), "ts": p.get("ts", 0),
                "online": self.users.online(pub)}
               for pub, p in self.state.get("peers", {}).items()]
        out.sort(key=lambda p: -p["ts"])
        return out

    async def send_to_user(self, user_id: str, paths: Optional[List[str]] = None,
                           fids: Optional[List[str]] = None, note: str = "") -> List[dict]:
        pub = Users.pub_b64(user_id)
        if pub == self.users.me:
            raise ValueError(tr("ese es tu propio ID"))
        offers = [await self.offer_from_path(p) for p in (paths or [])]
        offers += [await self.offer_from_vault(fid) for fid in (fids or [])]
        if not offers:
            raise ValueError(tr("elige al menos un archivo"))
        sent = self.state.get("sent", [])
        out = []
        for offer in offers:
            body = {"k": "foffer", "id": new_id(), "offer": offer, "nick": self.users.nick,
                    "note": (note or "")[:500], "ts": now_ms()}
            rec = {"id": body["id"], "to": pub, "name": offer["name"], "size": offer["size"],
                   "xfer": offer["xfer"], "ts": body["ts"], "state": "sending", "body": body,
                   "tries": 0}
            sent.append(rec)
            out.append(rec)
        self.state.put("sent", sent[-MAX_OFFERS:])
        self._peers_seen(pub, self.users.known_nick(pub))
        for rec in out:
            await self._deliver_offer(rec)
        self.emit("sent", self.sent_offers())
        return [self._sent_view(r) for r in out]

    async def _deliver_offer(self, rec: dict) -> None:
        result = await self.users.send(rec["to"], rec["body"])
        rec["state"] = {"direct": "delivered", "mailbox": "sent"}.get(result or "", "pending")
        rec["tries"] = rec.get("tries", 0) + 1
        sent = self.state.get("sent", [])
        for i, r in enumerate(sent):
            if r["id"] == rec["id"]:
                sent[i] = rec
        self.state.put("sent", sent)

    async def _retry_loop(self) -> None:
        while self.active:
            await asyncio.sleep(OFFER_RETRY)
            for rec in [r for r in self.state.get("sent", []) if r["state"] == "pending"]:
                if rec.get("tries", 0) > 200:
                    rec["state"] = "failed"
                    continue
                try:
                    await self._deliver_offer(rec)
                except Exception:
                    logger.debug(tr("Reintento de oferta fallido"), exc_info=True)
            self.emit("sent", self.sent_offers())

    @staticmethod
    def _sent_view(r: dict) -> dict:
        return {"id": r["id"], "to": Users.uid(r["to"]), "name": r["name"], "size": r["size"],
                "ts": r["ts"], "state": r["state"], "xfer": r["xfer"]}

    def sent_offers(self) -> List[dict]:
        out = [self._sent_view(r) for r in self.state.get("sent", [])]
        for v in out:
            up = self.uploads.get(v["xfer"])
            v["served"] = up["sent"] if up else 0
        out.sort(key=lambda r: -r["ts"])
        return out

    def cancel_sent(self, oid: str) -> None:
        sent = self.state.get("sent", [])
        for r in sent:
            if r["id"] == oid:
                self.unshare(r["xfer"])
        self.state.put("sent", [r for r in sent if r["id"] != oid])
        self.emit("sent", self.sent_offers())

    def _blocked(self, pub: str) -> bool:
        if pub in self.state.get("blocked", []):
            return True
        m = self.messenger
        return bool(m is not None and m.active and m._blocked(pub))

    def _on_offer(self, sender: str, body: dict, eid: str) -> bool:
        if not self.active:
            return False
        if sender == self.users.me or self._blocked(sender):
            return True
        f = body.get("offer")
        if not isinstance(f, dict) or not f.get("xfer") or not f.get("token"):
            return True
        offers = self.state.get("offers", [])
        oid = str(body.get("id", ""))[:40] or new_id()
        if any(o["id"] == oid for o in offers):
            return True
        if not offer_allowed(f, sender):
            logger.info(tr("Oferta de %s MB de %s sin Katphi Net Plus: rechazada"),
                        int(f.get("size", 0) or 0) // (1024 * 1024), sender[:8])
            return True
        nick = str(body.get("nick", ""))[:32]
        offers.append({"id": oid, "from": sender, "nick": nick, "offer": clean_offer(f, sender),
                       "note": str(body.get("note", ""))[:500], "ts": now_ms(), "state": "new"})
        self.state.put("offers", offers[-MAX_OFFERS:])
        self._peers_seen(sender, nick)
        self.emit("offer", self._offer_view(offers[-1]))
        self.emit("offers", self.offers())
        return True

    def _offer_view(self, o: dict) -> dict:
        t = self.transfers.get(o["offer"]["xfer"])
        return {"id": o["id"], "from": Users.uid(o["from"]), "nick": o.get("nick", ""),
                "name": o["offer"]["name"], "size": o["offer"]["size"],
                "mime": o["offer"].get("mime", ""), "note": o.get("note", ""), "ts": o["ts"],
                "state": o["state"], "transfer": t.view() if t else None}

    def offers(self) -> List[dict]:
        out = [self._offer_view(o) for o in self.state.get("offers", []) if o["state"] != "declined"]
        out.sort(key=lambda o: -o["ts"])
        return out

    def accept_offer(self, oid: str, target: str = "folder", folder: Optional[str] = None) -> dict:
        offers = self.state.get("offers", [])
        o = next((x for x in offers if x["id"] == oid), None)
        if o is None:
            raise ValueError(tr("oferta desconocida"))
        if target == "vault" and not self.vault_ready:
            raise VaultUnavailable(tr("abre la bóveda (Katphi Chat) para guardar ahí"))
        o["state"] = "accepted"
        self.state.put("offers", offers)
        view = self.download_offer(o["offer"], o["from"], o.get("nick", ""), target=target,
                                   folder=folder or ("/Recibidos/" + (o.get("nick") or "otros").replace("/", "_")
                                                     if target == "vault" else None))
        self.emit("offers", self.offers())
        return view

    def decline_offer(self, oid: str) -> None:
        offers = self.state.get("offers", [])
        self.state.put("offers", [o for o in offers if o["id"] != oid])
        self.emit("offers", self.offers())

    def block_sender(self, user_id: str) -> None:
        pub = Users.pub_b64(user_id)
        blocked = self.state.get("blocked", [])
        if pub not in blocked:
            blocked.append(pub)
            self.state.put("blocked", blocked)
        self.state.put("offers", [o for o in self.state.get("offers", []) if o["from"] != pub])
        self.emit("offers", self.offers())

    # ── Adjuntos del chat ────────────────────────────────────────────────

    def _on_messenger_event(self, event: str, data) -> None:
        if event != "msg" or not self.active or self.messenger is None:
            return
        msg = data["msg"]
        f = msg.get("file")
        if not f or msg.get("out") or not f.get("xfer"):
            return
        if 0 < int(f.get("size", 0)) <= self.auto_download:
            conv = self.messenger._conv(data["conv"])
            if conv and not conv.get("request"):
                self.download(data["conv"], msg["id"], auto=True)

    def download(self, conv_id: str, msg_id: str, folder: Optional[str] = None,
                 auto: bool = False) -> dict:
        """Descarga el adjunto de un mensaje del chat a la bóveda."""
        m = self.messenger
        if m is None or not m.active:
            raise VaultUnavailable(tr("abre la bóveda para descargar adjuntos"))
        msg = m.store.get_msg(msg_id)
        if not msg or not msg.get("file"):
            raise ValueError(tr("ese mensaje no tiene archivo"))
        offer = msg["file"]
        conv = m._conv(conv_id) or {}
        title = m._conv_view(conv).get("title", "") if conv else ""
        # El ticket tiene que ser de quien envió el mensaje, no de una fuente declarada
        sender = Users.pub_b64(msg["from"]) if msg.get("from") else offer.get("sources", [""])[0]
        if not offer_allowed(offer, sender, at=(msg.get("ts") or 0) / 1000 or None):
            raise PermissionError(tr("El archivo pasa de {value} y quien lo envía no tiene Katphi Net Plus verificado.", value=fmt_mb(FREE_MAX_FILE_BYTES)))
        return self.download_offer(offer, sender, msg.get("nick", ""), target="vault",
                                   folder=folder or ("/Recibidos/" + (title or "otros").replace("/", "_")),
                                   conv=conv_id, msg=msg_id, auto=auto)

    def _mark_message(self, r: dict, fid: str) -> None:
        m = self.messenger
        if m is None or not m.active or not r.get("msg"):
            return
        msg = m.store.get_msg(r["msg"])
        if msg and msg.get("file"):
            msg["file"]["vault_id"] = fid
            m._update_message(r["conv"], msg)

    # ── Descargas ────────────────────────────────────────────────────────

    def download_offer(self, offer: dict, sender: str, nick: str = "", *, target: str = "folder",
                       folder: Optional[str] = None, conv: Optional[str] = None,
                       msg: Optional[str] = None, auto: bool = False) -> dict:
        xfer = offer["xfer"]
        existing = self.transfers.get(xfer)
        if existing and existing.r["state"] in ("queued", "downloading", "done"):
            return existing.view()
        rec = {"xfer": xfer, "offer": offer, "conv": conv, "msg": msg, "state": "queued",
               "done": [], "target": target, "folder": folder or "",
               "from": sender or (offer.get("sources") or [""])[0], "from_nick": nick,
               "fid": None, "created": time.time(), "auto": auto}
        t = Transfer(rec)
        self.transfers[xfer] = t
        self._spawn(t)
        self._save_transfers()
        self.emit("transfer", t.view())
        return t.view()

    def pause(self, xfer: str) -> None:
        t = self.transfers.get(xfer)
        if t and t.r["state"] in ("queued", "downloading"):
            t.r["state"] = "paused"
            if t.task:
                t.task.cancel()
            self._save_transfers()
            self.emit("transfer", t.view())

    def resume(self, xfer: str) -> None:
        t = self.transfers.get(xfer)
        if t and t.r["state"] in ("paused", "error"):
            t.r["state"] = "queued"
            t.r.pop("error", None)
            self._spawn(t)
            self.emit("transfer", t.view())

    def cancel(self, xfer: str) -> None:
        t = self.transfers.get(xfer)
        if t is None:
            return
        if t.task:
            t.task.cancel()
        if t.r["state"] != "done":
            if t.incoming is not None:
                t.incoming.abort()
            elif t.r.get("target") == "folder" and t.r.get("fid"):
                try:
                    (self.partial_dir / f"{t.r['fid']}.part").unlink()
                except FileNotFoundError:
                    pass
            elif t.r.get("fid") and self.vault_ready:
                try:
                    self.vault.begin_incoming(t.r["offer"]["size"], "x", "/", "", fid=t.r["fid"]).abort()
                except Exception:
                    pass
        t.r["state"] = "cancelled"
        del self.transfers[xfer]
        self._save_transfers()
        self.emit("transfers", self.list_transfers())

    def clear_finished(self) -> None:
        for xfer, t in list(self.transfers.items()):
            if t.r["state"] == "done":
                del self.transfers[xfer]
        self._save_transfers()
        self.emit("transfers", self.list_transfers())

    def list_transfers(self) -> List[dict]:
        out = [t.view() for t in self.transfers.values()]
        for xfer, up in self.uploads.items():
            out.append({"xfer": xfer, "name": up["name"], "direction": "out", "state": "serving",
                        "sent": up["sent"], "speed": round(up["rate"].rate)})
        return out

    def _spawn(self, t: Transfer) -> None:
        t.task = self.host.spawn(self._run(t))

    def _open_sink(self, t: Transfer):
        r = t.r
        offer = r["offer"]
        if r.get("target") == "vault":
            if not self.vault_ready:
                r["wait_vault"] = True
                raise VaultUnavailable(tr("la bóveda está cerrada: la descarga sigue al abrirla"))
            return self.vault.begin_incoming(
                offer["size"], offer["name"], r["folder"] or "/Recibidos", offer.get("sha256", ""),
                source={"user": Users.uid(r["from"]) if r["from"] else "",
                        "nick": r.get("from_nick", ""), "conv": r.get("conv")},
                fid=r.get("fid"))
        dest = Path(r["folder"]).expanduser() if r.get("folder") else self.downloads_dir()
        return FolderIncoming(self.partial_dir, dest, r.get("fid") or secrets.token_hex(16),
                              offer["size"], offer["name"], offer.get("sha256", ""))

    async def _run(self, t: Transfer) -> None:
        r = t.r
        offer = r["offer"]
        try:
            r["state"] = "downloading"
            self.emit("transfer", t.view())
            t.incoming = self._open_sink(t)
            r["fid"] = t.incoming.fid
            t.incoming.done = set(r.get("done", []))
            self._save_transfers()
            conn = await self._connect_source(offer)
            if t.hashes is None:
                hdr, hashes = await conn.request({"t": "file.hashes", "xfer": offer["xfer"],
                                                  "token": offer["token"]},
                                                 timeout=60 * self.host.timeout_scale)
                if hroot_of(hashes) != offer.get("hroot") or len(hashes) != 32 * offer["chunks"]:
                    raise TransferError(tr("la lista de bloques no coincide con la oferta"))
                t.hashes = hashes
            pending = [i for i in range(offer["chunks"]) if i not in t.incoming.done]
            queue: asyncio.Queue = asyncio.Queue()
            for i in pending:
                queue.put_nowait(i)
            last_save = [time.monotonic()]

            async def worker():
                nonlocal conn
                while not queue.empty():
                    i = queue.get_nowait()
                    for attempt in range(4):
                        try:
                            if conn.closed:
                                conn = await self._connect_source(offer)
                            _, data = await conn.request(
                                {"t": "file.chunk", "xfer": offer["xfer"], "token": offer["token"], "i": i},
                                timeout=90 * self.host.timeout_scale)
                            if hashlib.sha256(data).digest() != t.hashes[i * 32:(i + 1) * 32]:
                                raise TransferError(tr("bloque {i} dañado", i=i))
                            await asyncio.get_running_loop().run_in_executor(
                                None, t.incoming.write_chunk, i, data)
                            break
                        except (RequestError, ConnectionError, asyncio.TimeoutError, TransferError) as e:
                            if attempt == 3:
                                raise
                            logger.debug(tr("Reintento del bloque %s: %s"), i, e)
                            await asyncio.sleep(2 * (attempt + 1))
                    t.rx.add(len(data))
                    r["done"] = sorted(t.incoming.done)
                    if time.monotonic() - last_save[0] > 2:
                        last_save[0] = time.monotonic()
                        self._save_transfers()
                        self.emit("transfer", t.view())

            await asyncio.gather(*(worker() for _ in range(min(PARALLEL, max(1, len(pending))))))
            result = await asyncio.get_running_loop().run_in_executor(None, t.incoming.finalize)
            r["state"] = "done"
            t.incoming = None
            if r.get("target") == "vault":
                r["vault_id"] = result.fid
                self._mark_message(r, result.fid)
                share = {"kind": "vault", "fid": result.fid}
            else:
                r["path"] = str(result)
                st = result.stat()
                share = {"kind": "path", "path": str(result), "mtime": st.st_mtime}
            # Lo descargado también se puede servir a otros (p. ej. miembros del grupo)
            self.shares[offer["xfer"]] = dict(share, token=offer["token"], hashes=b64(t.hashes),
                                              size=offer["size"], name=offer["name"],
                                              created=time.time())
            self._save_shares()
            self.emit("done", t.view())
        except asyncio.CancelledError:
            if r["state"] == "downloading":
                r["state"] = "paused"
            raise
        except Exception as e:
            r["state"] = "paused" if isinstance(e, VaultUnavailable) else "error"
            r["error"] = str(e) or type(e).__name__
            if not isinstance(e, VaultUnavailable):
                logger.info(tr("Descarga de %s fallida: %s"), offer.get("name"), r["error"])
        finally:
            if r["state"] != "done" and t.incoming is not None:
                r["done"] = sorted(t.incoming.done)
            self._save_transfers()
            self.emit("transfer", t.view())

    async def _connect_source(self, offer: dict) -> Connection:
        for pub in offer.get("sources", []):
            if pub == self.users.me:
                continue
            try:
                return await self.users.connect_user(pub)
            except Exception:
                continue
        raise ConnectionError(tr("ninguna fuente disponible: el remitente no está conectado"))
