"""Streaming PCM16 resampling for call audio.

Each call direction owns one ``StreamResampler``: 8 kHz telephone audio up to
16 kHz for Gemini, and 24 kHz model speech down to 8 kHz for the phone line.

It is a rational L/M resampler with a Kaiser-windowed sinc low-pass FIR:

* upsample by L (zero-stuffing), low-pass, keep every M-th sample;
* the filter cuts off at the telephone band edge (3.4 kHz) so 24 kHz speech
  does not alias when reduced to 8 kHz, and zero-stuffing images are removed
  when 8 kHz audio is raised to 16 kHz;
* filter history and the decimation phase carry across chunks, so 20 ms
  frames join exactly as if the whole call had been resampled at once;
* only the kept outputs are computed, and the group delay is about 3 ms.

Block-based libraries (for example soxr's streaming mode) release audio in
~100 ms bursts, which adds latency and jitter on a live call.
"""

from __future__ import annotations

from functools import lru_cache
from math import gcd

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

PASSBAND_HZ = 3400.0
STOPBAND_ATTENUATION_DB = 60.0


@lru_cache(maxsize=16)
def _design(in_rate: int, out_rate: int) -> tuple[int, int, np.ndarray]:
    g = gcd(in_rate, out_rate)
    up, down = out_rate // g, in_rate // g
    fs = in_rate * up  # rate of the zero-stuffed signal
    nyquist_low = min(in_rate, out_rate) / 2
    cutoff = min(PASSBAND_HZ, 0.85 * nyquist_low)
    transition = max(nyquist_low - cutoff, 200.0) * 2  # stopband edge mirrored past Nyquist
    # Kaiser estimate for 60 dB attenuation.
    beta = 0.1102 * (STOPBAND_ATTENUATION_DB - 8.7)
    taps = int(np.ceil((STOPBAND_ATTENUATION_DB - 8) / (2.285 * 2 * np.pi * transition / fs))) | 1
    centre = (taps - 1) / 2
    n = np.arange(taps) - centre
    edge = (cutoff + transition / 2) / fs
    h = 2 * edge * np.sinc(2 * edge * n) * np.kaiser(taps, beta)
    h *= up / h.sum()  # unity passband gain after zero-stuffing
    return up, down, h[::-1].astype(np.float64).copy()  # reversed for dot-product filtering


class StreamResampler:
    def __init__(self, in_rate: int, out_rate: int) -> None:
        self.in_rate, self.out_rate = in_rate, out_rate
        self._passthrough = in_rate == out_rate
        if not self._passthrough:
            self._up, self._down, self._taps = _design(in_rate, out_rate)
        self.reset()

    def reset(self) -> None:
        """Drop filter history (used on barge-in, when queued speech is discarded)."""
        self._odd = b""
        if not self._passthrough:
            self._history = np.zeros(len(self._taps) - 1)
            self._phase = 0  # upsampled samples to skip before the next kept output

    def process(self, pcm16: bytes, *, last: bool = False) -> bytes:
        """Resample little-endian mono PCM16; returns the output that is ready now."""
        data = self._odd + pcm16
        if len(data) % 2:
            self._odd, data = data[-1:], data[:-1]
        else:
            self._odd = b""
        if self._passthrough:
            return data
        x = np.frombuffer(data, dtype="<i2").astype(np.float64)
        if last:
            x = np.concatenate([x, np.zeros((len(self._taps) // 2) // self._up + 1)])
        if not len(x):
            return b""
        stuffed = np.zeros(len(x) * self._up)
        stuffed[::self._up] = x
        buffer = np.concatenate([self._history, stuffed])
        windows = sliding_window_view(buffer, len(self._taps))[self._phase::self._down]
        out = windows @ self._taps
        self._phase = (self._phase - len(stuffed)) % self._down
        self._history = buffer[len(buffer) - (len(self._taps) - 1):]
        return np.clip(np.rint(out), -32768, 32767).astype("<i2").tobytes()

    def flush(self) -> bytes:
        """Emit the filter's tail (group delay) at the end of an utterance."""
        return self.process(b"", last=True)
