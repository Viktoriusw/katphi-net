"""
Del flujo RTMP a trozos (pieces) CMAF numerados, sin recodificar.

- Segmento: empieza en un fotograma clave (lo marca el intervalo de
  fotogramas clave de OBS; se recomiendan 1–2 s). Es por donde puede empezar
  a reproducir quien se une.
- Trozo (piece): parte de un segmento de ~``chunk_ms`` (500 ms por defecto),
  un moof+mdat independiente. Es la unidad que se firma y se reparte por la
  malla P2P: un espectador puede reenviar el primer trozo de un segmento
  antes de que el segmento termine (latencia tipo LL-HLS).

Los trozos se numeran con ``pn`` creciente. ``iv`` (versión del init) cambia
si cambian los códecs o la resolución: hace falta un init nuevo.
"""
from __future__ import annotations

from katnet._tr import tr
import logging
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from . import fmp4
from .codecs import Sample, TrackConfig, audio_frame_ms, parse_audio, parse_video
from .rtmp import PublishSink

logger = logging.getLogger(__name__)

FLAG_SEGMENT_START = 1
AUDIO_ONLY_SEGMENT_MS = 2000
INIT_WAIT_MS = 1500      # espera máxima a la configuración de la otra pista


@dataclass
class PieceInfo:
    pn: int
    seg: int
    part: int
    flags: int
    dts: int           # ms desde el inicio de la emisión
    dur: int           # ms
    iv: int

    @property
    def segment_start(self) -> bool:
        return bool(self.flags & FLAG_SEGMENT_START)


@dataclass
class InitInfo:
    iv: int
    data: bytes
    video: Optional[TrackConfig]
    audio: Optional[TrackConfig]
    codecs: str = field(default="")


