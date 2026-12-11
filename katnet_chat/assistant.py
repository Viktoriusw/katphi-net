"""
Katphi Chat desde el asistente y el control por voz, para quien no puede usar
ratón ni teclado:

  «¿tengo mensajes?», «lee los mensajes de Ana», «léelo»,
  «escribe a Ana que llego tarde», «responde que vale».

Enviar siempre pide confirmación («¿Envío «llego tarde» a Ana? Di sí o no»): un
error de reconocimiento no debe mandar nada. Los mensajes nuevos se anuncian
(solo quién escribe, no el contenido) con el chat del asistente.
"""
from __future__ import annotations

import unicodedata
from typing import Optional

from katnet._tr import tr

PROMPT = """Katphi Chat plugin (encrypted P2P messages of the user):
- <message>unread</message> says which conversations have unread messages.
- <message>list</message> lists the recent conversations, numbered.
- <message>read NAME</message> (or read N) reads the last messages of that conversation; <message>read</message> the first one with unread messages.
- <message>send NAME: text</message> sends a message (the user confirms first); <message>reply: text</message> answers the conversation read last.
- Write the message exactly as the user dictated it; never send anything the user did not ask for."""

DIRECT = [
    (r"(?:tengo|hay)(?: algun)? (?:mensajes?|mensajes? nuevos?|mensajes? sin leer)|mensajes sin leer|"
     r"(?:algun|tengo algun) mensaje(?: nuevo)?|quien me ha escrito", "unread"),
    (r"(?:lista|dime|cuales son|que)(?: mis)? (?:conversaciones|chats)(?: tengo| hay)?", "list"),
    (r"(?:lee|leeme)(?: los| el)? mensajes?(?: nuevos?)? (?:de|del) (.+)", "read {}"),
    (r"(?:lee|leeme)(?: los| el)? mensajes?(?: nuevos?)?|leelo|lee el mensaje", "read"),
    (r"(?:abre|lee|leeme) (?:la )?conversacion(?: con| de)? (.+)", "read {}"),
    (r"(?:envia|enviale|manda|mandale|escribe|escribele)(?: un mensaje)? a (.+?)(?: que|:|,| diciendo) (.+)",
     "send {1}: {2}"),
    (r"(?:responde|contesta|respondele|contestale) a (\S+(?: \S+)?)(?: que|:|,| diciendo) (.+)", "send {1}: {2}"),
    (r"(?:responde|contesta|respondele|contestale)(?: que|:|,)? (.+)", "reply: {}"),
]


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFD", (text or "").lower())
    return "".join(c for c in text if unicodedata.category(c) != "Mn").strip(" .,:;!?¿¡\"'«»")


def _number(text: str) -> int:
    words = {"uno": 1, "una": 1, "primera": 1, "dos": 2, "segunda": 2, "tres": 3, "tercera": 3,
             "cuatro": 4, "cuarta": 4, "cinco": 5, "quinta": 5}
    t = _plain(text)
    return int(t) if t.isdigit() else words.get(t, 0)


