"""
Chat de sala y moderación.

Un tema pubsub por sala (``ktv/chat/<id>``). Cada mensaje va firmado con la
clave del usuario. La moderación es local pero firmada:

- El dueño de la sala (su clave) publica la lista de moderadores y baneos
  (``mods``) con un número de versión; los clientes aplican la más reciente.
- Un moderador puede banear (``ban``) o borrar mensajes (``del``); se acepta
  si su clave está en la lista firmada por la sala.
- Los mensajes de usuarios baneados o que superan el límite de ritmo no se
  muestran NI se reenvían, así el spam no se propaga por la red.

La presencia (``pres``, cada 45 s) sirve para estimar los espectadores.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, List, Optional, Set

from katnet import pubsub as ps
from katnet.host import Connection, Host
from katnet.identity import KeyPair, b32, b64, short_id, unb64, verify

logger = logging.getLogger(__name__)

MAX_TEXT = 500
MAX_NICK = 32
HISTORY = 200
SYNC_COUNT = 60
RATE_WINDOW = 10.0
RATE_MAX = 5
PRESENCE_INTERVAL = 45
VIEWER_WINDOW = 120


def topic_for(room: bytes) -> str:
    return "ktv/chat/" + b32(room)


@dataclass
class ChatMessage:
    mid: str
    author: str              # b64 de la clave del usuario
    nick: str
    text: str
    ts: int
    deleted: bool = False

    def to_dict(self) -> dict:
        return {"id": self.mid, "author": self.author, "author_short": short_id(unb64(self.author)),
                "nick": self.nick, "text": self.text, "ts": self.ts, "deleted": self.deleted}


@dataclass
class RoomChat:
    room: bytes
    topic: str
    mods: Set[str] = field(default_factory=set)
    bans: Dict[str, int] = field(default_factory=dict)     # usuario -> hasta (ms, 0 = siempre)
    mods_version: int = -1
    owner_user: str = ""          # clave de usuario con la que chatea el dueño
    mods_msg: Optional[ps.Message] = None
    slow: int = 0
    history: Deque[ChatMessage] = field(default_factory=lambda: collections.deque(maxlen=HISTORY))
    raw: Deque[ps.Message] = field(default_factory=lambda: collections.deque(maxlen=SYNC_COUNT))
    rate: Dict[str, Deque[float]] = field(default_factory=dict)
    presence: Dict[str, float] = field(default_factory=dict)
    by_id: Dict[str, ChatMessage] = field(default_factory=dict)

    def is_banned(self, user: str) -> bool:
        until = self.bans.get(user)
        if until is None:
            return False
        return until == 0 or until > time.time() * 1000

    def viewers(self) -> int:
        now = time.time()
        return sum(1 for t in self.presence.values() if now - t < VIEWER_WINDOW)


class Chat:
    def __init__(self, host: Host, pubsub: ps.PubSub, user_key: KeyPair,
                 is_user_blocked: Callable[[str], bool] = lambda u: False):
        self.host = host
        self.pubsub = pubsub
        self.user_key = user_key
        self.nick = "anon-" + short_id(user_key.public)[:4]
        self.is_user_blocked = is_user_blocked
        self.rooms: Dict[str, RoomChat] = {}
        self.listeners: List[Callable[[str, str, dict], None]] = []   # (sala, evento, datos)
        self._presence_task: Optional[asyncio.Task] = None
        self.owned: Dict[str, KeyPair] = {}       # salas propias (para republicar mods)
        pubsub.set_validator("ktv/chat/", self._validate)
        host.set_handler("chat.sync", self._on_sync)

    def start(self) -> None:
        self._presence_task = self.host.spawn(self._presence_loop())

    def stop(self) -> None:
        if self._presence_task:
            self._presence_task.cancel()
        for rc in list(self.rooms.values()):
            self.leave(rc.room)

    # ── Entrar / salir ───────────────────────────────────────────────────

    def join(self, room: bytes, owner_key: Optional[KeyPair] = None) -> RoomChat:
        key = b32(room)
        rc = self.rooms.get(key)
        if owner_key is not None:
            self.owned[key] = owner_key
        if rc is None:
            rc = self.rooms[key] = RoomChat(room, topic_for(room))
            self.pubsub.subscribe(rc.topic, self._on_message)
            self.host.spawn(self._sync(rc))
            self.host.spawn(self._send_presence(rc))
        if owner_key is not None and rc.mods_version < 0:
            self.set_moderation(room, set(), {}, 0)
        return rc

    def leave(self, room: bytes) -> None:
        key = b32(room)
        rc = self.rooms.pop(key, None)
        self.owned.pop(key, None)
        if rc:
            self.pubsub.unsubscribe(rc.topic)

    def room(self, room: bytes) -> Optional[RoomChat]:
        return self.rooms.get(b32(room))

    # ── Envío ────────────────────────────────────────────────────────────

    def _publish(self, rc: RoomChat, payload: dict, key: Optional[KeyPair] = None) -> ps.Message:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self.pubsub.publish(rc.topic, data, key or self.user_key)

    def send(self, room: bytes, text: str) -> bool:
        rc = self.room(room)
        text = (text or "").strip()[:MAX_TEXT]
        if rc is None or not text:
            return False
        me = b64(self.user_key.public)
        if rc.is_banned(me):
            self._emit(rc, "system", {"text": "Estás baneado en esta sala."})
            return False
        if not self._rate_ok(rc, me, consume=False):
            self._emit(rc, "system", {"text": "Vas demasiado rápido; espera unos segundos."})
            return False
        self._publish(rc, {"k": "msg", "n": self.nick[:MAX_NICK], "x": text})
        return True

    def set_moderation(self, room: bytes, mods: Set[str], bans: Dict[str, int],
                       slow: int = 0) -> None:
        """Solo el dueño de la sala: publica la lista firmada."""
        key = b32(room)
        owner = self.owned.get(key)
        rc = self.rooms.get(key)
        if owner is None or rc is None:
            raise PermissionError("no eres el dueño de la sala")
        version = max(rc.mods_version + 1, int(time.time()))
        payload = {"k": "mods", "v": version, "own": b64(self.user_key.public), "mods": sorted(mods),
                   "bans": [{"u": u, "until": t} for u, t in bans.items()], "slow": int(slow)}
        self._publish(rc, payload, owner)

    def ban(self, room: bytes, user: str, seconds: int = 0, reason: str = "") -> None:
        rc = self.room(room)
        if rc is None:
            return
        key = b32(room)
        if key in self.owned:
            bans = dict(rc.bans)
            bans[user] = 0 if seconds <= 0 else int((time.time() + seconds) * 1000)
            self.set_moderation(room, rc.mods, bans, rc.slow)
        else:
            self._publish(rc, {"k": "ban", "u": user, "dur": int(seconds), "r": reason[:100]})

    def unban(self, room: bytes, user: str) -> None:
        rc = self.room(room)
        if rc is None:
            return
        if b32(room) in self.owned:
            bans = dict(rc.bans)
            bans.pop(user, None)
            self.set_moderation(room, rc.mods, bans, rc.slow)
        else:
            self._publish(rc, {"k": "unban", "u": user})

    def delete(self, room: bytes, mid: str) -> None:
        rc = self.room(room)
        if rc:
            self._publish(rc, {"k": "del", "id": mid})

    def can_moderate(self, room: bytes) -> bool:
        rc = self.room(room)
        if rc is None:
            return False
        return b32(room) in self.owned or self._is_mod(rc, b64(self.user_key.public))

    # ── Validación y recepción ───────────────────────────────────────────

    def _room_for_topic(self, topic: str) -> Optional[RoomChat]:
        return self.rooms.get(topic[len("ktv/chat/"):])

    def _rate_ok(self, rc: RoomChat, user: str, consume: bool = True) -> bool:
        now = time.time()
        q = rc.rate.setdefault(user, collections.deque())
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if len(q) >= RATE_MAX:
            return False
        if rc.slow and q and now - q[-1] < rc.slow:
            return False
        if consume:
            q.append(now)
        return True

    def _is_mod(self, rc: RoomChat, user: str) -> bool:
        return user == b64(rc.room) or user == rc.owner_user or user in rc.mods

    def _validate(self, msg: ps.Message) -> str:
        rc = self._room_for_topic(msg.topic)
        if rc is None:
            return ps.IGNORE
        try:
            p = json.loads(msg.data.decode("utf-8"))
        except Exception:
            return ps.REJECT
        if not isinstance(p, dict):
            return ps.REJECT
        author = b64(msg.author)
        k = p.get("k")
        if k == "msg":
            if not isinstance(p.get("x"), str) or not p["x"].strip() or len(p["x"]) > MAX_TEXT:
                return ps.REJECT
            if not isinstance(p.get("n"), str) or len(p["n"]) > MAX_NICK:
                return ps.REJECT
            if rc.is_banned(author) and not self._is_mod(rc, author):
                return ps.IGNORE
            if not self._is_mod(rc, author) and not self._rate_ok(rc, author):
                return ps.IGNORE
            return ps.ACCEPT
        if k == "pres":
            last = rc.presence.get(author, 0)
            return ps.IGNORE if time.time() - last < 15 else ps.ACCEPT
        if k == "mods":
            if author != b64(rc.room):
                return ps.REJECT
            if not isinstance(p.get("v"), int) or p["v"] <= rc.mods_version:
                return ps.IGNORE
            return ps.ACCEPT
        if k in ("ban", "unban", "del"):
            return ps.ACCEPT if self._is_mod(rc, author) else ps.REJECT
        return ps.IGNORE

    def _on_message(self, msg: ps.Message) -> None:
        rc = self._room_for_topic(msg.topic)
        if rc is None:
            return
        try:
            p = json.loads(msg.data.decode("utf-8"))
        except Exception:
            return
        self._apply(rc, msg, p)

    def _apply(self, rc: RoomChat, msg: ps.Message, p: dict) -> None:
        author = b64(msg.author)
        k = p.get("k")
        if k == "msg":
            rc.presence[author] = time.time()
            cm = ChatMessage(b64(msg.mid), author, str(p.get("n", ""))[:MAX_NICK],
                             str(p.get("x", ""))[:MAX_TEXT], msg.ts)
            if cm.mid in rc.by_id:
                return
            rc.history.append(cm)
            rc.raw.append(msg)
            rc.by_id[cm.mid] = cm
            if len(rc.by_id) > HISTORY * 2:
                keep = {m.mid for m in rc.history}
                rc.by_id = {k_: v for k_, v in rc.by_id.items() if k_ in keep}
            if not self.is_user_blocked(author):
                d = cm.to_dict()
                d["mod"] = self._is_mod(rc, author)
                d["owner"] = author in (b64(rc.room), rc.owner_user)
                self._emit(rc, "message", d)
        elif k == "pres":
            rc.presence[author] = time.time()
        elif k == "mods":
            if p.get("v", -1) <= rc.mods_version:
                return
            rc.mods_version = p["v"]
            rc.mods = {m for m in p.get("mods", []) if isinstance(m, str)}
            rc.bans = {}
            for b in p.get("bans", []):
                if isinstance(b, dict) and isinstance(b.get("u"), str):
                    rc.bans[b["u"]] = int(b.get("until", 0) or 0)
            rc.slow = int(p.get("slow", 0) or 0)
            rc.owner_user = p.get("own") if isinstance(p.get("own"), str) else ""
            rc.mods_msg = msg
            self._emit(rc, "moderation", {"mods": sorted(rc.mods), "bans": rc.bans,
                                          "slow": rc.slow})
        elif k == "ban" and isinstance(p.get("u"), str):
            dur = int(p.get("dur", 0) or 0)
            rc.bans[p["u"]] = 0 if dur <= 0 else int((time.time() + dur) * 1000)
            self._emit(rc, "ban", {"user": p["u"], "by": author, "dur": dur})
            # El dueño incorpora los baneos de sus moderadores a la lista firmada
            if b32(rc.room) in self.owned:
                self.set_moderation(rc.room, rc.mods, rc.bans, rc.slow)
        elif k == "unban" and isinstance(p.get("u"), str):
            rc.bans.pop(p["u"], None)
            if b32(rc.room) in self.owned:
                self.set_moderation(rc.room, rc.mods, rc.bans, rc.slow)
        elif k == "del" and isinstance(p.get("id"), str):
            cm = rc.by_id.get(p["id"])
            if cm:
                cm.deleted = True
            self._emit(rc, "delete", {"id": p["id"]})

    def _emit(self, rc: RoomChat, event: str, data: dict) -> None:
        for cb in list(self.listeners):
            try:
                cb(b32(rc.room), event, data)
            except Exception:
                logger.exception("Error notificando el chat")

    # ── Historial al entrar ──────────────────────────────────────────────

    async def _on_sync(self, conn: Connection, header: dict, payload: bytes):
        rc = self.rooms.get(str(header.get("room", "")))
        if rc is None:
            return {"msgs": []}
        msgs = list(rc.raw)
        if rc.mods_msg is not None:
            msgs.insert(0, rc.mods_msg)
        items = [{**m.header(), "data": m.data.decode("utf-8", "replace")} for m in msgs]
        return {"n": len(items)}, json.dumps(items).encode("utf-8")

    async def _sync(self, rc: RoomChat) -> None:
        """Pide el historial reciente a los vecinos suscritos a la sala."""
        for _ in range(10):
            peers = self.pubsub.topic_peers(rc.topic)
            if peers:
                break
            await asyncio.sleep(1)
            if b32(rc.room) not in self.rooms:
                return
        for pid in peers[:2]:
            conn = self.host.get(pid)
            if conn is None:
                continue
            try:
                _, body = await conn.request({"t": "chat.sync", "room": b32(rc.room)}, timeout=10)
                items = json.loads(body.decode("utf-8")) if body else []
            except Exception:
                continue
            for it in items[:SYNC_COUNT + 1] if isinstance(items, list) else []:
                try:
                    msg = ps.Message(rc.topic, unb64(it["from"]), int(it["seq"]), int(it["ts"]),
                                     it["data"].encode("utf-8"), unb64(it["sig"]))
                except Exception:
                    continue
                if it.get("topic") != rc.topic or not verify(msg.author, msg.sig, msg.signed_bytes()):
                    continue
                try:
                    p = json.loads(msg.data.decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(p, dict) or p.get("k") not in ("msg", "mods"):
                    continue
                if p["k"] == "mods" and msg.author != rc.room:
                    continue
                if p["k"] == "msg" and (rc.is_banned(b64(msg.author)) or
                                        not isinstance(p.get("x"), str)):
                    continue
                self.pubsub.seen[msg.mid] = time.time() + ps.SEEN_TTL
                self._apply(rc, msg, p)
            return

    async def _send_presence(self, rc: RoomChat) -> None:
        await asyncio.sleep(2)
        if b32(rc.room) in self.rooms:
            self._publish(rc, {"k": "pres"})

    async def _presence_loop(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(PRESENCE_INTERVAL)
            tick += 1
            for key, rc in list(self.rooms.items()):
                self._publish(rc, {"k": "pres"})
                owner = self.owned.get(key)
                # El dueño republica la moderación para quien llega tarde
                if owner is not None and rc.mods_msg is not None and tick % 2 == 0:
                    self.set_moderation(rc.room, rc.mods, rc.bans, rc.slow)
