"""
Validación estricta del vídeo recibido de la red.

La firma solo demuestra que los datos vienen del dueño de la sala, y cualquiera
puede crear una sala: un emisor malicioso firma lo que quiera. Si esos bytes
llegaran al reproductor sin mirarlos, una lista de reproducción (``#EXTM3U``)
haría que mpv o FFmpeg se conectaran a la URL que dijera, FUERA de Tor, y el
emisor conocería la IP real del espectador.

Por eso solo se acepta exactamente lo que escribe ``fmp4.py``:

- init: ``ftyp`` + ``moov``, con una lista cerrada de cajas y códecs y sin
  referencias a datos externos (``dref`` autocontenida).
- trozo: ``moof`` + ``mdat``, con desplazamientos y tamaños coherentes.

Es una lista blanca a propósito: si ``fmp4.py`` cambia de formato, este módulo
tiene que cambiar con él (los tests pasan la salida real del segmentador).

El contenido de los decodificadores (avcC, esds, muestras de mdat...) es opaco
aquí: un fallo de memoria en un decodificador no se evita con esto.
"""
from __future__ import annotations

from katnet._tr import tr
import re
import struct
from typing import Iterator, List, Tuple

MAX_INIT = 256 * 1024

_FTYP_BODY = b"iso6\0\0\0\0iso6cmfcisommp41"
_VISUAL = {b"avc1": b"avcC", b"hvc1": b"hvcC", b"av01": b"av1C", b"vp09": b"vpcC"}
_AUDIO = {b"mp4a": b"esds", b"Opus": b"dOps"}
_VISUAL_HEAD = 78
_AUDIO_HEAD = 28
_CODEC_RE = re.compile(r"^(avc1|hvc1|av01|vp09|mp4a|opus)(\.[0-9A-Za-z.]*)?$", re.I)
_HANDLERS = {b"vide": b"VideoHandler\0", b"soun": b"SoundHandler\0"}
# Tamaño total exacto de las cajas de longitud fija que escribe fmp4.py
_FIXED = {b"mvhd": 108, b"tkhd": 92, b"mdhd": 44, b"vmhd": 20, b"smhd": 16, b"trex": 32,
          b"mehd": 20, b"stts": 16, b"stsc": 16, b"stsz": 20, b"stco": 16,
          b"mfhd": 16, b"tfhd": 16, b"tfdt": 20}


class MediaRejected(Exception):
    """Los datos no son el vídeo que produce Katphi TV."""


def _boxes(data: bytes, start: int = 0, end: int = -1) -> Iterator[Tuple[bytes, int, int]]:
    """(tipo, inicio del cuerpo, fin). Sin tamaños especiales (0 = hasta el
    final, 1 = 64 bits): fmp4.py nunca los usa."""
    end = len(data) if end < 0 else end
    pos = start
    while pos < end:
        if end - pos < 8:
            raise MediaRejected(tr("caja truncada"))
        size, typ = struct.unpack_from(">I4s", data, pos)
        if size < 8 or pos + size > end:
            raise MediaRejected(tr("tamaño de caja no válido"))
        yield typ, pos + 8, pos + size
        pos += size


def _exact(data: bytes, start: int, end: int, expected: Tuple[bytes, ...],
           where: str) -> List[Tuple[bytes, int, int]]:
    found = list(_boxes(data, start, end))
    if tuple(b[0] for b in found) != expected:
        raise MediaRejected(tr("{where}: cajas no permitidas", where=where))
    return found


def _fixed(typ: bytes, start: int, end: int) -> None:
    if end - start + 8 != _FIXED[typ]:
        raise MediaRejected(tr("{typ!r}: tamaño inesperado", typ=typ))


def _check_sample_entry(data: bytes, start: int, end: int, handler: bytes) -> None:
    (count,) = struct.unpack_from(">I", data, start + 4)
    if count != 1:
        raise MediaRejected(tr("stsd: número de entradas"))
    entries = list(_boxes(data, start + 8, end))
    if len(entries) != 1:
        raise MediaRejected(tr("stsd: número de entradas"))
    fourcc, body, stop = entries[0]
    if handler == b"vide":
        config, head = _VISUAL.get(fourcc), _VISUAL_HEAD
    else:
        config, head = _AUDIO.get(fourcc), _AUDIO_HEAD
    if config is None:
        raise MediaRejected(tr("códec no permitido: {fourcc!r}", fourcc=fourcc))
    if stop - body < head:
        raise MediaRejected(tr("entrada de muestra truncada"))
    _exact(data, body + head, stop, (config,), tr("entrada de muestra"))


def _check_trak(data: bytes, start: int, end: int) -> None:
    tkhd, mdia = _exact(data, start, end, (b"tkhd", b"mdia"), "trak")
    _fixed(b"tkhd", tkhd[1], tkhd[2])
    mdhd, hdlr, minf = _exact(data, mdia[1], mdia[2], (b"mdhd", b"hdlr", b"minf"), "mdia")
    _fixed(b"mdhd", mdhd[1], mdhd[2])
    if hdlr[2] - hdlr[1] < 24:
        raise MediaRejected(tr("hdlr truncada"))
    handler = data[hdlr[1] + 8:hdlr[1] + 12]
    if _HANDLERS.get(handler) != data[hdlr[1] + 24:hdlr[2]]:
        raise MediaRejected("hdlr no permitida")
    media_header = b"vmhd" if handler == b"vide" else b"smhd"
    mh, dinf, stbl = _exact(data, minf[1], minf[2], (media_header, b"dinf", b"stbl"), "minf")
    _fixed(media_header, mh[1], mh[2])
    # Referencias de datos: una sola, autocontenida. Una URL aquí haría que el
    # reproductor fuera a buscar las muestras a otro sitio.
    (dref,) = _exact(data, dinf[1], dinf[2], (b"dref",), "dinf")
    if data[dref[1]:dref[2]] != struct.pack(">II", 0, 1) + struct.pack(">I4sI", 12, b"url ", 1):
        raise MediaRejected(tr("dref con referencias externas"))
    stsd, *tables = _exact(data, stbl[1], stbl[2],
                           (b"stsd", b"stts", b"stsc", b"stsz", b"stco"), "stbl")
    if stsd[2] - stsd[1] < 8:
        raise MediaRejected(tr("stsd truncada"))
    _check_sample_entry(data, stsd[1], stsd[2], handler)
    for typ, s, e in tables:
        _fixed(typ, s, e)
        if any(data[s:e]):          # en fMP4 las tablas van vacías
            raise MediaRejected(tr("tabla de muestras no vacía"))


