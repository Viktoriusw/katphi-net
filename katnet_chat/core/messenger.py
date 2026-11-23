"""
Mensajería de Katphi Net: chats directos, grupos y canales.

Identidad, localizador y entrega
    Los da la capa común de usuarios (katnet/users.py): ID de usuario = clave
    pública Ed25519, localizador firmado en la DHT, entrega directa o al
    buzón, sobres cifrados de extremo a extremo. Aquí se añaden los acuses de
    entrega y lectura y la cola de reintentos.

Grupos y canales
    Estado del grupo firmado por un administrador (miembros, roles, nombre,
    época de clave) con versión creciente. Cada época tiene una clave
    simétrica que se entrega sellada a cada miembro dentro del estado; al
    expulsar a alguien se cambia de época, y con ella el tema pubsub y el
    buzón del grupo (la etiqueta depende de la clave). Los mensajes van por
    pubsub entre los miembros conectados y al buzón del grupo para el resto.
    Canales: solo los administradores publican.

Grupos públicos y privados
    Un grupo público (``state["public"]``) se anuncia en el directorio
    (groupdir.py) y cualquiera puede unirse: el administrador conectado acepta
    solo las peticiones. Los expulsados quedan vetados (``settings["banned"]``).
    Crear o pasar un grupo a privado necesita Katphi Net Plus; los privados ya
    creados siguen funcionando aunque caduque.

Historial, contactos y estado de grupos se guardan cifrados en la bóveda.
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import logging
import random
import secrets
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

from katnet import pubsub as ps
from katnet.envelope import (EnvelopeError, envelope_group_tag, envelope_id, group_tag, open_group,
                             open_sealed, seal, seal_group)
from katnet.host import Connection, Host
from katnet.identity import KeyPair, b32, b64, short_id, unb32, unb64, verify
from katnet.kademlia import DHT
from katnet.mailbox import MailboxService, group_box
from katnet.plus import PlusRequired, PlusUnverified
from katnet.plus_ticket import SKEW_S as TICKET_SKEW_S, ticket_valid
from katnet.users import Users, new_id, now_ms
from katnet.wire import canonical

from .groupdir import ANNOUNCE_INTERVAL, GroupDirectory
from .vault import Vault

logger = logging.getLogger(__name__)

MAILBOX_POLL = 45
OUTBOX_RETRY = 30
GROUP_MESH = 8
MAX_TEXT = 4000
ROLES = ("owner", "admin", "member")
MAX_BANNED = 500
PUBLIC_JOINS_PER_MIN = 20       # entradas automáticas por grupo y minuto (contra avalanchas)


def sign_state(state: dict, key: KeyPair) -> dict:
    state = {k: v for k, v in state.items() if k != "sig"}
    state["by"] = b64(key.public)
    state["sig"] = b64(key.sign(b"katphi-net group-state\0" + canonical(state)))
    return state


def state_signature_ok(state: dict) -> bool:
    try:
        body = canonical({k: v for k, v in state.items() if k != "sig"})
        return verify(unb64(state["by"]), unb64(state["sig"]), b"katphi-net group-state\0" + body)
    except Exception:
        return False


def role_of(state: dict, user: str) -> Optional[str]:
    m = state.get("members", {}).get(user)
    return m.get("role") if isinstance(m, dict) else None


def is_admin(state: dict, user: str) -> bool:
    return role_of(state, user) in ("owner", "admin")


def encode_link(gid: str, inviter: bytes, secret: bytes) -> str:
    return "kn-g-" + b32(unb32(gid) + inviter + secret)


def decode_link(code: str) -> Tuple[str, bytes, bytes]:
    code = code.strip()
    if code.startswith("katphi:"):
        code = code[7:]
    if not code.startswith("kn-g-"):
        raise ValueError(tr("enlace de invitación no válido"))
    raw = unb32(code[5:])
    if len(raw) != 64:
        raise ValueError(tr("enlace de invitación no válido"))
    return b32(raw[:16]), raw[16:48], raw[48:]


PRIVATE_PROOF_DOMAIN = b"katnet-private-group/v1\0"


def private_proof_body(gid: str, at_ms: int) -> bytes:
    return PRIVATE_PROOF_DOMAIN + canonical({"g": gid, "at": at_ms})


def private_group_ok(state: dict, now: Optional[float] = None) -> bool:
    """¿Puede un cliente oficial aceptar este estado de grupo?

    Los grupos públicos y los anteriores a la 1.2 (sin campo "public") siempre.
    Un grupo privado necesita la prueba de Katphi Net Plus de quien lo hizo
    privado: su ticket, válido en ese instante, y su firma sobre (grupo, instante).
    Limitación conocida: un cliente modificado que tuvo Plus puede fechar la
    prueba en el pasado, dentro de la validez de un ticket que guardó."""
    if "public" not in state or state.get("public") is not False:
        return True
    p = state.get("plus")
    if not isinstance(p, dict):
        return False
    try:
        key = unb64(p["k"])
        at = int(p["at"])
        sig = unb64(p["gs"])
    except Exception:
        return False
    now = time.time() if now is None else now
    if at / 1000 > now + TICKET_SKEW_S:
        return False
    if not verify(key, sig, private_proof_body(str(state.get("group", "")), at)):
        return False
    return ticket_valid(p.get("t"), key, at=at / 1000)


class Messenger:
    DM_KINDS = ("text", "file", "edit", "del", "rcpt", "ginv", "gstate", "gjoin", "gleave", "gadd")

    def __init__(self, host: Host, dht: DHT, pubsub: ps.PubSub, mailbox: MailboxService,
                 vault: Vault, users: Users, directory: Optional[GroupDirectory] = None):
        self.host = host
        self.dht = dht
        self.pubsub = pubsub
        self.mailbox = mailbox
        self.vault = vault
        self.users = users
        self.key = users.key
        self.x_priv = users.x_priv
        self.x = users.x
        self.me = users.me
        self.listeners: List[Callable[[str, object], None]] = []
        self.files = None                   # FileService de Katphi Files (adjuntos), si está
        self.active = False
        self.groups: Dict[str, dict] = {}   # gid -> {"state", "keys": {epoch: b64}, "links"}
        self.directory = directory          # grupos públicos de la red
        self.plus = False                   # Katphi Net Plus (lo fija ChatFeature)
        # Ticket Plus propio para una clave (lo fija ChatFeature: NetNode.plus_ticket)
        self.plus_ticket: Callable[..., Optional[dict]] = lambda key, at=None: None
        self._ann_seq = int(time.time())
        self._join_log: Dict[str, List[float]] = {}
        self._tag_to_group: Dict[str, Tuple[str, int]] = {}
        self._seen_env: Set[str] = set()
        self._tasks: List[asyncio.Task] = []
        for k in self.DM_KINDS:
            users.dm_handlers[k] = self._on_dm
        users.group_handlers.append(self._on_group_envelope)
        users.x_hints.append(self._contact_x)
        pubsub.set_validator("kn/g/", self._validate_group_msg)

    # ── Utilidades ───────────────────────────────────────────────────────

    @property
    def store(self):
        if not self.vault.unlocked or self.vault.store is None:
            raise RuntimeError(tr("la bóveda está bloqueada"))
        return self.vault.store

    def emit(self, event: str, data) -> None:
        for cb in list(self.listeners):
            try:
                cb(event, data)
            except Exception:
                logger.exception(tr("Error en un oyente de mensajería"))

    uid = staticmethod(Users.uid)
    pub_b64 = staticmethod(Users.pub_b64)

    @property
    def nick(self) -> str:
        return self.users.nick

    @property
    def locators(self) -> Dict[str, Tuple[dict, float]]:
        return self.users.locators

    async def lookup(self, pub: str, fresh: bool = False) -> Optional[dict]:
        rec = await self.users.lookup(pub, fresh)
        if rec:
            self._learn_x(pub, rec.get("x"), rec.get("nick"))
        return rec

    async def connect_user(self, pub: str) -> Connection:
        return await self.users.connect_user(pub)

    async def publish_locator(self) -> int:
        return await self.users.publish_locator()

    def _contact_x(self, pub: str) -> Optional[str]:
        if not self.active:
            return None
        return self._contacts().get(pub, {}).get("x")

    # ── Ciclo de vida (requiere la bóveda abierta) ───────────────────────

    def start(self) -> None:
        if self.active or not self.vault.unlocked:
            return
        self.active = True
        for gid in self.store.get("groups", []):
            g = self.store.get(f"group:{gid}")
            if g:
                self.groups[gid] = g
                self._index_group(gid)
        self._seen_env = set(self.store.get("seen_env", [])[-2000:])
        for gid in self.groups:
            self._subscribe_group(gid)
        self._tasks = [self.host.spawn(self._loop())]
        self.emit("convs", self.conversations())

    def stop(self) -> None:
        if not self.active:
            return
        self.active = False
        for t in self._tasks:
            t.cancel()
        for gid in list(self.groups):
            self._unsubscribe_group(gid)
        self.groups.clear()
        self._tag_to_group.clear()

    async def _loop(self) -> None:
        tick = 0
        while self.active:
            try:
                if tick % (MAILBOX_POLL // 15) == 0:
                    await self.check_mailboxes()
                if tick % (OUTBOX_RETRY // 15) == 0:
                    await self._retry_outbox()
                if tick % 4 == 0:
                    await self._connect_group_members()
                if tick % max(1, ANNOUNCE_INTERVAL // 15) == 0:
                    await self.announce_public_groups()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(tr("Error en el bucle de mensajería"))
            tick += 1
            await asyncio.sleep(15)

    # ── Contactos ────────────────────────────────────────────────────────

    def _contacts(self) -> dict:
        return self.store.get("contacts", {})

    def _save_contacts(self, contacts: dict) -> None:
        self.store.put("contacts", contacts)
        self.emit("contacts", self.contacts())

    def contacts(self) -> List[dict]:
        out = []
        for pub, c in self._contacts().items():
            out.append({"user_id": self.uid(pub), "nick": c.get("nick", ""),
                        "alias": c.get("alias", ""), "blocked": bool(c.get("blocked")),
                        "contact": bool(c.get("contact")),
                        "online": pub in self.locators and time.time() - self.locators[pub][1] < 900})
        out.sort(key=lambda c: (c["alias"] or c["nick"] or c["user_id"]).lower())
        return [c for c in out if c["contact"] or c["blocked"]]

    def _learn_x(self, pub: str, x: Optional[str], nick: Optional[str] = None) -> None:
        if not self.active or pub == self.me:
            return
        contacts = self._contacts()
        c = contacts.get(pub, {})
        changed = False
        if x and c.get("x") != x:
            try:
                if len(unb64(x)) == 32:
                    c["x"] = x
                    changed = True
            except Exception:
                pass
        if nick and isinstance(nick, str) and c.get("nick") != nick[:32]:
            c["nick"] = nick[:32]
            changed = True
        if changed:
            contacts[pub] = c
            self.store.put("contacts", contacts)

    async def add_contact(self, user_id: str, alias: str = "") -> dict:
        pub = self.pub_b64(user_id)
        if pub == self.me:
            raise ValueError(tr("ese es tu propio ID"))
        contacts = self._contacts()
        c = contacts.get(pub, {})
        c.update({"contact": True, "alias": alias[:40] or c.get("alias", ""), "blocked": False,
                  "added": c.get("added") or now_ms()})
        contacts[pub] = c
        self._save_contacts(contacts)
        conv = self._conv("dm:" + self.uid(pub), create=True, peer=pub)
        if conv.get("request"):
            conv["request"] = False
            self._save_conv(conv)
        self.host.spawn(self.lookup(pub, fresh=True))
        return {"user_id": self.uid(pub), "conv": conv["id"]}

    def remove_contact(self, user_id: str) -> None:
        pub = self.pub_b64(user_id)
        contacts = self._contacts()
        if pub in contacts:
            contacts[pub]["contact"] = False
            self._save_contacts(contacts)

    def set_blocked(self, user_id: str, blocked: bool) -> None:
        pub = self.pub_b64(user_id)
        contacts = self._contacts()
        c = contacts.get(pub, {})
        c["blocked"] = blocked
        contacts[pub] = c
        self._save_contacts(contacts)

    def _blocked(self, pub: str) -> bool:
        return bool(self._contacts().get(pub, {}).get("blocked"))

    def display_name(self, pub: str) -> str:
        if pub == self.me:
            return self.nick
        c = self._contacts().get(pub, {})
        return c.get("alias") or c.get("nick") or short_id(unb64(pub))

    # ── Conversaciones ───────────────────────────────────────────────────

    def _conv(self, conv_id: str, create: bool = False, **fields) -> Optional[dict]:
        conv = self.store.get(f"conv:{conv_id}")
        if conv is None and create:
            kind = "dm" if conv_id.startswith("dm:") else "group"
            conv = {"id": conv_id, "kind": kind, "title": "", "unread": 0, "last": "",
                    "last_ts": now_ms(), "request": False, "removed": False, "muted": False}
            conv.update(fields)
            ids = self.store.get("convs", [])
            if conv_id not in ids:
                ids.append(conv_id)
                self.store.put("convs", ids)
            self._save_conv(conv)
        return conv

    def _save_conv(self, conv: dict) -> None:
        self.store.put(f"conv:{conv['id']}", conv)
        self.emit("conv", self._conv_view(conv))

    def _conv_view(self, conv: dict) -> dict:
        v = dict(conv)
        if conv["kind"] == "dm" and conv.get("peer"):
            v["title"] = self.display_name(conv["peer"])
            v["user_id"] = self.uid(conv["peer"])
            contacts = self._contacts()
            v["contact"] = bool(contacts.get(conv["peer"], {}).get("contact"))
            v["online"] = conv["peer"] in self.locators and \
                time.time() - self.locators[conv["peer"]][1] < 900
        elif conv.get("gid") in self.groups:
            st = self.groups[conv["gid"]]["state"]
            v["title"] = st.get("name", "Grupo")
            v["kind"] = st.get("kind", "group")
            v["members"] = len(st.get("members", {}))
            v["role"] = role_of(st, self.me)
            v["public"] = bool(st.get("public"))
        return v

    def conversations(self) -> List[dict]:
        out = []
        for cid in self.store.get("convs", []):
            conv = self._conv(cid)
            if conv and not conv.get("hidden"):
                out.append(self._conv_view(conv))
        out.sort(key=lambda c: -c.get("last_ts", 0))
        return out

    def messages(self, conv_id: str, limit: int = 100, before: Optional[int] = None) -> List[dict]:
        return self.store.msgs(conv_id, limit, before)

    def delete_conversation(self, conv_id: str) -> None:
        conv = self._conv(conv_id)
        if conv is None:
            return
        if conv.get("gid") in self.groups:
            raise ValueError(tr("sal del grupo antes de borrar la conversación"))
        self.store.delete_conv(conv_id)
        ids = [c for c in self.store.get("convs", []) if c != conv_id]
        self.store.put("convs", ids)
        self.store.delete(f"conv:{conv_id}")
        self.emit("convs", self.conversations())

    def mark_read(self, conv_id: str) -> None:
        conv = self._conv(conv_id)
        if conv is None or not conv.get("unread"):
            return
        conv["unread"] = 0
        self._save_conv(conv)
        if conv["kind"] == "dm" and conv.get("peer"):
            unread = [m["id"] for m in self.store.msgs(conv_id, 200)
                      if not m.get("out") and not m.get("read_sent")]
            for mid in unread:
                m = self.store.get_msg(mid)
                if m:
                    m["read_sent"] = True
                    self.store.update_msg(conv_id, m)
            if unread:
                self.host.spawn(self._send_dm_control(conv["peer"], {"k": "rcpt", "ids": unread[-200:],
                                                                     "st": "read"}))

    def _add_message(self, conv: dict, msg: dict, incoming: bool) -> bool:
        if not self.store.add_msg(conv["id"], msg):
            return False
        preview = msg.get("text") or (tr("Archivo: {value}", value=msg['file']['name']) if msg.get("file") else "")
        conv["last"] = preview[:120]
        conv["last_ts"] = max(conv.get("last_ts", 0), msg.get("ts", 0))
        if incoming:
            conv["unread"] = conv.get("unread", 0) + 1
        self._save_conv(conv)
        self.emit("msg", {"conv": conv["id"], "msg": msg})
        return True

    def _update_message(self, conv_id: str, msg: dict) -> None:
        self.store.update_msg(conv_id, msg)
        self.emit("msg_update", {"conv": conv_id, "msg": msg})

    # ── Envío ────────────────────────────────────────────────────────────

    async def send_text(self, conv_id: str, text: str, reply: Optional[str] = None,
                        file: Optional[dict] = None) -> dict:
        text = (text or "").strip()[:MAX_TEXT]
        if not text and not file:
            raise ValueError(tr("mensaje vacío"))
        conv = self._conv(conv_id)
        if conv is None:
            raise ValueError(tr("conversación desconocida"))
        msg = {"id": new_id(), "conv": conv_id, "from": self.uid(self.me), "nick": self.nick,
               "text": text, "ts": now_ms(), "out": True, "status": "sending"}
        if reply:
            msg["reply"] = reply
        if file:
            msg["file"] = file
        body = {"k": "file" if file else "text", "id": msg["id"], "ts": msg["ts"], "text": text,
                "nick": self.nick, "x": b64(self.x)}
        if reply:
            body["reply"] = reply
        if file:
            body["file"] = file
        self._add_message(conv, msg, incoming=False)
        if conv["kind"] == "dm":
            self.host.spawn(self._send_dm(conv["peer"], body, [msg["id"]], conv_id))
        else:
            self._send_group(conv["gid"], body)
            msg["status"] = "sent"
            self._update_message(conv_id, msg)
        return msg

    async def send_file(self, conv_id: str, fid: Optional[str] = None, path: Optional[str] = None,
                        caption: str = "") -> dict:
        if self.files is None:
            raise RuntimeError(tr("para enviar archivos instala el plugin Katphi Files"))
        offer = (await self.files.offer_from_vault(fid)) if fid else \
            (await self.files.offer_from_path(path))
        return await self.send_text(conv_id, caption, file=offer)

    def open_dm(self, user_id: str) -> dict:
        pub = self.pub_b64(user_id)
        if pub == self.me:
            raise ValueError(tr("ese es tu propio ID"))
        conv = self._conv("dm:" + self.uid(pub), create=True, peer=pub)
        self.host.spawn(self.lookup(pub, fresh=True))
        return self._conv_view(conv)

    def accept_request(self, conv_id: str) -> None:
        conv = self._conv(conv_id)
        if conv is None:
            return
        conv["request"] = False
        self._save_conv(conv)
        if conv["kind"] == "dm" and conv.get("peer"):
            contacts = self._contacts()
            c = contacts.get(conv["peer"], {})
            c["contact"] = True
            c.setdefault("added", now_ms())
            contacts[conv["peer"]] = c
            self._save_contacts(contacts)

    async def edit_message(self, conv_id: str, mid: str, text: str) -> None:
        msg = self.store.get_msg(mid)
        if not msg or not msg.get("out"):
            raise ValueError(tr("solo puedes editar tus mensajes"))
        msg["text"] = text.strip()[:MAX_TEXT]
        msg["edited"] = True
        self._update_message(conv_id, msg)
        await self._send_control(conv_id, {"k": "edit", "id": mid, "text": msg["text"]})

    async def delete_message(self, conv_id: str, mid: str, for_all: bool = True) -> None:
        msg = self.store.get_msg(mid)
        if not msg:
            return
        conv = self._conv(conv_id)
        mine = bool(msg.get("out"))
        can_mod = conv and conv.get("gid") in self.groups and \
            is_admin(self.groups[conv["gid"]]["state"], self.me)
        msg.update({"deleted": True, "text": "", "file": None})
        self._update_message(conv_id, msg)
        if for_all and (mine or can_mod):
            await self._send_control(conv_id, {"k": "del", "id": mid})

    async def _send_control(self, conv_id: str, body: dict) -> None:
        conv = self._conv(conv_id)
        if conv is None:
            return
        body.setdefault("ts", now_ms())
        if conv["kind"] == "dm":
            await self._send_dm_control(conv["peer"], body)
        else:
            self._send_group(conv["gid"], body)

    async def _peer_x(self, pub: str) -> Optional[bytes]:
        x = self._contacts().get(pub, {}).get("x")
        if not x:
            rec = await self.lookup(pub, fresh=True)
            x = rec.get("x") if rec else None
        return unb64(x) if x else None

    async def _send_dm_control(self, pub: str, body: dict) -> None:
        body.setdefault("id", new_id())
        body.setdefault("ts", now_ms())
        await self._send_dm(pub, body, [], None)

    async def _send_dm(self, pub: str, body: dict, msg_ids: List[str], conv_id: Optional[str]) -> str:
        x = await self._peer_x(pub)
        if x is None:
            self._queue_outbox(pub, body, msg_ids, conv_id)
            self._set_status(msg_ids, "pending")
            return "pending"
        env = seal(x, self.key, body)
        result = await self._deliver(pub, env)
        if result is None:
            self._queue_outbox(pub, body, msg_ids, conv_id)
            self._set_status(msg_ids, "pending")
        else:
            self._set_status(msg_ids, "delivered" if result == "direct" else "sent")
        return result or "pending"

    async def _deliver(self, pub: str, env: bytes) -> Optional[str]:
        return await self.users.deliver(pub, env)

    def _set_status(self, msg_ids: List[str], status: str) -> None:
        order = {"sending": 0, "pending": 1, "sent": 2, "delivered": 3, "read": 4}
        for mid in msg_ids:
            msg = self.store.get_msg(mid)
            if msg and order.get(status, 0) > order.get(msg.get("status"), 0):
                msg["status"] = status
                self._update_message(msg["conv"], msg)

    def _queue_outbox(self, pub: str, body: dict, msg_ids: List[str], conv_id: Optional[str]) -> None:
        outbox = self.store.get("outbox", [])
        outbox.append({"pub": pub, "body": body, "ids": msg_ids, "conv": conv_id, "tries": 0})
        self.store.put("outbox", outbox[-500:])

    async def _retry_outbox(self) -> None:
        outbox = self.store.get("outbox", [])
        if not outbox:
            return
        self.store.put("outbox", [])
        keep = []
        for item in outbox:
            x = await self._peer_x(item["pub"])
            result = None
            if x is not None:
                result = await self._deliver(item["pub"], seal(x, self.key, item["body"]))
            if result is None:
                item["tries"] += 1
                if item["tries"] < 500:
                    keep.append(item)
            else:
                self._set_status(item["ids"], "delivered" if result == "direct" else "sent")
        if keep:
            self.store.put("outbox", keep + self.store.get("outbox", []))

    # ── Recepción ────────────────────────────────────────────────────────

    def _on_dm(self, sender: str, body: dict, eid: str) -> bool:
        if not self.active:
            return False      # bóveda cerrada: que se quede en el buzón
        try:
            self._handle_dm(sender, body)
        except Exception:
            logger.exception(tr("Error procesando un mensaje"))
        return True

    def _on_group_envelope(self, env: bytes) -> bool:
        if not self.active:
            return False
        tag = envelope_group_tag(env)
        if tag not in self._tag_to_group:
            return False
        return self.receive_envelope(env)

    def receive_envelope(self, env: bytes) -> bool:
        eid = envelope_id(env)
        if eid in self._seen_env:
            return True
        tag = envelope_group_tag(env)
        if tag is None:
            return self.users.receive(env)
        try:
            entry = self._tag_to_group.get(tag)
            if entry is None:
                return False
            gid, epoch = entry
            key = unb64(self.groups[gid]["keys"][str(epoch)])
            sender, body = open_group(env, key)
            self._handle_group(gid, b64(sender), body)
        except EnvelopeError as e:
            logger.debug(tr("Sobre descartado: %s"), e)
            return False
        except Exception:
            logger.exception(tr("Error procesando un mensaje"))
            return False
        self._seen_env.add(eid)
        if len(self._seen_env) % 50 == 0:
            self.store.put("seen_env", list(self._seen_env)[-2000:])
        return True

    async def check_mailboxes(self) -> int:
        n = await self.users.check_mailbox()
        for gid, g in list(self.groups.items()):
            st = g["state"]
            if self.me not in st.get("members", {}):
                continue
            key = unb64(g["keys"][str(st["epoch"])])
            try:
                genvs = await self.mailbox.fetch(group_box(group_tag(gid, key)))
            except Exception:
                continue
            for env in sorted(genvs, key=len):
                if envelope_id(env) not in self._seen_env and self.receive_envelope(env):
                    n += 1
        return n

    def _handle_dm(self, sender: str, body: dict) -> None:
        if sender == self.me or self._blocked(sender):
            return
        self._learn_x(sender, body.get("x"), body.get("nick"))
        k = body.get("k")
        conv_id = "dm:" + self.uid(sender)
        if k in ("text", "file"):
            contact = self._contacts().get(sender, {}).get("contact")
            conv = self._conv(conv_id, create=True, peer=sender, request=not contact)
            msg = {"id": str(body.get("id"))[:40], "conv": conv_id, "from": self.uid(sender),
                   "nick": str(body.get("nick", ""))[:32], "text": str(body.get("text", ""))[:MAX_TEXT],
                   "ts": int(body.get("ts", now_ms())), "out": False, "status": "received"}
            if body.get("reply"):
                msg["reply"] = str(body["reply"])[:40]
            if k == "file" and isinstance(body.get("file"), dict):
                msg["file"] = self._clean_file(body["file"], sender)
            if self._add_message(conv, msg, incoming=True):
                self.host.spawn(self._send_dm_control(sender, {"k": "rcpt", "ids": [msg["id"]],
                                                               "st": "delivered"}))
        elif k == "edit":
            self._apply_edit(conv_id, sender, body)
        elif k == "del":
            self._apply_delete(conv_id, sender, body, moderator=False)
        elif k == "rcpt":
            st = body.get("st")
            if st in ("delivered", "read"):
                for mid in body.get("ids", [])[:200]:
                    msg = self.store.get_msg(str(mid))
                    if msg and msg.get("out") and msg.get("conv") == conv_id:
                        self._set_status([msg["id"]], st)
        elif k == "ginv":
            self._on_group_invite(sender, body)
        elif k == "gstate":
            self._apply_group_state(body.get("state"), sender)
        elif k == "gjoin":
            self.host.spawn(self._on_join_request(sender, body))
        elif k == "gleave":
            self.host.spawn(self._on_leave_notice(sender, body))
        elif k == "gadd":
            self.host.spawn(self._on_add_request(sender, body))

    def _clean_file(self, f: dict, sender: str) -> dict:
        # "plus": ticket de Katphi Net Plus de quien envía (archivos de más de 100 MB)
        out = {k: f[k] for k in ("xfer", "name", "size", "sha256", "hroot", "chunks", "token", "mime", "plus")
               if k in f}
        out["name"] = str(out.get("name", "archivo"))[:200].replace("/", "_")
        out["sources"] = [s for s in f.get("sources", [sender])[:20] if isinstance(s, str)]
        return out

    def _apply_edit(self, conv_id: str, sender: str, body: dict) -> None:
        msg = self.store.get_msg(str(body.get("id", "")))
        if msg and msg.get("conv") == conv_id and msg.get("from") == self.uid(sender) and not msg.get("out"):
            msg["text"] = str(body.get("text", ""))[:MAX_TEXT]
            msg["edited"] = True
            self._update_message(conv_id, msg)

    def _apply_delete(self, conv_id: str, sender: str, body: dict, moderator: bool) -> None:
        msg = self.store.get_msg(str(body.get("id", "")))
        if msg and msg.get("conv") == conv_id and (moderator or msg.get("from") == self.uid(sender)):
            msg.update({"deleted": True, "text": "", "file": None})
            self._update_message(conv_id, msg)

    # ── Grupos: estado ───────────────────────────────────────────────────

    def _index_group(self, gid: str) -> None:
        g = self.groups[gid]
        for epoch, key in g["keys"].items():
            self._tag_to_group[group_tag(gid, unb64(key))] = (gid, int(epoch))

    def _save_group(self, gid: str) -> None:
        self.store.put(f"group:{gid}", self.groups[gid])
        ids = self.store.get("groups", [])
        if gid not in ids:
            ids.append(gid)
            self.store.put("groups", ids)

    def _topic(self, gid: str) -> Optional[str]:
        g = self.groups.get(gid)
        if not g:
            return None
        key = g["keys"].get(str(g["state"]["epoch"]))
        return "kn/g/" + group_tag(gid, unb64(key)) if key else None

    def _subscribe_group(self, gid: str) -> None:
        topic = self._topic(gid)
        if topic and topic not in self.pubsub.subs:
            self.pubsub.subscribe(topic, self._on_group_pubsub)
        g = self.groups[gid]
        g.setdefault("_topics", [])
        if topic and topic not in g["_topics"]:
            g["_topics"].append(topic)

    def _unsubscribe_group(self, gid: str) -> None:
        g = self.groups.get(gid, {})
        for topic in g.get("_topics", []):
            self.pubsub.unsubscribe(topic)
        g["_topics"] = []

    def _on_group_pubsub(self, msg: ps.Message) -> None:
        self.receive_envelope(msg.data)

    def _validate_group_msg(self, msg: ps.Message) -> str:
        tag = envelope_group_tag(msg.data)
        entry = self._tag_to_group.get(tag or "")
        if entry is None:
            return ps.IGNORE
        gid, epoch = entry
        try:
            sender, body = open_group(msg.data, unb64(self.groups[gid]["keys"][str(epoch)]))
        except Exception:
            return ps.REJECT
        st = self.groups[gid]["state"]
        if b64(sender) not in st.get("members", {}):
            return ps.REJECT
        if st.get("kind") == "channel" and body.get("k") in ("text", "file") \
                and not is_admin(st, b64(sender)):
            return ps.REJECT
        return ps.ACCEPT

    def _seal_key_for(self, member_x: str, gid: str, epoch: int, key: bytes) -> str:
        env = seal(unb64(member_x), self.key, {"k": "gkey", "gid": gid, "e": epoch, "key": b64(key)})
        return b64(env)

    def _plus_proof(self, gid: str, what: str) -> dict:
        """Prueba de que quien hace privado el grupo tiene Katphi Net Plus ahora:
        su ticket y su firma sobre (grupo, instante), para que no se pueda copiar
        a otro grupo."""
        if not self.plus:
            raise PlusRequired(what)
        ticket = self.plus_ticket(self.key.public)
        if ticket is None:
            raise PlusUnverified(what)
        at = now_ms()
        return {"k": self.me, "t": ticket, "at": at,
                "gs": b64(self.key.sign(private_proof_body(gid, at)))}

    def _new_state(self, gid: str, base: dict, members: dict, epoch: int, key: bytes,
                   **changes) -> dict:
        st = dict(base)
        st.update(changes)
        st["group"] = gid
        st["v"] = int(base.get("v", 0)) + 1
        st["members"] = members
        st["epoch"] = epoch
        st["ts"] = now_ms()
        st["keys"] = {pub: self._seal_key_for(m["x"], gid, epoch, key)
                      for pub, m in members.items()}
        return sign_state(st, self.key)

    async def create_group(self, name: str, member_ids: List[str], kind: str = "group",
                           about: str = "", public: Optional[bool] = None) -> dict:
        """public=None: privado con Katphi Net Plus, público sin él."""
        name = name.strip()[:80]
        if not name:
            raise ValueError(tr("el grupo necesita un nombre"))
        if public is None:
            public = not self.plus
        gid = b32(secrets.token_bytes(16))
        proof = None if public else self._plus_proof(gid, tr("Crear grupos y canales privados"))
        key = secrets.token_bytes(32)
        members = {self.me: {"role": "owner", "x": b64(self.x), "nick": self.nick}}
        base = {"name": name, "about": about[:300], "kind": "channel" if kind == "channel" else "group",
                "owner": self.me, "settings": {"invite": "admins"}, "v": 0, "public": bool(public)}
        if proof:
            base["plus"] = proof
        state = self._new_state(gid, base, members, 1, key)
        self.groups[gid] = {"state": state, "keys": {"1": b64(key)}, "links": {}}
        self._index_group(gid)
        self._save_group(gid)
        conv = self._conv("g:" + gid, create=True, gid=gid)
        self._subscribe_group(gid)
        self._system(conv, tr("Has creado {value} «{name}»", value=tr('el canal') if kind == 'channel' else tr('el grupo'), name=name)
                           + (tr(" (público: aparece en el buscador y cualquiera puede unirse).") if public else "."))
        if public:
            self.host.spawn(self._announce(gid))
        if member_ids:
            await self.group_add(gid, member_ids)
        return self._conv_view(self._conv("g:" + gid))

    def _system(self, conv: dict, text: str) -> None:
        msg = {"id": new_id(), "conv": conv["id"], "from": "", "nick": "", "text": text,
               "ts": now_ms(), "out": False, "system": True, "status": "received"}
        self.store.add_msg(conv["id"], msg)
        conv["last"] = text[:120]
        conv["last_ts"] = msg["ts"]
        self._save_conv(conv)
        self.emit("msg", {"conv": conv["id"], "msg": msg})

    def _require_admin(self, gid: str) -> dict:
        g = self.groups.get(gid)
        if g is None:
            raise ValueError(tr("grupo desconocido"))
        if not is_admin(g["state"], self.me):
            raise PermissionError(tr("solo los administradores pueden hacerlo"))
        return g

    async def _broadcast_state(self, gid: str, extra_recipients: List[str] = ()) -> None:
        g = self.groups[gid]
        st = g["state"]
        targets = [p for p in st["members"] if p != self.me] + list(extra_recipients)
        await asyncio.gather(*(self._send_dm_control(p, {"k": "gstate", "state": st})
                               for p in dict.fromkeys(targets)), return_exceptions=True)

    async def group_add(self, gid: str, user_ids: List[str]) -> List[str]:
        g = self.groups.get(gid)
        if g is None:
            raise ValueError(tr("grupo desconocido"))
        st = g["state"]
        if not is_admin(st, self.me):
            if st.get("settings", {}).get("invite") != "members":
                raise PermissionError(tr("solo los administradores pueden invitar"))
            # Solo un administrador puede firmar el estado: se le pide que añada
            await self._ask_admins(gid, user_ids)
            return []
        members = {k: dict(v) for k, v in st["members"].items()}
        added, failed = [], []
        for uid in user_ids:
            pub = self.pub_b64(uid)
            if pub in members:
                continue
            x = await self._peer_x(pub)
            if x is None:
                failed.append(uid)
                continue
            members[pub] = {"role": "member", "x": b64(x), "nick": self.display_name(pub)}
            added.append(pub)
        if not added:
            if failed:
                raise ValueError(tr("no se pudo localizar a: ") + ", ".join(u[:8] for u in failed))
            return []
        epoch = st["epoch"]
        key = unb64(g["keys"][str(epoch)])
        changes = {}
        if not private_group_ok(st):
            # Grupo privado sin prueba de Plus (creado con la 1.2.0): sin ella los
            # nuevos miembros con clientes oficiales no aceptarían la invitación
            changes["plus"] = self._plus_proof(gid, tr("Invitar a un grupo privado"))
        g["state"] = self._new_state(gid, st, members, epoch, key, **changes)
        self._save_group(gid)
        conv = self._conv("g:" + gid)
        self._system(conv, tr("Has añadido a ") + ", ".join(self.display_name(p) for p in added) + ".")
        await self._broadcast_state(gid)
        for pub in added:
            self.host.spawn(self._send_dm_control(pub, {"k": "ginv", "state": g["state"],
                                                        "nick": self.nick, "x": b64(self.x)}))
        return [self.uid(p) for p in added]

    async def _ask_admins(self, gid: str, user_ids: List[str]) -> None:
        st = self.groups[gid]["state"]
        admins = [p for p in st["members"] if is_admin(st, p) and p != self.me]
        body = {"k": "gadd", "gid": gid, "users": list(user_ids)[:50]}
        await asyncio.gather(*(self._send_dm_control(p, dict(body)) for p in admins),
                             return_exceptions=True)

    async def _on_add_request(self, sender: str, body: dict) -> None:
        gid = str(body.get("gid", ""))
        g = self.groups.get(gid)
        if g is None or not is_admin(g["state"], self.me) or sender not in g["state"]["members"]:
            return
        if g["state"].get("settings", {}).get("invite") != "members":
            return
        users = [u for u in body.get("users", []) if isinstance(u, str)][:50]
        try:
            await self.group_add(gid, users)
        except Exception as e:
            logger.debug(tr("No se pudo añadir por petición de un miembro: %s"), e)

    async def group_remove(self, gid: str, user_id: str) -> None:
        g = self._require_admin(gid)
        st = g["state"]
        pub = self.pub_b64(user_id)
        if pub not in st["members"]:
            return
        if role_of(st, pub) == "owner":
            raise PermissionError(tr("no se puede expulsar al propietario"))
        if role_of(st, pub) == "admin" and role_of(st, self.me) != "owner":
            raise PermissionError(tr("solo el propietario puede expulsar a un administrador"))
        changes = {}
        if st.get("public"):
            # En un grupo público el expulsado no puede volver a entrar solo
            banned = [b for b in st.get("settings", {}).get("banned", []) if b != pub][-(MAX_BANNED - 1):]
            changes["settings"] = dict(st.get("settings", {}), banned=banned + [pub])
        await self._rotate_without(gid, pub, **changes)
        self._system(self._conv("g:" + gid), f"Has expulsado a {self.display_name(pub)}.")

    async def _rotate_without(self, gid: str, pub: str, **changes) -> None:
        g = self.groups[gid]
        st = g["state"]
        members = {k: dict(v) for k, v in st["members"].items() if k != pub}
        epoch = st["epoch"] + 1
        key = secrets.token_bytes(32)
        g["keys"][str(epoch)] = b64(key)
        g["state"] = self._new_state(gid, st, members, epoch, key, **changes)
        self._index_group(gid)
        self._save_group(gid)
        self._subscribe_group(gid)
        await self._broadcast_state(gid, extra_recipients=[pub])

    async def group_set_role(self, gid: str, user_id: str, role: str) -> None:
        g = self._require_admin(gid)
        st = g["state"]
        pub = self.pub_b64(user_id)
        if role not in ("admin", "member") or pub not in st["members"]:
            raise ValueError(tr("rol no válido"))
        if role_of(st, self.me) != "owner":
            raise PermissionError(tr("solo el propietario cambia los administradores"))
        members = {k: dict(v) for k, v in st["members"].items()}
        members[pub]["role"] = role
        key = unb64(g["keys"][str(st["epoch"])])
        g["state"] = self._new_state(gid, st, members, st["epoch"], key)
        self._save_group(gid)
        await self._broadcast_state(gid)

    async def group_update(self, gid: str, name: Optional[str] = None, about: Optional[str] = None,
                           invite: Optional[str] = None, public: Optional[bool] = None) -> None:
        g = self._require_admin(gid)
        st = g["state"]
        changes = {}
        was_public = bool(st.get("public"))
        if public is not None and bool(public) != was_public:
            changes["public"] = bool(public)
            if not public:
                changes["plus"] = self._plus_proof(gid, tr("Hacer privado un grupo"))
        if name is not None and name.strip():
            changes["name"] = name.strip()[:80]
        if about is not None:
            changes["about"] = about[:300]
        if invite in ("admins", "members"):
            changes["settings"] = dict(st.get("settings", {}), invite=invite)
        key = unb64(g["keys"][str(st["epoch"])])
        g["state"] = self._new_state(gid, st, st["members"], st["epoch"], key, **changes)
        self._save_group(gid)
        self._save_conv(self._conv("g:" + gid))
        await self._broadcast_state(gid)
        if g["state"].get("public"):
            self.host.spawn(self._announce(gid))
        elif was_public:
            self.host.spawn(self._announce(gid, gone=True))

    async def group_leave(self, gid: str) -> None:
        g = self.groups.get(gid)
        if g is None:
            return
        st = g["state"]
        if st.get("public") and is_admin(st, self.me):
            await self._announce(gid, gone=True)
        if role_of(st, self.me) == "owner":
            others = [p for p in st["members"] if p != self.me]
            if others:
                # El propietario cede el grupo al administrador (o miembro) más antiguo
                heir = next((p for p in others if role_of(st, p) == "admin"), others[0])
                members = {k: dict(v) for k, v in st["members"].items() if k != self.me}
                members[heir]["role"] = "owner"
                epoch = st["epoch"] + 1
                key = secrets.token_bytes(32)
                g["keys"][str(epoch)] = b64(key)
                g["state"] = self._new_state(gid, st, members, epoch, key, owner=heir)
                await self._broadcast_state(gid)
        else:
            admins = [p for p in st["members"] if is_admin(st, p) and p != self.me]
            await asyncio.gather(*(self._send_dm_control(p, {"k": "gleave", "gid": gid})
                                   for p in admins), return_exceptions=True)
        self._drop_group(gid, tr("Has salido del grupo."))

    def _drop_group(self, gid: str, text: str) -> None:
        self._unsubscribe_group(gid)
        g = self.groups.pop(gid, None)
        if g:
            for epoch, key in g["keys"].items():
                self._tag_to_group.pop(group_tag(gid, unb64(key)), None)
        self.store.delete(f"group:{gid}")
        self.store.put("groups", [x for x in self.store.get("groups", []) if x != gid])
        conv = self._conv("g:" + gid)
        if conv:
            conv["removed"] = True
            conv.pop("gid", None)
            self._system(conv, text)

    async def _on_leave_notice(self, sender: str, body: dict) -> None:
        gid = str(body.get("gid", ""))
        g = self.groups.get(gid)
        if g and is_admin(g["state"], self.me) and sender in g["state"]["members"]:
            await self._rotate_without(gid, sender)
            self._system(self._conv("g:" + gid), tr("{value} ha salido del grupo.", value=self.display_name(sender)))

    def _on_group_invite(self, sender: str, body: dict) -> None:
        state = body.get("state")
        if not isinstance(state, dict):
            return
        gid = str(state.get("group", ""))
        if gid in self.groups:
            self._apply_group_state(state, sender)
            return
        if state.get("by") != sender or not state_signature_ok(state) or not is_admin(state, sender):
            return
        if self.me not in state.get("members", {}):
            return
        if not private_group_ok(state):
            logger.info(tr("Invitación de %s a un grupo privado sin prueba de Katphi Net Plus: ignorada"),
                        short_id(unb64(sender)))
            return
        pending = self.store.get("pending_joins", {})
        accepted = gid in pending or self._contacts().get(sender, {}).get("contact")
        self._install_state(gid, state, from_invite=True, request=not accepted)
        pending.pop(gid, None)
        self.store.put("pending_joins", pending)

    def _install_state(self, gid: str, state: dict, from_invite: bool = False,
                       request: bool = False) -> bool:
        sealed = state.get("keys", {}).get(self.me)
        if not sealed:
            return False
        try:
            _sender, body = open_sealed(unb64(sealed), self.x_priv)
        except EnvelopeError:
            return False
        if body.get("gid") != gid or int(body.get("e", -1)) != state.get("epoch"):
            return False
        g = self.groups.setdefault(gid, {"state": state, "keys": {}, "links": {}})
        g["state"] = state
        g["keys"][str(state["epoch"])] = body["key"]
        self._index_group(gid)
        self._save_group(gid)
        conv = self._conv("g:" + gid, create=True, gid=gid, request=request)
        conv["removed"] = False
        conv["gid"] = gid
        self._subscribe_group(gid)
        if from_invite:
            self._system(conv, tr("Te han añadido a «{value}».", value=state.get('name', '')))
        else:
            self._save_conv(conv)
        self.emit("group", {"gid": gid})
        self.host.spawn(self._connect_group_members())
        return True

    def _apply_group_state(self, state, sender: str) -> None:
        if not isinstance(state, dict) or not state_signature_ok(state):
            return
        gid = str(state.get("group", ""))
        g = self.groups.get(gid)
        if g is None:
            return
        cur = g["state"]
        by = state.get("by")
        if int(state.get("v", 0)) <= int(cur.get("v", 0)) or not is_admin(cur, by):
            return
        if state.get("owner") != cur.get("owner") and by != cur.get("owner"):
            return
        if (state.get("public") is False and (cur.get("public") is not False
                                              or state.get("plus") != cur.get("plus"))
                and not private_group_ok(state)):
            logger.info(tr("Grupo %s: paso a privado sin prueba de Katphi Net Plus, ignorado"), gid[:8])
            return
        if self.me not in state.get("members", {}):
            self._drop_group(gid, tr("Te han quitado del grupo."))
            return
        old_members = set(cur.get("members", {}))
        new_members = set(state.get("members", {}))
        if not self._install_state(gid, state):
            return
        conv = self._conv("g:" + gid)
        for p in new_members - old_members:
            if p != self.me:
                self._system(conv, tr("{value} se ha unido.", value=state['members'][p].get('nick') or short_id(unb64(p))))
        for p in old_members - new_members:
            self._system(conv, tr("{value} ya no está en el grupo.", value=cur['members'][p].get('nick') or short_id(unb64(p))))

    def group_info(self, gid: str) -> dict:
        g = self.groups.get(gid)
        if g is None:
            raise ValueError(tr("grupo desconocido"))
        st = g["state"]
        members = []
        for pub, m in st["members"].items():
            members.append({"user_id": self.uid(pub), "nick": m.get("nick", ""),
                            "name": self.display_name(pub) if pub != self.me else self.nick,
                            "role": m.get("role", "member"), "me": pub == self.me})
        order = {"owner": 0, "admin": 1, "member": 2}
        members.sort(key=lambda m: (order.get(m["role"], 3), m["name"].lower()))
        return {"gid": gid, "name": st.get("name", ""), "about": st.get("about", ""),
                "kind": st.get("kind", "group"), "members": members,
                "my_role": role_of(st, self.me), "invite": st.get("settings", {}).get("invite", "admins"),
                "epoch": st.get("epoch"), "public": bool(st.get("public")),
                "banned": len(st.get("settings", {}).get("banned", []))}

    # ── Grupos: mensajes ─────────────────────────────────────────────────

    def _send_group(self, gid: str, body: dict) -> None:
        g = self.groups.get(gid)
        if g is None:
            raise ValueError(tr("ya no estás en este grupo"))
        st = g["state"]
        if st.get("kind") == "channel" and body.get("k") in ("text", "file") and not is_admin(st, self.me):
            raise PermissionError(tr("en un canal solo publican los administradores"))
        body = dict(body, gid=gid)
        key = unb64(g["keys"][str(st["epoch"])])
        env = seal_group(gid, key, self.key, body)
        self._seen_env.add(envelope_id(env))
        topic = self._topic(gid)
        if topic:
            self.pubsub.publish(topic, env, self.key)
        self.host.spawn(self.mailbox.put(group_box(group_tag(gid, key)), env))

    def _handle_group(self, gid: str, sender: str, body: dict) -> None:
        g = self.groups.get(gid)
        if g is None or sender == self.me:
            return
        st = g["state"]
        if sender not in st.get("members", {}) or self._blocked(sender):
            return
        conv = self._conv("g:" + gid, create=True, gid=gid)
        k = body.get("k")
        if k in ("text", "file"):
            if st.get("kind") == "channel" and not is_admin(st, sender):
                return
            msg = {"id": str(body.get("id"))[:40], "conv": conv["id"], "from": self.uid(sender),
                   "nick": str(body.get("nick", ""))[:32] or st["members"][sender].get("nick", ""),
                   "text": str(body.get("text", ""))[:MAX_TEXT],
                   "ts": int(body.get("ts", now_ms())), "out": False, "status": "received"}
            if body.get("reply"):
                msg["reply"] = str(body["reply"])[:40]
            if k == "file" and isinstance(body.get("file"), dict):
                msg["file"] = self._clean_file(body["file"], sender)
            self._learn_x(sender, body.get("x"), body.get("nick"))
            self._add_message(conv, msg, incoming=True)
        elif k == "edit":
            self._apply_edit(conv["id"], sender, body)
        elif k == "del":
            self._apply_delete(conv["id"], sender, body, moderator=is_admin(st, sender))

    async def _connect_group_members(self) -> None:
        """Conecta con algunos miembros en línea para formar la malla pubsub del grupo."""
        for gid, g in list(self.groups.items()):
            members = [p for p in g["state"].get("members", {}) if p != self.me]
            random.shuffle(members)
            connected = 0
            for pub in members:
                if connected >= GROUP_MESH:
                    break
                rec = self.locators.get(pub)
                if rec and self.host.get(unb64(rec[0]["node"])):
                    connected += 1
                    continue
                try:
                    await asyncio.wait_for(self.connect_user(pub), 30 * self.host.timeout_scale)
                    connected += 1
                except Exception:
                    continue

    # ── Grupos públicos ──────────────────────────────────────────────────

    def _public_join_allowed(self, gid: str) -> bool:
        now = time.time()
        log = [t for t in self._join_log.get(gid, []) if now - t < 60]
        if len(log) >= PUBLIC_JOINS_PER_MIN:
            self._join_log[gid] = log
            return False
        log.append(now)
        self._join_log[gid] = log
        return True

    async def _announce(self, gid: str, gone: bool = False) -> None:
        if self.directory is None:
            return
        g = self.groups.get(gid)
        if g is None:
            return
        st = g["state"]
        if not is_admin(st, self.me):
            return
        self._ann_seq += 1
        if gone:
            fields = {"gid": gid, "gone": True}
        else:
            fields = {"gid": gid, "name": st.get("name", "")[:80] or tr("Grupo"),
                      "about": st.get("about", "")[:300], "kind": st.get("kind", "group"),
                      "members": len(st.get("members", {})), "nick": self.nick[:32]}
        try:
            await self.directory.publish(self.key, fields, self._ann_seq)
        except Exception as e:
            logger.debug(tr("No se pudo anunciar el grupo: %s"), e)

    async def announce_public_groups(self) -> int:
        n = 0
        for gid, g in list(self.groups.items()):
            if g["state"].get("public") and is_admin(g["state"], self.me):
                await self._announce(gid)
                n += 1
        return n

    def public_groups(self, query: str = "") -> List[dict]:
        if self.directory is None:
            return []
        out = self.directory.list(query)
        for item in out:
            item["joined"] = item["gid"] in self.groups
            item["pending"] = item["gid"] in (self.store.get("pending_joins", {}) if self.active else {})
        return out

    async def join_public(self, gid: str) -> str:
        """Pide entrar en un grupo público del directorio."""
        if gid in self.groups:
            return "g:" + gid
        ann = self.directory.get(gid) if self.directory else None
        if ann is None:
            raise ValueError(tr("ese grupo ya no está en el directorio (ningún administrador conectado)"))
        pending = self.store.get("pending_joins", {})
        pending[gid] = {"inviter": ann["by"], "ts": now_ms(), "public": True}
        self.store.put("pending_joins", pending)
        await self._send_dm_control(ann["by"], {"k": "gjoin", "gid": gid, "pub": True,
                                                "nick": self.nick, "x": b64(self.x)})
        return "g:" + gid

    # ── Enlaces de invitación ────────────────────────────────────────────

    def create_invite_link(self, gid: str) -> str:
        g = self.groups.get(gid)
        if g is None:
            raise ValueError(tr("grupo desconocido"))
        st = g["state"]
        if not is_admin(st, self.me) and st.get("settings", {}).get("invite") != "members":
            raise PermissionError(tr("solo los administradores pueden crear enlaces"))
        secret = secrets.token_bytes(16)
        g.setdefault("links", {})[b64(secret)] = {"created": now_ms()}
        self._save_group(gid)
        return encode_link(gid, self.key.public, secret)

    def revoke_invite_links(self, gid: str) -> None:
        g = self._require_admin(gid)
        g["links"] = {}
        self._save_group(gid)

    async def join_by_link(self, code: str) -> str:
        gid, inviter, secret = decode_link(code)
        if gid in self.groups:
            return "g:" + gid
        pending = self.store.get("pending_joins", {})
        pending[gid] = {"inviter": b64(inviter), "ts": now_ms()}
        self.store.put("pending_joins", pending)
        await self._send_dm_control(b64(inviter), {"k": "gjoin", "gid": gid, "s": b64(secret),
                                                   "nick": self.nick, "x": b64(self.x)})
        return "g:" + gid

    async def _on_join_request(self, sender: str, body: dict) -> None:
        gid = str(body.get("gid", ""))
        g = self.groups.get(gid)
        if g is None:
            return
        st = g["state"]
        if body.get("pub") and st.get("public"):
            # Grupo público: entra quien lo pida, salvo vetados (sin enlace)
            if not is_admin(st, self.me) or sender in st.get("settings", {}).get("banned", []) \
                    or self._blocked(sender) or not self._public_join_allowed(gid):
                return
            self._learn_x(sender, body.get("x"), body.get("nick"))
            await self.group_add(gid, [self.uid(sender)])
            return
        if str(body.get("s", "")) not in g.get("links", {}):
            return
        if is_admin(g["state"], self.me):
            await self.group_add(gid, [self.uid(sender)])
        elif g["state"].get("settings", {}).get("invite") == "members":
            await self._ask_admins(gid, [self.uid(sender)])
