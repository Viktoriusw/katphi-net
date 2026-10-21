"""Limitador de ancho de banda (cubo de fichas) y medidor de tasa."""
from __future__ import annotations

import asyncio
import time


class TokenBucket:
    """Limita bytes/s. ``rate`` <= 0 significa sin límite."""

    def __init__(self, rate: float, burst: float = 0):
        self.rate = 0.0
        self.burst = 0.0
        self._tokens = 0.0
        self._last = time.monotonic()
        self.set_rate(rate, burst)

    def set_rate(self, rate: float, burst: float = 0) -> None:
        self.rate = float(max(0.0, rate))
        # Ráfaga por defecto: 250 ms de tráfico, mínimo una trama grande
        self.burst = float(burst or max(self.rate * 0.25, 128 * 1024))
        self._tokens = min(self._tokens, self.burst)

    def _refill(self) -> None:
        now = time.monotonic()
        self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
        self._last = now

    async def acquire(self, n: int) -> None:
        if self.rate <= 0:
            return
        while True:
            self._refill()
            if self._tokens >= min(n, self.burst):
                self._tokens -= n     # puede quedar negativo: deuda que se paga esperando
                return
            await asyncio.sleep(max(0.005, (min(n, self.burst) - self._tokens) / self.rate))


class RateMeter:
    """Media móvil exponencial de bytes/s."""

    def __init__(self, half_life: float = 3.0):
        self.half_life = half_life
        self._rate = 0.0
        self._acc = 0
        self._last = time.monotonic()
        self.total = 0

    def add(self, n: int) -> None:
        self._acc += n
        self.total += n
        self._tick()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = now - self._last
        if dt >= 0.5:
            alpha = 1 - 0.5 ** (dt / self.half_life)
            self._rate += alpha * (self._acc / dt - self._rate)
            self._acc = 0
            self._last = now

    @property
    def rate(self) -> float:
        self._tick()
        return self._rate
