"""
Calidad baja opcional (transcodificación local con ffmpeg).

Si ffmpeg está instalado, el emisor puede generar una segunda calidad (480p
por defecto) para quien no puede subir lo bastante (móviles, ADSL). Se le
pasa a ffmpeg por la entrada estándar el mismo fMP4 de la calidad original y
se lee FLV por su salida, que pasa por un segundo Segmenter.

Sin ffmpeg, solo hay calidad original (o la que configure el emisor en OBS).
"""
from __future__ import annotations

from katnet._tr import tr
import asyncio
import logging
import shutil
import struct
from typing import Optional

from .rtmp import PublishSink

logger = logging.getLogger(__name__)


def ffmpeg_path() -> Optional[str]:
    return shutil.which("ffmpeg")


class FlvReader:
    """Lee etiquetas de un flujo FLV y las entrega a un PublishSink."""

    def __init__(self, sink: PublishSink):
        self.sink = sink
        self.buf = bytearray()
        self.header_done = False

    def feed(self, data: bytes) -> None:
        self.buf += data
        if not self.header_done:
            if len(self.buf) < 13:
                return
            if self.buf[:3] != b"FLV":
                raise ValueError(tr("no es FLV"))
            offset = struct.unpack(">I", self.buf[5:9])[0]
            del self.buf[:offset + 4]
            self.header_done = True
        while len(self.buf) >= 11:
            tag_type = self.buf[0]
            size = int.from_bytes(self.buf[1:4], "big")
            if len(self.buf) < 11 + size + 4:
                return
            ts = int.from_bytes(self.buf[4:7], "big") | (self.buf[7] << 24)
            body = bytes(self.buf[11:11 + size])
            del self.buf[:11 + size + 4]
            if tag_type == 8:
                self.sink.on_audio(ts, body)
            elif tag_type == 9:
                self.sink.on_video(ts, body)
            elif tag_type == 18:
                from . import amf
                try:
                    vals = amf.decode_all(body)
                    if len(vals) >= 2 and vals[0] == "onMetaData" and isinstance(vals[1], dict):
                        self.sink.on_metadata(vals[1])
                except Exception:
                    pass


class Transcoder:
    def __init__(self, sink: PublishSink, height: int = 480, video_kbps: int = 900,
                 audio_kbps: int = 96):
        self.sink = sink
        self.height = height
        self.video_kbps = video_kbps
        self.audio_kbps = audio_kbps
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._writer_task: Optional[asyncio.Task] = None
        self.failed = False

    async def start(self) -> bool:
        exe = ffmpeg_path()
        if not exe:
            return False
        args = [exe, "-loglevel", "error", "-fflags", "+genpts+nobuffer",
                "-f", "mp4", "-i", "pipe:0",
                "-map", "0:v:0?", "-map", "0:a:0?",
                "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
                "-profile:v", "main", "-pix_fmt", "yuv420p",
                "-vf", f"scale=-2:{self.height}",
                "-b:v", f"{self.video_kbps}k", "-maxrate", f"{self.video_kbps}k",
                "-bufsize", f"{self.video_kbps * 2}k",
                "-force_key_frames", "expr:gte(t,n_forced*2)",
                "-c:a", "aac", "-b:a", f"{self.audio_kbps}k", "-ac", "2",
                "-f", "flv", "pipe:1"]
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        except Exception as e:
            logger.warning(tr("No se pudo arrancar ffmpeg: %s"), e)
            return False
        self._reader_task = asyncio.ensure_future(self._read())
        self._writer_task = asyncio.ensure_future(self._write())
        logger.info(tr("Transcodificación a %sp activa"), self.height)
        return True

    def feed(self, data: bytes) -> None:
        """Init o trozo de la calidad original, en orden."""
        if self.proc is None or self.failed:
            return
        try:
            self._queue.put_nowait(data)
        except asyncio.QueueFull:
            logger.warning(tr("ffmpeg no da abasto; se detiene la calidad baja"))
            self.failed = True
            asyncio.ensure_future(self.stop())

    async def _write(self) -> None:
        try:
            while True:
                data = await self._queue.get()
                if data is None:
                    break
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
        except (ConnectionError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            try:
                self.proc.stdin.close()
            except Exception:
                pass

    async def _read(self) -> None:
        reader = FlvReader(self.sink)
        try:
            while True:
                data = await self.proc.stdout.read(65536)
                if not data:
                    break
                reader.feed(data)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.warning(tr("Calidad baja detenida: %s"), e)
        err = b""
        try:
            err = await asyncio.wait_for(self.proc.stderr.read(2000), 1)
        except Exception:
            pass
        if err:
            logger.debug("ffmpeg: %s", err.decode("utf-8", "replace"))
        self.sink.on_end()

    async def stop(self) -> None:
        if self.proc is None:
            return
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        try:
            await asyncio.wait_for(self.proc.wait(), 3)
        except asyncio.TimeoutError:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
        for t in (self._reader_task, self._writer_task):
            if t:
                t.cancel()
        self.proc = None
