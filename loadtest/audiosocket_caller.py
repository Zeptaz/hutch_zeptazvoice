"""Scripted phone callers for the telephony worker: one end-to-end call or N concurrent calls.

Each caller behaves like Asterisk plus a person:

1. registers the call (caller and dialed number) with the worker's control API,
2. opens the AudioSocket and sends the call UUID,
3. streams 20 ms signed-linear 8 kHz frames in real time (silence, or a tone
   while "speaking"; the fake Gemini backend turns each spoken segment into
   the next scripted utterance),
4. types the retailer ID on the keypad when the opening prompt has played,
5. measures, per reply: time from the end of the caller's speech (or keypad
   entry) to the first audio frame back, and gaps between audio frames.

    python -m loadtest.audiosocket_caller --calls 1 --retailer 700107 --caller +94785550013
    python -m loadtest.audiosocket_caller --calls 50 --ramp 10 --csv results.csv

Use VOICE_LIVE_BACKEND=fake on the worker to measure this system without paying for
model calls; use the real backend at low concurrency to measure provider latency.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import statistics
import time
import uuid
from dataclasses import dataclass, field

import httpx
import numpy as np

from telephony import audiosocket
from telephony.audiosocket import FRAME_BYTES, Kind

SILENCE = bytes(FRAME_BYTES)
_t = np.arange(160) / 8000
SPEECH = (np.sin(2 * np.pi * 300 * _t) * 6000).astype("<i2").tobytes()
REPLY_GAP_SECONDS = 1.2  # no audio for this long = the reply has finished playing


@dataclass
class CallResult:
    call_id: str
    ok: bool = False
    error: str = ""
    disposition: str = ""
    duration: float = 0.0
    latencies: list[float] = field(default_factory=list)
    max_gap_ms: float = 0.0
    late_frames: int = 0
    frames_in: int = 0


class Caller:
    def __init__(self, *, host: str, audio_port: int, control: str, caller: str, dialed: str, retailer: str,
                 turns: int, speak_seconds: float = 1.2) -> None:
        self.host, self.audio_port, self.control = host, audio_port, control
        self.caller, self.dialed, self.retailer = caller, dialed, retailer
        self.turns, self.speak_seconds = turns, speak_seconds
        self.result = CallResult(str(uuid.uuid4()))
        self._last_audio = 0.0
        self._audio_started = asyncio.Event()
        self._closed = asyncio.Event()
        self._mark: float | None = None  # when we finished speaking/typing

    async def run(self) -> CallResult:
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(base_url=self.control, timeout=5) as http:
                r = await http.post(f"/calls/{self.result.call_id}/register",
                                    json={"caller_number": self.caller, "dialed_number": self.dialed})
                r.raise_for_status()
                reader, writer = await asyncio.open_connection(self.host, self.audio_port)
                writer.write(audiosocket.encode_uuid(self.result.call_id))
                self._writer = writer
                receive = asyncio.create_task(self._receive(reader))
                talk = asyncio.create_task(self._talk())
                done, _ = await asyncio.wait({receive, talk}, return_when=asyncio.FIRST_COMPLETED, timeout=180)
                for task in (receive, talk):
                    task.cancel()
                await asyncio.gather(receive, talk, return_exceptions=True)
                writer.close()
                await asyncio.sleep(0.3)
                self.result.disposition = (await http.get(f"/calls/{self.result.call_id}/disposition")).text
                self.result.ok = self._closed.is_set() and self.result.disposition == "hangup"
                if not self.result.ok and not self.result.error:
                    self.result.error = f"disposition={self.result.disposition}"
        except Exception as exc:  # noqa: BLE001 - report every failure as a result row
            self.result.error = f"{type(exc).__name__}: {exc}"[:200]
        self.result.duration = time.monotonic() - started
        return self.result

    async def _receive(self, reader) -> None:
        previous = None
        while True:
            frame = await audiosocket.read_frame(reader)
            if frame.kind is Kind.HANGUP:
                self._closed.set()
                return
            if frame.kind is Kind.AUDIO:
                now = time.monotonic()
                self.result.frames_in += 1
                if self._mark is not None:
                    self.result.latencies.append(now - self._mark)
                    self._mark = None
                if previous is not None and now - previous < REPLY_GAP_SECONDS:
                    gap = (now - previous) * 1000
                    self.result.max_gap_ms = max(self.result.max_gap_ms, gap)
                    if gap > 60:
                        self.result.late_frames += 1
                previous = self._last_audio = now
                self._audio_started.set()

    async def _send(self, payload: bytes, seconds: float) -> None:
        next_tick = time.monotonic()
        for _ in range(int(seconds / 0.02)):
            self._writer.write(audiosocket.encode_audio(payload))
            next_tick += 0.02
            await asyncio.sleep(max(0.0, next_tick - time.monotonic()))

    async def _until_reply_played(self) -> None:
        self._audio_started.clear()
        while not self._audio_started.is_set():
            await self._send(SILENCE, 0.2)
        while time.monotonic() - self._last_audio < REPLY_GAP_SECONDS:
            await self._send(SILENCE, 0.2)

    async def _talk(self) -> None:
        await self._until_reply_played()  # opening prompt
        for digit in self.retailer + "#":
            self._writer.write(audiosocket.encode_dtmf(digit))
            await self._send(SILENCE, 0.12)
        self._mark = time.monotonic()
        await self._until_reply_played()
        for _ in range(self.turns):
            await self._send(SPEECH, self.speak_seconds)
            self._mark = time.monotonic()
            await self._until_reply_played()
        await self._closed.wait()


def summarise(results: list[CallResult]) -> dict:
    latencies = sorted(x for r in results for x in r.latencies)
    pct = lambda q: latencies[min(len(latencies) - 1, int(q * len(latencies)))] if latencies else None  # noqa: E731
    return {
        "calls": len(results), "ok": sum(r.ok for r in results),
        "errors": [r.error for r in results if r.error][:5],
        "latency_p50_s": round(pct(0.5), 3) if latencies else None,
        "latency_p95_s": round(pct(0.95), 3) if latencies else None,
        "max_frame_gap_ms": round(max((r.max_gap_ms for r in results), default=0), 1),
        "late_frames": sum(r.late_frames for r in results),
        "frames_in": sum(r.frames_in for r in results),
        "mean_call_s": round(statistics.mean(r.duration for r in results), 1) if results else None,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--audio-port", type=int, default=9092)
    parser.add_argument("--control", default="http://127.0.0.1:8091")
    parser.add_argument("--calls", type=int, default=1)
    parser.add_argument("--ramp", type=float, default=0.0, help="seconds over which to start all calls")
    parser.add_argument("--retailer", default="700107")
    parser.add_argument("--caller", default="+94785550013")
    parser.add_argument("--retailers-json", help="JSON list of [code, caller_number] pairs to spread calls over")
    parser.add_argument("--dialed", default="1717")
    parser.add_argument("--turns", type=int, default=3)
    parser.add_argument("--csv")
    args = parser.parse_args()
    pairs = json.loads(open(args.retailers_json).read()) if args.retailers_json else [[args.retailer, args.caller]]
    callers = [Caller(host=args.host, audio_port=args.audio_port, control=args.control,
                      caller=pairs[i % len(pairs)][1], dialed=args.dialed, retailer=pairs[i % len(pairs)][0],
                      turns=args.turns) for i in range(args.calls)]

    async def start(index: int, caller: Caller):
        await asyncio.sleep(args.ramp * index / max(1, args.calls))
        return await caller.run()

    results = await asyncio.gather(*(start(i, c) for i, c in enumerate(callers)))
    summary = summarise(list(results))
    print(json.dumps(summary, indent=2))
    if args.csv:
        with open(args.csv, "w", newline="") as handle:
            out = csv.writer(handle)
            out.writerow(["call_id", "ok", "disposition", "duration_s", "latencies_s", "max_gap_ms", "late_frames", "error"])
            for r in results:
                out.writerow([r.call_id, r.ok, r.disposition, round(r.duration, 2),
                              " ".join(f"{x:.3f}" for x in r.latencies), round(r.max_gap_ms, 1), r.late_frames, r.error])


if __name__ == "__main__":
    asyncio.run(main())