class Segmenter(PublishSink):
    def __init__(self, on_init: Callable[[InitInfo], None],
                 on_piece: Callable[[PieceInfo, bytes], None],
                 on_metadata: Optional[Callable[[dict], None]] = None,
                 on_end: Optional[Callable[[], None]] = None,
                 chunk_ms: int = 500, first_pn: int = 0, first_iv: int = 0):
        self.on_init_cb = on_init
        self.on_piece_cb = on_piece
        self.on_metadata_cb = on_metadata
        self.on_end_cb = on_end
        self.chunk_ms = chunk_ms
        self.meta: dict = {}
        self.video_cfg: Optional[TrackConfig] = None
        self.audio_cfg: Optional[TrackConfig] = None
        self.init: Optional[InitInfo] = None
        self.iv = first_iv
        self.pn = first_pn
        self.seg = -1
        self.part = 0
        self.base: Optional[int] = None
        self._v: List[Sample] = []          # vídeo del trozo en curso
        self._a: List[Sample] = []          # audio del trozo en curso
        self._v_prev_dur: Optional[int] = None
        self._a_prev_dur: Optional[int] = None
        self._piece_start: Optional[int] = None
        self._piece_is_seg_start = False
        self._waiting: List[Sample] = []    # muestras antes de tener init
        self._last_dts = {"video": None, "audio": None}
        self._reinit_pending = False

    # ── Entrada desde RTMP ───────────────────────────────────────────────

    def on_metadata(self, meta: dict) -> None:
        self.meta = dict(meta)
        if self.on_metadata_cb:
            self.on_metadata_cb(self.meta)

    def on_video(self, ts: int, body: bytes) -> None:
        self._on_parsed(parse_video(ts, body))

    def on_audio(self, ts: int, body: bytes) -> None:
        self._on_parsed(parse_audio(ts, body))

    def on_end(self) -> None:
        self.flush()
        if self.on_end_cb:
            self.on_end_cb()

    def _on_parsed(self, res) -> None:
        if res is None:
            return
        kind, obj = res
        if kind == "config":
            self._on_config(obj)
        else:
            self._on_sample(obj)

    def _on_config(self, cfg: TrackConfig) -> None:
        if cfg.kind == "video":
            if not cfg.width and self.meta.get("width"):
                cfg.width = int(self.meta["width"])
                cfg.height = int(self.meta.get("height") or 0)
            if cfg.same_as(self.video_cfg):
                return
            self.video_cfg = cfg
        else:
            if cfg.same_as(self.audio_cfg):
                return
            self.audio_cfg = cfg
        if self.init is not None:
            # Cambio de códec/resolución: init nuevo en el próximo segmento
            self._reinit_pending = True

    # ── Muestras ─────────────────────────────────────────────────────────

    def _on_sample(self, s: Sample) -> None:
        if self.base is None:
            self.base = s.dts
        s.dts -= self.base
        last = self._last_dts[s.kind]
        if last is not None and s.dts < last:
            # Marcha atrás (reconexión de OBS): se trata como un flujo nuevo
            logger.info(tr("Marcas de tiempo hacia atrás en %s; se reinicia el flujo"), s.kind)
            self.flush()
            self.base = s.dts + self.base - (self._piece_end_dts() + 40)
            s.dts = self._piece_end_dts() + 40
            self._last_dts = {"video": None, "audio": None}
            self._reinit_pending = True
        self._last_dts[s.kind] = s.dts
        if self.init is None:
            self._waiting.append(s)
            self._try_init()
            return
        self._add(s)

    def _piece_end_dts(self) -> int:
        vals = [x for x in self._last_dts.values() if x is not None]
        return max(vals) if vals else 0

    def _try_init(self) -> None:
        have_v = self.video_cfg is not None
        have_a = self.audio_cfg is not None
        if not self._waiting:
            return
        span = self._waiting[-1].dts - self._waiting[0].dts
        ready = (have_v and have_a) or ((have_v or have_a) and span >= INIT_WAIT_MS)
        if not ready:
            if span > 10000:
                self._waiting = self._waiting[-500:]
            return
        self._emit_init()
        waiting, self._waiting = self._waiting, []
        for s in waiting:
            self._add(s)

    def _emit_init(self) -> None:
        self.iv += 1 if self.init is not None else 0
        data = fmp4.init_segment(self.video_cfg, self.audio_cfg)
        codecs = ",".join(c.codec_string for c in (self.video_cfg, self.audio_cfg) if c)
        self.init = InitInfo(self.iv, data, self.video_cfg, self.audio_cfg, codecs)
        self._reinit_pending = False
        logger.info("Init v%s: %s", self.iv, codecs)
        self.on_init_cb(self.init)

    def _add(self, s: Sample) -> None:
        has_video = self.init.video is not None
        if s.kind == "video":
            if not has_video:
                return
            if self._piece_start is None:
                if not s.key:
                    return              # esperar al primer fotograma clave
                self._start_piece(s.dts, segment_start=True)
            elif s.key:
                self._cut(s.dts)
                if self._reinit_pending:
                    self._emit_init()
                self._start_piece(s.dts, segment_start=True)
            elif s.dts - self._piece_start >= self.chunk_ms:
                self._cut(s.dts)
                self._start_piece(s.dts, segment_start=False)
            self._v.append(s)
        else:
            if self.init.audio is None:
                return
            if not has_video:
                if self._piece_start is None:
                    self._start_piece(s.dts, segment_start=True)
                elif s.dts - self._piece_start >= self.chunk_ms:
                    self._cut(s.dts)
                    seg_start = (s.dts - self._seg_start_dts) >= AUDIO_ONLY_SEGMENT_MS
                    if seg_start and self._reinit_pending:
                        self._emit_init()
                    self._start_piece(s.dts, segment_start=seg_start)
            elif self._piece_start is None:
                return                  # audio anterior al primer fotograma clave
            self._a.append(s)

    def _start_piece(self, dts: int, segment_start: bool) -> None:
        self._piece_start = dts
        self._piece_is_seg_start = segment_start
        if segment_start:
            self.seg += 1
            self.part = 0
            self._seg_start_dts = dts
        else:
            self.part += 1

    def _cut(self, next_dts: Optional[int]) -> None:
        """Cierra el trozo en curso. ``next_dts``: dts de la siguiente muestra
        de vídeo (duración exacta de la última); None al terminar."""
        if not self._v and not self._a:
            return
        tracks = []
        dur_ms = 0
        if self._v:
            samples, total = [], 0
            for i, s in enumerate(self._v):
                if i + 1 < len(self._v):
                    d = self._v[i + 1].dts - s.dts
                elif next_dts is not None:
                    d = next_dts - s.dts
                else:
                    d = self._v_prev_dur or 33
                d = max(1, d)
                self._v_prev_dur = d
                total += d
                samples.append((d * 90, fmp4.FLAG_SYNC if s.key else fmp4.FLAG_NON_SYNC,
                                s.cts * 90, s.data))
            tracks.append((fmp4.VIDEO_TRACK, self._v[0].dts * 90, samples))
            dur_ms = total
        if self._a:
            cfg = self.init.audio
            scale = fmp4.audio_timescale(cfg)
            default = audio_frame_ms(cfg)
            samples = []
            for i, s in enumerate(self._a):
                if i + 1 < len(self._a):
                    d_ms = self._a[i + 1].dts - s.dts
                else:
                    d_ms = default
                d_ms = max(1, d_ms) if d_ms > 0 else default
                samples.append((max(1, round(d_ms * scale / 1000)), fmp4.FLAG_SYNC, 0, s.data))
            tracks.append((fmp4.AUDIO_TRACK, round(self._a[0].dts * scale / 1000), samples))
            if not self._v:
                dur_ms = int((self._a[-1].dts - self._a[0].dts) + default)
        data = fmp4.fragment(self.pn + 1, tracks)
        info = PieceInfo(self.pn, self.seg, self.part,
                         FLAG_SEGMENT_START if self._piece_is_seg_start else 0,
                         self._piece_start, max(1, int(dur_ms)), self.iv)
        self.pn += 1
        self._v, self._a = [], []
        self.on_piece_cb(info, data)

    def flush(self) -> None:
        if self.init is not None:
            self._cut(None)
        self._piece_start = None
