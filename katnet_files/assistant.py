"""
Katphi Files desde el asistente y el control por voz: «¿me han enviado algún
archivo?», «acepta el archivo», «rechaza el 2», «¿cómo va la descarga?».
Los archivos nuevos se anuncian con el chat del asistente.
"""
from __future__ import annotations

import unicodedata

from katnet._tr import tr

PROMPT = """Katphi Files plugin (encrypted P2P file transfers):
- <files>offers</files> lists the files other users want to send to the user, numbered.
- <files>accept N</files> accepts file N (it downloads into the Downloads folder); <files>decline N</files> rejects it.
- <files>progress</files> tells how the downloads are going."""

DIRECT = [
    (r"(?:me han enviado|tengo|hay)(?: algun)? archivos?(?: nuevos?| pendientes?)?|archivos recibidos|"
     r"quien me envia (?:un|algun) archivo", "offers"),
    (r"(?:acepta|aceptar|descarga|recibe)(?: el)? archivo(?: numero)?(?: (\w+))?", "accept {}"),
    (r"(?:acepta|aceptar)(?: el)?(?: numero)? (\d+|uno|dos|tres|cuatro|cinco|primero|segundo|tercero)",
     "accept {}"),
    (r"(?:rechaza|rechazar|no aceptes)(?: el)? archivo(?: numero)?(?: (\w+))?", "decline {}"),
    (r"(?:como va|como van|progreso de)(?: la| las)? descargas?(?: de archivos)?|estado de (?:la|las) descargas?",
     "progress"),
]


def _number(text: str) -> int:
    words = {"uno": 1, "una": 1, "primero": 1, "dos": 2, "segundo": 2, "tres": 3, "tercero": 3,
             "cuatro": 4, "cinco": 5}
    t = unicodedata.normalize("NFD", (text or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn").strip()
    return int(t) if t.isdigit() else words.get(t, 0)


def _size(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.0f} MB"
    return f"{max(1, n // 1024)} KB"


class FilesTools:
    def __init__(self, plugin):
        self.plugin = plugin
        self._offers = []
        self._connected = None

    def spec(self) -> dict:
        self._watch()
        return {"tag": "files", "name": "Katphi Files", "prompt": PROMPT, "run": self.run,
                "direct": DIRECT, "direct_llm": False}

    def _watch(self) -> None:
        bridge = self.plugin.bridge
        if bridge is None or self._connected is bridge:
            return
        bridge.net_event.connect(self._on_event)
        self._connected = bridge

    def _on_event(self, event: str, data) -> None:
        if event != "offer" or not isinstance(data, dict):
            return
        chat = getattr(self.plugin.browser, "chat_panel", None)
        announce = getattr(chat, "announce", None)
        if callable(announce):
            announce(tr("{who} te quiere enviar «{name}» ({size}) por Katphi Files. Di «acepta el archivo» o "
                        "«rechaza el archivo».", who=data.get("nick") or tr("Alguien"),
                        name=data.get("name", ""), size=_size(int(data.get("size") or 0))))

    def _call(self, method, *args, done, then):
        bridge = self.plugin.bridge
        if bridge is None:
            done(False, tr("Katphi Files no está disponible."), "")
            return
        bridge.call(method, *args, on_done=then, on_error=lambda e: done(False, str(e), ""))

    def run(self, arg: str, done) -> None:
        verb, _, rest = (arg or "offers").strip().partition(" ")
        verb, rest = verb.lower(), rest.strip()
        if verb == "offers":
            self._call("file_offers", done=done, then=lambda offers: self._list(offers, done))
        elif verb in ("accept", "decline"):
            self._call("file_offers", done=done, then=lambda offers: self._answer(offers, verb, rest, done))
        elif verb == "progress":
            self._call("transfers", done=done, then=lambda xs: self._progress(xs, done))
        else:
            done(False, tr("Orden no válida para Katphi Files: {arg}", arg=arg), "[Browser] Unknown <files> command.")

    def _pending(self, offers):
        return [o for o in (offers or []) if o.get("state") == "new"]

    def _list(self, offers, done):
        self._offers = self._pending(offers)[:9]
        if not self._offers:
            done(True, tr("No tienes archivos pendientes."), "[Files] No pending offers.")
            return
        parts = [f"{i}, {o.get('nick') or tr('alguien')}: {o['name']} ({_size(o['size'])})"
                 for i, o in enumerate(self._offers, 1)]
        done(True, tr("Archivos pendientes: {list}. Di «acepta el archivo» y el número.", list="; ".join(parts)),
             "[Files] Pending offers:\n" + "\n".join(parts))

    def _answer(self, offers, verb, rest, done):
        pending = self._pending(offers)
        if not pending:
            done(False, tr("No tienes archivos pendientes."), "")
            return
        n = _number(rest) if rest else (1 if len(pending) == 1 else 0)
        if not n:
            self._offers = pending[:9]
            self._list(offers, done)
            return
        chosen = (self._offers or pending)
        if not 1 <= n <= len(chosen):
            done(False, tr("No existe el archivo {n}.", n=rest), "")
            return
        offer = chosen[n - 1]
        if verb == "accept":
            self._call("accept_offer", offer["id"], "folder", done=done,
                       then=lambda _r: done(True, tr("Descargando «{name}» en tu carpeta de descargas.",
                                                     name=offer["name"]), ""))
        else:
            self._call("decline_offer", offer["id"], done=done,
                       then=lambda _r: done(True, tr("Archivo «{name}» rechazado.", name=offer["name"]), ""))

    def _progress(self, transfers, done):
        active = [t for t in (transfers or []) if t.get("state") in ("downloading", "queued", "paused")]
        if not active:
            done(True, tr("No hay ninguna descarga en curso."), "")
            return
        parts = [f"{t['name']}: {int(t.get('progress', 0) * 100)} %" for t in active[:5]]
        done(True, tr("Descargas: {list}.", list="; ".join(parts)), "")