def validate_init(data: bytes, codecs: str = "avc1") -> None:
    """Lanza MediaRejected si ``data`` no es un init de ``fmp4.init_segment``."""
    if not isinstance(data, (bytes, bytearray)) or not 0 < len(data) <= MAX_INIT:
        raise MediaRejected(tr("tamaño de init no válido"))
    parts = codecs.split(",") if isinstance(codecs, str) else []
    if not 1 <= len(parts) <= 2 or not all(_CODEC_RE.match(p) for p in parts):
        raise MediaRejected(tr("cadena de códecs no permitida"))
    data = bytes(data)
    ftyp, moov = _exact(data, 0, -1, (b"ftyp", b"moov"), "init")
    if data[ftyp[1]:ftyp[2]] != _FTYP_BODY:
        raise MediaRejected("ftyp no permitida")
    inner = list(_boxes(data, moov[1], moov[2]))
    types = tuple(b[0] for b in inner)
    if types not in ((b"mvhd", b"trak", b"mvex"), (b"mvhd", b"trak", b"trak", b"mvex")):
        raise MediaRejected(tr("moov: cajas no permitidas"))
    _fixed(b"mvhd", inner[0][1], inner[0][2])
    for _typ, s, e in inner[1:-1]:
        _check_trak(data, s, e)
    expected = (b"mehd",) + (b"trex",) * (len(inner) - 2)
    for typ, s, e in _exact(data, inner[-1][1], inner[-1][2], expected, "mvex"):
        _fixed(typ, s, e)


def validate_piece(data: bytes) -> None:
    """Lanza MediaRejected si ``data`` no es un fragmento de ``fmp4.fragment``."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 16:
        raise MediaRejected(tr("trozo demasiado pequeño"))
    data = bytes(data)
    moof, mdat = _exact(data, 0, -1, (b"moof", b"mdat"), tr("trozo"))
    inner = list(_boxes(data, moof[1], moof[2]))
    if not 2 <= len(inner) <= 3 or inner[0][0] != b"mfhd" \
            or any(b[0] != b"traf" for b in inner[1:]):
        raise MediaRejected(tr("moof: cajas no permitidas"))
    _fixed(b"mfhd", inner[0][1], inner[0][2])
    expected_offset = mdat[1]       # el cuerpo de mdat, contado desde el inicio de moof
    tracks = set()
    for _typ, s, e in inner[1:]:
        tfhd, tfdt, trun = _exact(data, s, e, (b"tfhd", b"tfdt", b"trun"), "traf")
        _fixed(b"tfhd", tfhd[1], tfhd[2])
        _fixed(b"tfdt", tfdt[1], tfdt[2])
        (track,) = struct.unpack_from(">I", data, tfhd[1] + 4)
        if track not in (1, 2) or track in tracks:
            raise MediaRejected(tr("pista no válida"))
        tracks.add(track)
        if data[tfhd[1]:tfhd[1] + 4] != struct.pack(">I", 0x020000) \
                or data[trun[1]:trun[1] + 4] != struct.pack(">I", (1 << 24) | 0x000F01):
            raise MediaRejected(tr("indicadores de fragmento no permitidos"))
        if trun[2] - trun[1] < 12:
            raise MediaRejected(tr("trun truncada"))
        count, offset = struct.unpack_from(">Ii", data, trun[1] + 4)
        if count < 1 or trun[2] - trun[1] != 12 + count * 16 or offset != expected_offset:
            raise MediaRejected(tr("trun incoherente"))
        expected_offset += sum(struct.unpack_from(">I", data, trun[1] + 12 + i * 16 + 4)[0]
                               for i in range(count))
    if expected_offset != mdat[2]:
        raise MediaRejected(tr("mdat incoherente"))


def init_video_height(data: bytes) -> int:
    """Alto del vídeo de un init ya validado (entrada de muestra visual), o 0 sin vídeo.

    Es el alto que declara el contenedor; un emisor modificado podría declarar
    otro distinto del que lleva el flujo."""
    try:
        data = bytes(data)
        _ftyp, moov = list(_boxes(data, 0, -1))
        for typ, s, e in _boxes(data, moov[1], moov[2]):
            if typ != b"trak":
                continue
            _tkhd, mdia = list(_boxes(data, s, e))
            _mdhd, hdlr, minf = list(_boxes(data, mdia[1], mdia[2]))
            if data[hdlr[1] + 8:hdlr[1] + 12] != b"vide":
                continue
            _mh, _dinf, stbl = list(_boxes(data, minf[1], minf[2]))
            stsd = next(_boxes(data, stbl[1], stbl[2]))
            _fourcc, body, _stop = next(_boxes(data, stsd[1] + 8, stsd[2]))
            (height,) = struct.unpack_from(">H", data, body + 26)
            return int(height)
    except (MediaRejected, ValueError, StopIteration, struct.error, IndexError):
        pass
    return 0
