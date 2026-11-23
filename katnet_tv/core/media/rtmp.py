"""
Servidor RTMP de ingesta (lo que usa OBS para emitir).

En OBS: Ajustes → Emisión → Servicio "Personalizado":
    Servidor:          rtmp://127.0.0.1:1935/live
    Clave de emisión:  la que muestra el plugin

La clave es un token local: solo autoriza a OBS ante Katphi TV y nunca sale
del equipo. Escucha en 127.0.0.1 por defecto.

Implementa lo necesario para recibir una emisión: handshake simple,
troceado de mensajes (chunk stream), control de protocolo, comandos AMF0
(connect, createStream, publish...) y mensajes de audio, vídeo y metadatos.
Soporta Enhanced RTMP (HEVC, AV1, VP9, Opus).
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import logging
import os
import struct
import time
from typing import Callable, Dict, Optional

from . import amf

logger = logging.getLogger(__name__)

DEFAULT_PORT = 1935
HANDSHAKE_SIZE = 1536
OUT_CHUNK = 4096
WINDOW = 2_500_000
MAX_MESSAGE = 16 * 1024 * 1024

MSG_SET_CHUNK, MSG_ABORT, MSG_ACK, MSG_USER, MSG_WINDOW, MSG_PEER_BW = 1, 2, 3, 4, 5, 6
MSG_AUDIO, MSG_VIDEO = 8, 9
MSG_DATA_AMF3, MSG_CMD_AMF3, MSG_DATA_AMF0, MSG_CMD_AMF0 = 15, 17, 18, 20


class PublishSink:
    """Lo que recibe la emisión. Lo implementa el emisor del nodo."""

    def on_metadata(self, meta: dict) -> None: ...
    def on_audio(self, ts: int, body: bytes) -> None: ...
    def on_video(self, ts: int, body: bytes) -> None: ...
    def on_end(self) -> None: ...


class _ChunkState:
    __slots__ = ("ts", "delta", "length", "type", "sid", "buf", "ext")

    def __init__(self):
        self.ts = self.delta = self.length = self.type = self.sid = 0
        self.buf = bytearray()
        self.ext = False


class RtmpSession:
    def __init__(self, server: "RtmpServer", reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter):
        self.server = server
        self.reader = reader
        self.writer = writer
        self.in_chunk = 128
        self.states: Dict[int, _ChunkState] = {}
        self.received = 0
        self.last_ack = 0
        self.ack_window = WINDOW
        self.sink: Optional[PublishSink] = None
        self.app = ""
        self.publishing = False
        self.peer = writer.get_extra_info("peername")

    # ── Envío ────────────────────────────────────────────────────────────

    def send(self, csid: int, mtype: int, payload: bytes, sid: int = 0, ts: int = 0) -> None:
        out = bytearray()
        first = True
        for off in range(0, max(len(payload), 1), OUT_CHUNK):
            chunk = payload[off:off + OUT_CHUNK]
            if first:
                out.append(csid & 0x3F)
                out += min(ts, 0xFFFFFF).to_bytes(3, "big")
                out += len(payload).to_bytes(3, "big")
                out.append(mtype)
                out += struct.pack("<I", sid)
                first = False
            else:
                out.append(0xC0 | (csid & 0x3F))
            out += chunk
        self.writer.write(bytes(out))

    def send_command(self, *values, sid: int = 0) -> None:
        self.send(5 if sid else 3, MSG_CMD_AMF0, amf.encode(*values), sid)

    def send_control(self, mtype: int, payload: bytes) -> None:
        self.send(2, mtype, payload)

    # ── Recepción ────────────────────────────────────────────────────────

    async def _read(self, n: int) -> bytes:
        data = await self.reader.readexactly(n)
        self.received += n
        if self.received - self.last_ack >= self.ack_window:
            self.last_ack = self.received
            self.send_control(MSG_ACK, struct.pack(">I", self.received & 0xFFFFFFFF))
        return data

    async def handshake(self) -> None:
        c0c1 = await self.reader.readexactly(1 + HANDSHAKE_SIZE)
        if c0c1[0] != 3:
            raise ConnectionError(tr("versión RTMP no soportada: {value}", value=c0c1[0]))
        s1 = struct.pack(">I", int(time.monotonic() * 1000) & 0xFFFFFFFF) + b"\0" * 4 \
            + os.urandom(HANDSHAKE_SIZE - 8)
        c1 = c0c1[1:]
        s2 = c1[:4] + struct.pack(">I", int(time.monotonic() * 1000) & 0xFFFFFFFF) + c1[8:]
        self.writer.write(b"\x03" + s1 + s2)
        await self.writer.drain()
        await self.reader.readexactly(HANDSHAKE_SIZE)   # C2

    async def read_message(self):
        b = (await self._read(1))[0]
        fmt, csid = b >> 6, b & 0x3F
        if csid == 0:
            csid = 64 + (await self._read(1))[0]
        elif csid == 1:
            x = await self._read(2)
            csid = 64 + x[0] + x[1] * 256
        st = self.states.get(csid)
        if st is None:
            if fmt != 0:
                raise ConnectionError(tr("chunk stream sin cabecera completa"))
            st = self.states[csid] = _ChunkState()
        new_message = not st.buf
        if fmt == 0:
            h = await self._read(11)
            ts = int.from_bytes(h[0:3], "big")
            st.length = int.from_bytes(h[3:6], "big")
            st.type = h[6]
            st.sid = struct.unpack("<I", h[7:11])[0]
            st.ext = ts == 0xFFFFFF
            if st.ext:
                ts = struct.unpack(">I", await self._read(4))[0]
            st.ts = ts
            st.delta = 0
        elif fmt in (1, 2):
            h = await self._read(7 if fmt == 1 else 3)
            delta = int.from_bytes(h[0:3], "big")
            if fmt == 1:
                st.length = int.from_bytes(h[3:6], "big")
                st.type = h[6]
            st.ext = delta == 0xFFFFFF
            if st.ext:
                delta = struct.unpack(">I", await self._read(4))[0]
            st.delta = delta
            st.ts = (st.ts + delta) & 0xFFFFFFFF
        else:
            if st.ext:
                await self._read(4)
            if new_message:
                st.ts = (st.ts + st.delta) & 0xFFFFFFFF
        if st.length > MAX_MESSAGE:
            raise ConnectionError(tr("mensaje RTMP demasiado grande"))
        n = min(self.in_chunk, st.length - len(st.buf))
        if n > 0:
            st.buf += await self._read(n)
        if len(st.buf) >= st.length:
            body = bytes(st.buf)
            st.buf = bytearray()
            return st.type, st.ts, st.sid, body
        return None

    async def run(self) -> None:
        await self.handshake()
        while True:
            msg = await self.read_message()
            if msg is None:
                continue
            mtype, ts, sid, body = msg
            await self.on_message(mtype, ts, sid, body)
            await self.writer.drain()

    async def on_message(self, mtype: int, ts: int, sid: int, body: bytes) -> None:
        if mtype == MSG_SET_CHUNK:
            self.in_chunk = max(1, struct.unpack(">I", body[:4])[0] & 0x7FFFFFFF)
        elif mtype == MSG_WINDOW:
            self.ack_window = max(1, struct.unpack(">I", body[:4])[0])
        elif mtype == MSG_USER:
            if len(body) >= 6 and struct.unpack(">H", body[:2])[0] == 6:   # PingRequest
                self.send_control(MSG_USER, struct.pack(">H", 7) + body[2:6])
        elif mtype in (MSG_CMD_AMF0, MSG_CMD_AMF3):
            if mtype == MSG_CMD_AMF3 and body[:1] == b"\x00":
                body = body[1:]
            await self.on_command(amf.decode_all(body), sid)
        elif mtype in (MSG_DATA_AMF0, MSG_DATA_AMF3):
            if mtype == MSG_DATA_AMF3 and body[:1] == b"\x00":
                body = body[1:]
            self.on_data(body)
        elif mtype == MSG_AUDIO and self.sink:
            self.sink.on_audio(ts, body)
        elif mtype == MSG_VIDEO and self.sink:
            self.sink.on_video(ts, body)

    def on_data(self, body: bytes) -> None:
        try:
            values = amf.decode_all(body)
        except amf.AmfError:
            return
        if values and values[0] == "@setDataFrame":
            values = values[1:]
        if len(values) >= 2 and values[0] == "onMetaData" and isinstance(values[1], dict):
            if self.sink:
                self.sink.on_metadata(values[1])

    async def on_command(self, values, sid: int) -> None:
        if not values or not isinstance(values[0], str):
            return
        name = values[0]
        txid = values[1] if len(values) > 1 and isinstance(values[1], float) else 0
        if name == "connect":
            obj = values[2] if len(values) > 2 and isinstance(values[2], dict) else {}
            self.app = str(obj.get("app", "")).strip("/")
            self.send_control(MSG_WINDOW, struct.pack(">I", WINDOW))
            self.send_control(MSG_PEER_BW, struct.pack(">IB", WINDOW, 2))
            self.send_control(MSG_SET_CHUNK, struct.pack(">I", OUT_CHUNK))
            props = {"fmsVer": "FMS/3,0,1,123", "capabilities": 31.0}
            if "fourCcList" in obj:
                props["fourCcList"] = ["av01", "vp09", "hvc1", "avc1", "Opus", "mp4a"]
            self.send_command("_result", txid, props,
                              {"level": "status", "code": "NetConnection.Connect.Success",
                               "description": "Connection succeeded.", "objectEncoding": 0.0})
        elif name == "createStream":
            self.send_command("_result", txid, None, 1.0)
        elif name in ("releaseStream", "FCPublish", "getStreamLength"):
            if txid:
                self.send_command("_result", txid, None, amf.UNDEF)
        elif name == "publish":
            key = str(values[3]) if len(values) > 3 else ""
            key = key.split("?", 1)[0].strip("/")
            # OBS manda "live/<clave>" si la clave va en la URL del servidor
            if "/" in key:
                key = key.rsplit("/", 1)[1]
            sink = self.server.authorize(self.app, key) if not self.publishing else None
            if sink is None:
                logger.warning(tr("RTMP: clave de emisión rechazada desde %s"), self.peer)
                self.send_command("onStatus", 0.0, None,
                                  {"level": "error", "code": "NetStream.Publish.BadName",
                                   "description": tr("Clave de emisión no válida")}, sid=sid or 1)
                await self.writer.drain()
                raise ConnectionError(tr("clave no válida"))
            self.sink = sink
            self.publishing = True
            self.send_control(MSG_USER, struct.pack(">HI", 0, sid or 1))   # StreamBegin
            self.send_command("onStatus", 0.0, None,
                              {"level": "status", "code": "NetStream.Publish.Start",
                               "description": tr("Emisión iniciada")}, sid=sid or 1)
            logger.info(tr("RTMP: emisión iniciada desde %s"), self.peer)
        elif name in ("FCUnpublish", "deleteStream", "closeStream"):
            self.end()

    def end(self) -> None:
        if self.sink:
            sink, self.sink = self.sink, None
            self.publishing = False
            try:
                sink.on_end()
            except Exception:
                logger.exception(tr("Error al terminar la emisión"))


class RtmpServer:
    """``authorize(app, key)`` devuelve el PublishSink o None si la clave no vale."""

    def __init__(self, authorize: Callable[[str, str], Optional[PublishSink]],
                 host: str = "127.0.0.1", port: int = DEFAULT_PORT):
        self.authorize = authorize
        self.host = host
        self.port = port
        self._server: Optional[asyncio.base_events.Server] = None
        self.sessions = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._on_client, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        logger.info(tr("Ingesta RTMP en rtmp://%s:%s/live"), self.host, self.port)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for s in list(self.sessions):
            s.writer.close()
            s.end()

    async def _on_client(self, reader, writer) -> None:
        session = RtmpSession(self, reader, writer)
        self.sessions.add(session)
        try:
            await session.run()
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as e:
            logger.debug(tr("RTMP: sesión terminada: %s"), e)
        except Exception:
            logger.exception(tr("RTMP: error en la sesión"))
        finally:
            session.end()
            self.sessions.discard(session)
            try:
                writer.close()
            except Exception:
                pass