class ChatTools:
    def __init__(self, plugin):
        self.plugin = plugin
        self._convs = []           # última lista (para «lee la 2»)
        self._current = None       # conversación leída o anunciada por última vez
        self._connected = None

    def spec(self) -> dict:
        self._watch()
        return {"tag": "message", "name": "Katphi Chat", "prompt": PROMPT, "run": self.run,
                "confirm": self.confirm, "direct": DIRECT, "direct_llm": False}

    # ── avisos de mensajes nuevos ──────────────────────────────────────────

    def _watch(self) -> None:
        bridge = self.plugin.bridge
        if bridge is None or self._connected is bridge:
            return
        bridge.net_event.connect(self._on_event)
        self._connected = bridge

    def _on_event(self, event: str, data) -> None:
        if event != "msg" or not isinstance(data, dict):
            return
        msg = data.get("msg") or {}
        if msg.get("out") or msg.get("deleted"):
            return
        conv_id = data.get("conv") or msg.get("conv")
        who = msg.get("nick") or tr("alguien")
        self._current = {"id": conv_id, "title": who}
        chat = getattr(self.plugin.browser, "chat_panel", None)
        announce = getattr(chat, "announce", None)
        if callable(announce):
            announce(tr("Nuevo mensaje de {who} en Katphi Chat. Di «léelo» para oírlo.", who=who))

    # ── utilidades ─────────────────────────────────────────────────────────

    def _call(self, method, *args, done, then):
        bridge = self.plugin.bridge
        if bridge is None:
            done(False, tr("Katphi Chat no está disponible."), "")
            return

        def failed(error):
            text = str(error)
            if "bóveda" in text or "vault" in text.lower():
                text = tr("La bóveda de Katphi Chat está cerrada: ábrela con tu contraseña para usar los mensajes.")
            done(False, text, "")
        bridge.call(method, *args, on_done=then, on_error=failed)

    def _find(self, convs, name: str) -> Optional[dict]:
        n = _number(name)
        if n and 1 <= n <= len(self._convs):
            return self._convs[n - 1]
        wanted = _plain(name)
        for test in (lambda t: t == wanted, lambda t: t.startswith(wanted), lambda t: wanted in t):
            for c in convs:
                if test(_plain(c.get("title"))):
                    return c
        return None

    @staticmethod
    def _who(m: dict, title: str) -> str:
        return tr("Tú") if m.get("out") else (m.get("nick") or title)

    # ── confirmación ───────────────────────────────────────────────────────

    def confirm(self, arg: str):
        verb, _, rest = (arg or "").strip().partition(" ")
        verb = verb.lower().rstrip(":")
        if verb == "send":
            name, _, text = rest.partition(":")
            return tr("¿Envío «{text}» a {name}?", text=text.strip(), name=name.strip())
        if verb == "reply":
            title = (self._current or {}).get("title") or tr("la conversación abierta")
            return tr("¿Respondo «{text}» a {name}?", text=rest.lstrip(":").strip(), name=title)
        return None

    # ── ejecución ──────────────────────────────────────────────────────────

    def run(self, arg: str, done) -> None:
        verb, _, rest = (arg or "unread").strip().partition(" ")
        verb, rest = verb.lower().rstrip(":"), rest.strip()
        if verb in ("unread", "list"):
            self._call("conversations", done=done, then=lambda convs: self._list(convs, verb == "unread", done))
        elif verb == "read":
            self._call("conversations", done=done, then=lambda convs: self._read(convs, rest, done))
        elif verb == "send":
            name, _, text = rest.partition(":")
            self._call("conversations", done=done,
                       then=lambda convs: self._send(self._find(convs, name.strip()), name.strip(), text.strip(), done))
        elif verb == "reply":
            if not self._current:
                done(False, tr("No sé a quién responder: di «lee los mensajes de» y el nombre."), "")
                return
            self._send(self._current, self._current.get("title", ""), rest.lstrip(":").strip(), done)
        else:
            done(False, tr("Orden no válida para Katphi Chat: {arg}", arg=arg), "[Browser] Unknown <message> command.")

    def _list(self, convs, unread_only, done):
        convs = [c for c in convs if not c.get("removed")]
        if unread_only:
            convs = [c for c in convs if c.get("unread")]
            if not convs:
                done(True, tr("No tienes mensajes sin leer."), "[Chat] No unread messages.")
                return
        self._convs = convs[:9]
        if not self._convs:
            done(True, tr("No tienes conversaciones."), "")
            return
        parts = [f"{i}, {c.get('title')}" + (f" ({c['unread']})" if c.get("unread") else "")
                 for i, c in enumerate(self._convs, 1)]
        if unread_only:
            total = sum(c.get("unread", 0) for c in convs)
            msg = tr("Tienes {n} mensajes sin leer: {list}. Di «lee los mensajes de» y el nombre.",
                     n=total, list="; ".join(parts))
        else:
            msg = tr("Conversaciones: {list}.", list="; ".join(parts))
        done(True, msg, "[Chat] " + "; ".join(parts))

    def _read(self, convs, name, done):
        if name:
            conv = self._find(convs, name)
        else:
            conv = (self._current if self._current and self._current.get("id") else None) or \
                next((c for c in convs if c.get("unread")), None)
        if conv is None:
            done(False, tr("No encuentro la conversación «{name}».", name=name) if name
                 else tr("No tienes mensajes sin leer."), "")
            return
        conv_id, title = conv["id"], conv.get("title") or ""
        for c in convs:
            if c.get("id") == conv_id:
                title = c.get("title") or title
                unread = c.get("unread", 0)
                break
        else:
            unread = 0
        self._current = {"id": conv_id, "title": title}

        def got(msgs):
            msgs = [m for m in (msgs or []) if not m.get("deleted") and (m.get("text") or m.get("file"))]
            take = max(3, min(unread or 3, 8))
            last = msgs[-take:]
            if not last:
                done(True, tr("La conversación con {name} está vacía.", name=title), "")
                return
            lines = []
            for m in last:
                text = m.get("text") or tr("un archivo: {name}", name=(m.get("file") or {}).get("name", ""))
                lines.append(f"{self._who(m, title)}: {text}")
            self.plugin.bridge.call("mark_read", conv_id)
            done(True, tr("Conversación con {name}. {messages}. Di «responde» y tu mensaje.",
                          name=title, messages=". ".join(lines)),
                 f"[Chat] Last messages with {title}:\n" + "\n".join(lines))
        self._call("messages", conv_id, 20, done=done, then=got)

    def _send(self, conv, name, text, done):
        if not text:
            done(False, tr("Dime qué mensaje quieres enviar."), "")
            return
        if conv is None:
            done(False, tr("No encuentro la conversación con «{name}».", name=name), "")
            return
        title = conv.get("title") or name
        self._current = {"id": conv["id"], "title": title}
        self._call("send_message", conv["id"], text, None, done=done,
                   then=lambda _r: done(True, tr("Mensaje enviado a {name}.", name=title), ""))
