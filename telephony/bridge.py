"""Adapt one Asterisk AudioSocket connection to the live call loop's transport.

Inbound: 8 kHz caller audio is resampled to 16 kHz for Gemini. While the caller
is typing on the keypad the audio sent to Gemini is replaced with silence, so a
caller who reads a code aloud never sends it to the cloud. Keypad digits go
straight to Resolve over the signed channel; Resolve's reply is queued for the
loop to speak.

Gaps: a PBX sends nothing while the caller is silent (Local channels, silence
suppression, comfort noise on trunks). The model's end-of-turn detection needs a
continuous stream, so the bridge fills inbound gaps with paced 20 ms silence.

Outbound: 24 kHz model speech is resampled to 8 kHz and paced into Asterisk in
20 ms frames on a monotonic clock. Barge-in flushes queued speech. When a reply
has been fully played the bridge reports ``playback_complete`` to the loop, the
same acknowledgement a browser sends.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from adapters.hutch.client import HutchResolveClient, ResolveClientError
from adapters.hutch.contracts import KeypadInputRequest
from core.audio.resample import StreamResampler

from . import audiosocket, metrics
from .audiosocket import FRAME_BYTES, FRAME_MS, Kind

logger = logging.getLogger("zeptaz.telephony")

GEMINI_INPUT_RATE = 16000
GEMINI_OUTPUT_RATE = 24000
MAX_BUFFERED_SECONDS = 60
DRAIN_TIMEOUT_SECONDS = 15.0
# Playout jitter buffer: hold the first 60 ms of each reply before sending, so bursty
# model audio does not leave 20 ms holes (audible clicks) at the start of speech.
PREBUFFER_FRAMES = 3
# Caller audio is sent to the model in 60 ms chunks (3 telephone frames): a third of
# the messages of 20 ms chunks, still inside Gemini Live's recommended 20-100 ms range.
UPLINK_FRAMES = 3


@dataclass
class KeypadCapture:
    purpose: str
    min_digits: int
    max_digits: int
    timeout_seconds: float
    proposal_id: str | None = None
    proposal_hash: str | None = None
    digits: list[str] = field(default_factory=list)
    deadline: float = 0.0

    def masked(self) -> str:
        return "*" * len(self.digits)


@dataclass
class CallOutcome:
    """What the dialplan does after AudioSocket returns (read via the disposition endpoint)."""

    disposition: str = "hangup"  # hangup | transfer:<queue> | fallback
    reason: str = ""


class PhoneCallBridge:
    def __init__(self, *, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 resolve: HutchResolveClient, binding_id: str, voice_session_id: str,
                 call_id: str, clock=time.monotonic, on_close=None) -> None:
        self._reader, self._writer = reader, writer
        self._resolve = resolve
        self.binding_id, self.voice_session_id, self.call_id = binding_id, voice_session_id, call_id
        self._clock = clock
        self._inbound: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self.replies: asyncio.Queue[dict] = asyncio.Queue(maxsize=8)
        self.outcome = CallOutcome()
        self._up = StreamResampler(audiosocket.TELEPHONE_RATE, GEMINI_INPUT_RATE)
        self._down = StreamResampler(GEMINI_OUTPUT_RATE, audiosocket.TELEPHONE_RATE)
        self._out = bytearray()
        self._out_lock = asyncio.Lock()
        self._playing: str | None = None
        self._ending: str | None = None  # response id whose audio_end arrived; ack when drained
        self._hangup_after_playback = False
        self._capture: KeypadCapture | None = None
        self._keypad_task: asyncio.Task | None = None
        self._closed = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self.underruns = 0
        self.frames_sent = 0
        self.silence_filled = 0
        self._reply_mark: float | None = None
        self._on_close = on_close  # records the disposition before the PBX can ask for it
        self._uplink = bytearray()
        self._prebuffering = False
        self._last_inbound = clock()

    # -- lifecycle -----------------------------------------------------------------
    def start(self) -> None:
        for coro in (self._read_loop(), self._pace_loop(), self._keypad_timer()):
            task = asyncio.create_task(coro)
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    @property
    def keypad_active(self) -> bool:
        return self._capture is not None

    # -- CallTransport -------------------------------------------------------------
    async def receive(self) -> dict[str, Any]:
        return await self._inbound.get()

    async def send_bytes(self, data: bytes) -> None:
        pcm = self._down.process(data)
        async with self._out_lock:
            if len(self._out) + len(pcm) > MAX_BUFFERED_SECONDS * audiosocket.TELEPHONE_RATE * 2:
                logger.warning("Phone output buffer full call=%s; dropping audio", self.call_id)
                return
            self._out.extend(pcm)

    async def send_json(self, data: Any) -> None:
        kind = data.get("type") if isinstance(data, dict) else None
        if kind == "audio_start":
            self._playing, self._ending = data.get("response_id"), None
            self._prebuffering = True
            if self._reply_mark is not None:
                metrics.REPLY_LATENCY.observe(self._clock() - self._reply_mark)
                self._reply_mark = None
        elif kind == "audio_end":
            tail = self._down.flush()
            self._down.reset()
            async with self._out_lock:
                self._out.extend(tail)
            self._ending = data.get("response_id")
        elif kind == "interrupted":
            await self._flush_output()
        elif kind == "resolve_result":
            if self._reply_mark is None:
                self._reply_mark = self._clock()
            self._on_resolve_result(data)
        elif kind == "ended":
            self._hangup_after_playback = True
        elif kind == "error":
            code = data.get("code", "")
            logger.info("Phone call event call=%s code=%s", self.call_id, code)
            if code in {"voice_provider_unavailable", "voice_provider_disconnected", "voice_runtime_error",
                        "speech_unavailable", "resolve_tool_failed"} and self.outcome.disposition == "hangup":
                self.outcome = CallOutcome("fallback", code)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        if self._closed.is_set():
            return
        deadline = self._clock() + DRAIN_TIMEOUT_SECONDS
        while self._out and self._clock() < deadline and not self._reader.at_eof():
            await asyncio.sleep(FRAME_MS / 1000)
        self._closed.set()
        if self._on_close is not None:
            self._on_close(self.outcome)
        try:
            self._writer.write(audiosocket.encode(Kind.HANGUP))
            await self._writer.drain()
        except (ConnectionError, RuntimeError):
            pass
        self._writer.close()
        await self._push({"type": "websocket.disconnect"})

    # -- inbound -------------------------------------------------------------------
    async def _push(self, message: dict) -> None:
        try:
            self._inbound.put_nowait(message)
        except asyncio.QueueFull:
            # The loop is behind; dropping 20 ms of caller audio is better than blocking the socket.
            if "bytes" in message:
                return
            try:
                self._inbound.get_nowait()  # make room for a control message by dropping old audio
            except asyncio.QueueEmpty:
                pass
            self._inbound.put_nowait(message)

    async def _read_loop(self) -> None:
        try:
            while True:
                frame = await audiosocket.read_frame(self._reader)
                if frame.kind is Kind.AUDIO:
                    self._last_inbound = self._clock()
                    pcm16k = self._up.process(frame.payload)
                    if self._capture is not None:
                        pcm16k = bytes(len(pcm16k))  # keypad entry: the model hears silence
                    self._uplink.extend(pcm16k)
                    if len(self._uplink) >= UPLINK_FRAMES * GEMINI_INPUT_RATE * 2 * FRAME_MS // 1000:
                        chunk, self._uplink = bytes(self._uplink), bytearray()
                        await self._push({"bytes": chunk})
                elif frame.kind is Kind.DTMF:
                    await self._on_digit(frame.digit)
                elif frame.kind in (Kind.HANGUP, Kind.ERROR):
                    break
        except (asyncio.IncompleteReadError, ConnectionError, audiosocket.ProtocolError) as exc:
            logger.info("Phone call socket ended call=%s reason=%s", self.call_id, type(exc).__name__)
        finally:
            self._closed.set()
            await self._push({"type": "websocket.disconnect"})

    # -- outbound ------------------------------------------------------------------
    async def _flush_output(self) -> None:
        async with self._out_lock:
            self._out.clear()
        self._down.reset()
        self._playing = self._ending = None

    async def _pace_loop(self) -> None:
        """Send one 20 ms frame per tick on an absolute schedule (no drift accumulation)."""
        interval = FRAME_MS / 1000
        next_tick = self._clock()
        while not self._closed.is_set():
            next_tick += interval
            frame = b""
            async with self._out_lock:
                if self._prebuffering and len(self._out) < PREBUFFER_FRAMES * FRAME_BYTES and not self._ending:
                    pass  # still filling the jitter buffer for this reply
                elif len(self._out) >= FRAME_BYTES:
                    self._prebuffering = False
                    frame = bytes(self._out[:FRAME_BYTES])
                    del self._out[:FRAME_BYTES]
                elif self._out and self._ending:
                    frame = bytes(self._out).ljust(FRAME_BYTES, b"\x00")
                    self._out.clear()
                elif self._playing and not self._ending:
                    self.underruns += 1
                    metrics.UNDERRUNS.inc()
            if frame:
                try:
                    self._writer.write(audiosocket.encode_audio(frame))
                    self.frames_sent += 1
                except (ConnectionError, RuntimeError):
                    return
            elif self._ending and not self._out:
                await self._playback_done()
            if self._clock() - self._last_inbound > 3 * interval:
                # No caller audio for 60 ms: keep the model's input stream continuous.
                self.silence_filled += 1
                metrics.SILENCE_FILLED.inc()
                self._uplink.extend(bytes(GEMINI_INPUT_RATE * 2 * FRAME_MS // 1000))
                if len(self._uplink) >= UPLINK_FRAMES * GEMINI_INPUT_RATE * 2 * FRAME_MS // 1000:
                    chunk, self._uplink = bytes(self._uplink), bytearray()
                    await self._push({"bytes": chunk})
            delay = next_tick - self._clock()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                next_tick = self._clock()  # fell behind (GC pause); resync instead of bursting

    async def _playback_done(self) -> None:
        response_id, self._ending, self._playing = self._ending, None, None
        await self._push({"text": json.dumps({"type": "playback_complete", "response_id": response_id})})
        if self._capture is not None:
            self._capture.deadline = self._clock() + self._capture.timeout_seconds
        if self._hangup_after_playback or self.outcome.disposition.startswith("transfer:"):
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.close()))

    # -- Resolve directives ------------------------------------------------------------
    def _on_resolve_result(self, data: dict) -> None:
        transfer = data.get("transfer_to")
        if transfer:
            self.outcome = CallOutcome(f"transfer:{transfer}", "resolve_requested")
        keypad = data.get("keypad")
        if keypad:
            self._capture = KeypadCapture(
                purpose=keypad["purpose"], min_digits=keypad["min_digits"], max_digits=keypad["max_digits"],
                timeout_seconds=float(keypad.get("timeout_seconds", 12)),
                proposal_id=keypad.get("proposal_id"), proposal_hash=keypad.get("proposal_hash"),
                # The timer starts once the prompt has been played (see _playback_done).
                deadline=self._clock() + 60.0)
            logger.info("Keypad capture armed call=%s purpose=%s", self.call_id, keypad["purpose"])
        else:
            self._capture = None

    async def _on_digit(self, digit: str) -> None:
        capture = self._capture
        if capture is None:
            if digit == "0":
                logger.info("Caller pressed 0 for an agent call=%s", self.call_id)
                self.outcome = CallOutcome("transfer:retail_agents", "caller_requested")
                await self.close()
            return
        if digit == "*":
            capture.digits.clear()
            return
        if digit == "#":
            if len(capture.digits) >= capture.min_digits:
                await self._submit(capture)
            return
        if not digit.isdigit():
            return
        capture.digits.append(digit)
        capture.deadline = self._clock() + capture.timeout_seconds
        if capture.purpose == "decision" or len(capture.digits) >= capture.max_digits:
            await self._submit(capture)

    async def _keypad_timer(self) -> None:
        while not self._closed.is_set():
            capture = self._capture
            if capture is not None and self._clock() >= capture.deadline and self._keypad_task is None:
                await self._submit(capture, timed_out=True)
            await asyncio.sleep(0.25)

    async def _submit(self, capture: KeypadCapture, *, timed_out: bool = False) -> None:
        if self._keypad_task is not None:
            return
        self._capture = None
        digits = "" if timed_out else "".join(capture.digits)
        logger.info("Keypad entry submitted call=%s purpose=%s digits=%s timed_out=%s",
                    self.call_id, capture.purpose, "*" * len(digits), timed_out)
        request = KeypadInputRequest(
            binding_id=self.binding_id, voice_session_id=self.voice_session_id, event_id=str(uuid4()),
            purpose=capture.purpose, digits=digits,
            proposal_id=capture.proposal_id, proposal_hash=capture.proposal_hash)
        capture.digits.clear()
        self._reply_mark = self._clock()
        self._keypad_task = asyncio.create_task(self._deliver_keypad(request))

    async def _deliver_keypad(self, request: KeypadInputRequest) -> None:
        try:
            response = await self._resolve.send_keypad(request)
        except ResolveClientError as exc:
            metrics.KEYPAD.labels(request.purpose, "failed").inc()
            logger.warning("Keypad delivery failed call=%s code=%s", self.call_id, exc.code)
            self.outcome = CallOutcome("transfer:retail_agents", "keypad_delivery_failed")
            await self.close()
            return
        finally:
            self._keypad_task = None
        metrics.KEYPAD.labels(request.purpose, "timeout" if not request.digits else "delivered").inc()
        await self.replies.put(response.model_dump())
