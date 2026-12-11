"""
Katphi TV desde el asistente y el control por voz: «¿qué canales hay en
directo?», «pon el canal 2», «cierra la tele». Emitir necesita OBS, así que no
se ofrece por voz.
"""
from __future__ import annotations

import unicodedata

from katnet._tr import tr

PROMPT = """Katphi TV plugin (live P2P video rooms):
- <tv>list</tv> lists the live rooms, numbered.
- <tv>watch N</tv> (or <tv>watch NAME</tv>) opens room N in a player window; <tv>close</tv> closes the players."""

DIRECT = [
    (r"(?:que|cuales) (?:canales|salas|emisiones) (?:hay|estan)(?: en directo)?|(?:lista|dime) (?:los )?canales|"
     r"que hay en (?:la )?(?:tele|katphi tv)", "list"),
    (r"(?:pon|abre|mira|ver|quiero ver)(?: el| la)? (?:canal|sala)(?: numero)? (.+)", "watch {}"),
    (r"(?:cierra|quita|apaga)(?: la)? (?:tele|television|katphi tv|emision|reproduccion)", "close"),
]


def _plain(text: str) -> str:
    t = unicodedata.normalize("NFD", (text or "").lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn").strip(" .,:;!?¿¡\"'«»")


def _number(text: str) -> int:
    words = {"uno": 1, "una": 1, "primero": 1, "primera": 1, "dos": 2, "segundo": 2, "segunda": 2,
             "tres": 3, "tercero": 3, "tercera": 3, "cuatro": 4, "cinco": 5}
    t = _plain(text)
    return int(t) if t.isdigit() else words.get(t, 0)


class TVTools:
    def __init__(self, plugin):
        self.plugin = plugin

    def spec(self) -> dict:
        return {"tag": "tv", "name": "Katphi TV", "prompt": PROMPT, "run": self.run,
                "direct": DIRECT, "direct_llm": False}

    def _rooms(self):
        bridge = self.plugin.bridge
        rooms = list(getattr(bridge, "last_rooms", None) or [])
        return [r for r in rooms if not r.get("own")][:12]

    def run(self, arg: str, done) -> None:
        verb, _, rest = (arg or "list").strip().partition(" ")
        verb, rest = verb.lower(), rest.strip()
        bridge = self.plugin.bridge
        if bridge is None:
            done(False, tr("Katphi TV no está disponible."), "")
            return
        if verb == "close":
            self.plugin.close_extra()
            done(True, tr("Reproductores cerrados."), "")
            return
        rooms = self._rooms()
        if verb == "list":
            if not bridge.ready:
                done(False, tr("Katphi TV aún se está conectando a la red."), "")
            elif not rooms:
                done(True, tr("No hay ninguna sala en directo ahora mismo."), "[TV] No live rooms.")
            else:
                parts = [f"{i}, {r.get('title') or r['room_id'][:8]}" for i, r in enumerate(rooms, 1)]
                done(True, tr("Salas en directo: {list}. Di «pon el canal» y el número.", list="; ".join(parts)),
                     "[TV] Live rooms:\n" + "\n".join(parts))
        elif verb == "watch":
            n = _number(rest)
            room = rooms[n - 1] if n and 1 <= n <= len(rooms) else None
            if room is None and rest:
                wanted = _plain(rest)
                room = next((r for r in rooms if wanted and wanted in _plain(r.get("title"))), None)
            if room is None:
                done(False, tr("No encuentro esa sala. Di «qué canales hay»."), "")
                return
            self.plugin.open_player(room["room_id"], room.get("title", ""), False)
            done(True, tr("Abriendo «{title}».", title=room.get("title") or tr("la sala")), "")
        else:
            done(False, tr("Orden no válida para Katphi TV: {arg}", arg=arg), "[Browser] Unknown <tv> command.")
