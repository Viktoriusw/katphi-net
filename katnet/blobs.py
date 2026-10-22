"""
Tamaño de bloque común a la bóveda y al intercambio de archivos.

Los archivos viajan en bloques de 1 MiB verificados uno a uno con SHA-256;
la bóveda cifra con el mismo tamaño de bloque, así que un archivo de la
bóveda se sirve sin volver a trocearlo.
"""
from __future__ import annotations

CHUNK = 1024 * 1024


def chunk_count(size: int) -> int:
    return max(1, (size + CHUNK - 1) // CHUNK)
