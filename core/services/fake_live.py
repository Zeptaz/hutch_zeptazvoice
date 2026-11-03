"""A stand-in for a Gemini Live session, for load tests and end-to-end call tests.

Selected with ``VOICE_LIVE_BACKEND=fake``. It behaves like the provider at the
boundary the call loop uses, so everything else (resampling, pacing, keypad,
Resolve calls, database) runs for real:

* Caller turns: it detects speech in the incoming 16 kHz audio by energy, and
  after ``end_silence_ms`` of silence emits the next scripted utterance as a
  finished input transcription (``VOICE_FAKE_SCRIPT``, a JSON list of strings).
* Tool use, like Gemini in blocking-tool mode: shortly after the transcription
  it calls ``forward_final_turn_to_hutch_resolve`` and waits; when the loop
  returns the tool response (Resolve's result and snapshot) it speaks it.
* Speech: for a tool response or a ``send_client_content`` snapshot request it
  waits a realistic first-audio delay, then streams a quiet 24 kHz tone whose
  length follows the reply's word count, then completes the turn.
* Usage: each spoken turn reports ``usage_metadata`` shaped like Gemini's, sized
  from audio seconds and text length, so metering and pricing can be tested.

It never claims to model quality; it measures this service's own cost per call.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import numpy as np

DEFAULT_SCRIPT = ["what's my wallet balance", "read my last three transactions", "no thanks, that's all"]
AUDIO_TOKENS_PER_SECOND = 25  # Gemini documents ~25 tokens per second of audio
SPEECH_RMS = 500.0


def _usage(prompt_audio: int, prompt_text: int, response_audio: int) -> NS:
    return NS(prompt_token_count=prompt_audio + prompt_text, response_token_count=response_audio,
              cached_content_token_count=0, thoughts_token_count=0,
              prompt_tokens_details=[NS(modality="AUDIO", token_count=prompt_audio),
                                     NS(modality="TEXT", token_count=prompt_text)],
              response_tokens_details=[NS(modality="AUDIO", token_count=response_audio)])


class FakeLiveSession:
    def __init__(self, *, script: list[str] | None = None, end_silence_ms: int = 700,
                 first_audio_ms: tuple[int, int] = (600, 900), seed: int | None = None) -> None:
        self._script = list(script or DEFAULT_SCRIPT)
        self._events: asyncio.Queue = asyncio.Queue()
        self._end_silence = end_silence_ms / 1000
        self._first_audio = first_audio_ms
        self._rng = random.Random(seed)
        self._speech_seconds = 0.0
        self._silence_seconds = 0.0
        self._in_speech = False
        self._heard_audio_seconds = 0.0
        self._context_tokens = 400  # system instruction and tools
        self._speaking: asyncio.Task | None = None
        self._calls = 0
        self.turns_heard = 0
        self.replies_spoken = 0

    # -- what the call loop sends ------------------------------------------------------
    async def send_realtime_input(self, *, audio=None, audio_stream_end=False, activity_start=None, activity_end=None):
        if audio is None:
            return
        samples = np.frombuffer(audio.data, dtype="<i2").astype(np.float32)
        seconds = len(samples) / 16000
        self._heard_audio_seconds += seconds
        loud = bool(len(samples)) and float(np.sqrt(np.mean(samples ** 2))) > SPEECH_RMS
        if loud:
            self._speech_seconds += seconds
            self._silence_seconds = 0.0
            if not self._in_speech and self._speech_seconds >= 0.2:
                self._in_speech = True
                if self._speaking is not None and not self._speaking.done():
                    self._speaking.cancel()  # caller barged in
                    await self._events.put([self._event(interrupted=True)])
        else:
            self._silence_seconds += seconds
            if self._in_speech and self._silence_seconds >= self._end_silence:
                self._in_speech = False
                self._speech_seconds = 0.0
                utterance = self._script.pop(0) if self._script else "no thanks, that's all"
                self.turns_heard += 1
                self._calls += 1
                call = NS(id=f"fake-call-{self._calls}", name="forward_final_turn_to_hutch_resolve", args={})
                await self._events.put([self._event(transcript=utterance, finished=True)])
                asyncio.get_running_loop().call_later(
                    self._rng.uniform(0.15, 0.35), self._events.put_nowait, [self._event(tool_calls=[call])])
            elif not self._in_speech:
                self._speech_seconds = 0.0

    async def send_client_content(self, *, turns, turn_complete=True):
        text_value = " ".join(getattr(part, "text", "") or "" for part in getattr(turns, "parts", []) or [])
        try:
            snapshot = json.loads(text_value[text_value.index("{"):])
            reply = snapshot["latest_resolve_result"]["reply_text"]
        except (ValueError, KeyError, TypeError):
            reply = text_value
        self._context_tokens += len(text_value) // 4
        if self._speaking is not None and not self._speaking.done():
            self._speaking.cancel()
        self._speaking = asyncio.create_task(self._speak(reply))

    async def send_tool_response(self, *, function_responses):
        for response in function_responses:
            payload = getattr(response, "response", None) or {}
            snapshot = payload.get("session_memory_snapshot") or {}
            reply = (snapshot.get("latest_resolve_result") or {}).get("reply_text")
            if reply:
                self._context_tokens += len(json.dumps(snapshot)) // 4
                if self._speaking is not None and not self._speaking.done():
                    self._speaking.cancel()
                self._speaking = asyncio.create_task(self._speak(reply))
            else:
                await self._events.put([self._event(complete=True)])

    # -- what the call loop reads ------------------------------------------------------
    async def receive(self):
        while True:
            batch = await self._events.get()
            for item in batch:
                yield item
                if getattr(item.server_content, "turn_complete", False):
                    return

    # -- internals -------------------------------------------------------------------
    @staticmethod
    def _event(*, transcript=None, finished=None, complete=False, audio=None, interrupted=False, usage=None,
               tool_calls=None):
        transcription = None
        if transcript is not None:
            transcription = NS(text=transcript) if finished is None else NS(text=transcript, finished=finished)
        content = NS(input_transcription=transcription, output_transcription=None, turn_complete=complete,
                     interrupted=interrupted,
                     model_turn=NS(parts=[NS(inline_data=NS(data=audio))]) if audio else None)
        return NS(server_content=None if tool_calls else content,
                  tool_call=NS(function_calls=tool_calls) if tool_calls else None,
                  go_away=None, usage_metadata=usage)

    async def _speak(self, reply: str) -> None:
        await asyncio.sleep(self._rng.uniform(*self._first_audio) / 1000)
        seconds = min(12.0, max(1.0, len(reply.split()) * 0.32))
        t = np.arange(int(24000 * 0.1)) / 24000
        chunk = (np.sin(2 * np.pi * 220 * t) * 1500).astype("<i2").tobytes()
        for _ in range(int(seconds * 10)):
            await self._events.put([self._event(audio=chunk)])
            await asyncio.sleep(0.1)  # Gemini streams roughly in real time
        heard = int(self._heard_audio_seconds * AUDIO_TOKENS_PER_SECOND)
        self._heard_audio_seconds = 0.0
        usage = _usage(heard, self._context_tokens, int(seconds * AUDIO_TOKENS_PER_SECOND))
        self.replies_spoken += 1
        await self._events.put([self._event(complete=True, usage=usage)])


@asynccontextmanager
async def fake_live_session(end_silence_ms: int = 700):
    raw = os.getenv("VOICE_FAKE_SCRIPT", "")
    script = json.loads(raw) if raw else None
    yield FakeLiveSession(script=script, end_silence_ms=end_silence_ms)
