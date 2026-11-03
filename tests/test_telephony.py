"""Phone path: AudioSocket codec, streaming resampler, bridge and worker."""

from __future__ import annotations

import asyncio
import json
import uuid

import numpy as np
import pytest

from adapters.hutch.contracts import TelephonySessionResponse, VoiceTurnResponse
from core.audio.resample import StreamResampler
from telephony import audiosocket
from telephony.audiosocket import FRAME_BYTES, Kind
from telephony.bridge import PhoneCallBridge
from telephony.registry import CallRegistry
from telephony.server import TelephonyWorker

CALL_ID = "4b1f6f2e-7c55-4a3e-9d3b-2f1f6a0c9e11"


class FakeWriter:
    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        if self.closed:
            raise ConnectionError("closed")
        self.data.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def frames(self) -> list[audiosocket.Frame]:
        out, view, i = [], bytes(self.data), 0
        while i < len(view):
            kind, length = Kind(view[i]), int.from_bytes(view[i + 1:i + 3], "big")
            out.append(audiosocket.Frame(kind, view[i + 3:i + 3 + length]))
            i += 3 + length
        return out


class FakeResolve:
    def __init__(self) -> None:
        self.keypad_requests = []
        self.sessions = []

    async def send_keypad(self, request):
        self.keypad_requests.append(request)
        return VoiceTurnResponse(response_id="r-keypad", reply_text="Thanks.", speech_text="Thanks.")

    async def open_telephony_session(self, request):
        self.sessions.append(request)
        opening = VoiceTurnResponse(response_id="r-open", reply_text="Welcome.", speech_text="Welcome.",
                                    keypad={"purpose": "retailer_id", "min_digits": 6, "max_digits": 8})
        return TelephonySessionResponse(binding_id="b-1", conversation_id="c-1", voice_session_id="v-1",
                                        language="en", opening=opening)

    async def close(self):
        return None


def tone(freq: float, rate: int, seconds: float) -> np.ndarray:
    t = np.arange(int(rate * seconds)) / rate
    return (np.sin(2 * np.pi * freq * t) * 12000).astype("<i2")


def feed(*frames: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    for frame in frames:
        reader.feed_data(frame)
    return reader


def make_bridge(reader, writer, resolve=None) -> PhoneCallBridge:
    return PhoneCallBridge(reader=reader, writer=writer, resolve=resolve or FakeResolve(),
                           binding_id="b-1", voice_session_id="v-1", call_id=CALL_ID)


# -- codec -------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_audiosocket_frames_round_trip():
    reader = feed(audiosocket.encode_uuid(CALL_ID), audiosocket.encode_dtmf("7"),
                  audiosocket.encode_audio(b"\x01\x00" * 160), audiosocket.encode(Kind.HANGUP))
    first = await audiosocket.read_frame(reader)
    assert first.kind is Kind.UUID and first.call_id == CALL_ID
    assert (await audiosocket.read_frame(reader)).digit == "7"
    audio = await audiosocket.read_frame(reader)
    assert audio.kind is Kind.AUDIO and len(audio.payload) == FRAME_BYTES
    assert (await audiosocket.read_frame(reader)).kind is Kind.HANGUP


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [b"\x42\x00\x00", b"\x01\x00\x03abc", b"\x03\x00\x01x", b"\x10\x00\x03abc"])
async def test_audiosocket_rejects_malformed_frames(raw):
    with pytest.raises(audiosocket.ProtocolError):
        await audiosocket.read_frame(feed(raw))


# -- resampling ----------------------------------------------------------------------

def test_chunked_resampling_matches_one_shot_without_boundary_clicks():
    signal = tone(440, 8000, 1.0).tobytes()
    chunked = StreamResampler(8000, 16000)
    out = b"".join(chunked.process(signal[i:i + FRAME_BYTES]) for i in range(0, len(signal), FRAME_BYTES))
    out += chunked.flush()
    whole = StreamResampler(8000, 16000)
    reference = whole.process(signal) + whole.flush()
    a = np.frombuffer(out, "<i2").astype(float)
    b = np.frombuffer(reference, "<i2").astype(float)
    n = min(len(a), len(b))
    assert abs(len(a) - 16000) <= 64
    assert np.max(np.abs(a[:n] - b[:n])) <= 2  # identical apart from rounding: no seams at 20 ms joins


def test_downsampling_to_telephone_band_filters_out_aliasing():
    # A 6 kHz tone cannot exist at 8 kHz sampling; naive decimation would fold it to 2 kHz.
    resampler = StreamResampler(24000, 8000)
    out = np.frombuffer(resampler.process(tone(6000, 24000, 1.0).tobytes()) + resampler.flush(), "<i2")
    assert np.sqrt(np.mean(out.astype(float) ** 2)) < 120  # input RMS is ~8500


def test_odd_byte_chunks_are_carried_not_dropped():
    resampler = StreamResampler(8000, 8000)
    assert resampler.process(b"\x01") == b""
    assert resampler.process(b"\x00\x02\x00") == b"\x01\x00\x02\x00"


# -- bridge --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_caller_audio_reaches_the_loop_at_16khz():
    reader = feed(*(audiosocket.encode_audio(tone(300, 8000, 0.02).tobytes()) for _ in range(10)))
    bridge = make_bridge(reader, FakeWriter())
    bridge.start()
    total = 0
    while total < 9 * 640:
        message = await asyncio.wait_for(bridge.receive(), 1)
        total += len(message["bytes"])
    await bridge.stop()


@pytest.mark.asyncio
async def test_keypad_entry_is_silenced_for_the_model_and_sent_to_resolve():
    resolve = FakeResolve()
    reader = asyncio.StreamReader()
    bridge = make_bridge(reader, FakeWriter(), resolve)
    bridge.start()
    await bridge.send_json({"type": "resolve_result", "response_id": "r1", "keypad": {
        "purpose": "otp", "min_digits": 6, "max_digits": 6, "timeout_seconds": 12}})
    assert bridge.keypad_active
    reader.feed_data(audiosocket.encode_audio(tone(300, 8000, 0.02).tobytes()))
    message = await asyncio.wait_for(bridge.receive(), 1)
    assert set(message["bytes"]) == {0}  # caller audio replaced by silence during entry
    reader.feed_data(audiosocket.encode_audio(tone(300, 8000, 0.02).tobytes()))
    for digit in "482913":
        reader.feed_data(audiosocket.encode_dtmf(digit))
    reply = await asyncio.wait_for(bridge.replies.get(), 1)
    assert reply["response_id"] == "r-keypad"
    assert resolve.keypad_requests[0].purpose == "otp"
    assert resolve.keypad_requests[0].digits == "482913"
    assert not bridge.keypad_active
    await bridge.stop()


@pytest.mark.asyncio
async def test_a_keypad_decision_needs_one_press_and_names_the_proposal():
    resolve = FakeResolve()
    reader = asyncio.StreamReader()
    bridge = make_bridge(reader, FakeWriter(), resolve)
    bridge.start()
    await bridge.send_json({"type": "resolve_result", "response_id": "r1", "keypad": {
        "purpose": "decision", "min_digits": 1, "max_digits": 1, "proposal_id": "p-1", "proposal_hash": "h-1"}})
    reader.feed_data(audiosocket.encode_dtmf("1"))
    await asyncio.wait_for(bridge.replies.get(), 1)
    sent = resolve.keypad_requests[0]
    assert (sent.purpose, sent.digits, sent.proposal_id, sent.proposal_hash) == ("decision", "1", "p-1", "h-1")
    await bridge.stop()


@pytest.mark.asyncio
async def test_keypad_timeout_reports_empty_digits_to_resolve():
    resolve = FakeResolve()
    clock = [0.0]
    bridge = PhoneCallBridge(reader=asyncio.StreamReader(), writer=FakeWriter(), resolve=resolve,
                             binding_id="b", voice_session_id="v", call_id=CALL_ID, clock=lambda: clock[0])
    bridge.start()
    await bridge.send_json({"type": "resolve_result", "response_id": "r1", "keypad": {
        "purpose": "retailer_id", "min_digits": 6, "max_digits": 8, "timeout_seconds": 5}})
    clock[0] = 100.0
    await asyncio.wait_for(bridge.replies.get(), 2)
    assert resolve.keypad_requests[0].digits == ""
    await bridge.stop()


@pytest.mark.asyncio
async def test_model_speech_is_paced_in_20ms_telephone_frames_then_acknowledged():
    writer = FakeWriter()
    bridge = make_bridge(asyncio.StreamReader(), writer)
    bridge.start()
    await bridge.send_json({"type": "audio_start", "response_id": "r1"})
    await bridge.send_bytes(tone(500, 24000, 0.2).tobytes())  # 200 ms
    await bridge.send_json({"type": "audio_end", "response_id": "r1"})
    message = await asyncio.wait_for(bridge.receive(), 2)
    while "text" not in message:  # silence keeps the model's input continuous meanwhile
        message = await asyncio.wait_for(bridge.receive(), 2)
    ack = json.loads(message["text"])
    assert ack == {"type": "playback_complete", "response_id": "r1"}
    audio = [f for f in writer.frames() if f.kind is Kind.AUDIO]
    assert all(len(f.payload) == FRAME_BYTES for f in audio)
    assert 9 <= len(audio) <= 11
    await bridge.stop()


@pytest.mark.asyncio
async def test_barge_in_discards_queued_speech():
    writer = FakeWriter()
    bridge = make_bridge(asyncio.StreamReader(), writer)
    await bridge.send_json({"type": "audio_start", "response_id": "r1"})
    await bridge.send_bytes(tone(500, 24000, 2.0).tobytes())
    await bridge.send_json({"type": "interrupted", "response_id": "r1"})
    bridge.start()
    await asyncio.sleep(0.1)
    assert not [f for f in writer.frames() if f.kind is Kind.AUDIO]
    await bridge.stop()


@pytest.mark.asyncio
async def test_resolve_transfer_closes_after_playback_with_queue_disposition():
    writer = FakeWriter()
    bridge = make_bridge(asyncio.StreamReader(), writer)
    bridge.start()
    await bridge.send_json({"type": "resolve_result", "response_id": "r1", "transfer_to": "retail_agents"})
    await bridge.send_json({"type": "audio_start", "response_id": "r1"})
    await bridge.send_bytes(tone(500, 24000, 0.1).tobytes())
    await bridge.send_json({"type": "audio_end", "response_id": "r1"})
    for _ in range(50):
        if writer.closed:
            break
        await asyncio.sleep(0.05)
    assert writer.closed and writer.frames()[-1].kind is Kind.HANGUP
    assert bridge.outcome.disposition == "transfer:retail_agents"
    await bridge.stop()


@pytest.mark.asyncio
async def test_pressing_zero_outside_keypad_entry_asks_for_an_agent():
    reader = asyncio.StreamReader()
    writer = FakeWriter()
    bridge = make_bridge(reader, writer)
    bridge.start()
    reader.feed_data(audiosocket.encode_dtmf("0"))
    for _ in range(40):
        if writer.closed:
            break
        await asyncio.sleep(0.05)
    assert bridge.outcome.disposition == "transfer:retail_agents"
    await bridge.stop()


# -- worker --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_worker_opens_a_resolve_session_and_runs_the_call():
    resolve = FakeResolve()
    registry = CallRegistry()
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs)
        opening = await kwargs["external_replies"].get()
        assert opening["keypad"]["purpose"] == "retailer_id"
        return None

    worker = TelephonyWorker(resolve, registry, call_runner=runner)
    registry.register(CALL_ID, "+94771234567", "1717")
    reader = feed(audiosocket.encode_uuid(CALL_ID))
    writer = FakeWriter()
    await asyncio.wait_for(worker.handle_connection(reader, writer), 5)
    assert resolve.sessions[0].caller_number == "+94771234567"
    assert calls[0]["client_vad"] is False and calls[0]["channel"] == "phone"
    assert registry.get(CALL_ID).disposition == "hangup"


@pytest.mark.asyncio
async def test_worker_refuses_unregistered_audio_streams(monkeypatch):
    monkeypatch.setattr("telephony.server.REGISTRATION_WAIT_SECONDS", 0.1)
    worker = TelephonyWorker(FakeResolve(), CallRegistry(), call_runner=None)
    writer = FakeWriter()
    await worker.handle_connection(feed(audiosocket.encode_uuid(str(uuid.uuid4()))), writer)
    assert writer.closed and writer.frames()[-1].kind is Kind.HANGUP


def test_control_api_issues_call_ids_for_the_pbx_and_refuses_others(monkeypatch):
    from fastapi.testclient import TestClient

    import telephony.server as server

    class StubClient:
        async def close(self):
            return None

    monkeypatch.setattr(server, "HutchResolveClient", lambda: StubClient())
    monkeypatch.setenv("TELEPHONY_AUDIOSOCKET_PORT", "0")
    monkeypatch.setenv("TELEPHONY_CONTROL_ALLOWED_IPS", "10.0.0.0/8")
    with TestClient(server.app, client=("10.1.2.3", 40000)) as client:
        call_id = client.post("/calls", content="caller_number=%2B94785550013&dialed_number=1717",
                              headers={"Content-Type": "application/x-www-form-urlencoded"}).text
        assert str(uuid.UUID(call_id)) == call_id
        assert client.get(f"/calls/{call_id}/disposition").text == "fallback"  # registered, not yet run
        withheld = client.post("/calls", content="caller_number=anonymous&dialed_number=1717",
                               headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert withheld.text == ""
    monkeypatch.setenv("TELEPHONY_CONTROL_ALLOWED_IPS", "10.9.9.9/32")
    with TestClient(server.app, client=("10.1.2.3", 40000)) as client:
        assert client.post("/calls", content="caller_number=0771234567&dialed_number=1717").status_code == 403


@pytest.mark.asyncio
async def test_silent_pbx_gaps_are_filled_so_the_model_sees_a_continuous_stream():
    bridge = make_bridge(asyncio.StreamReader(), FakeWriter())  # PBX sends no audio at all
    bridge.start()
    received = 0
    for _ in range(10):
        message = await asyncio.wait_for(bridge.receive(), 1)
        assert set(message["bytes"]) == {0} and len(message["bytes"]) == 1920  # 60 ms uplink chunks
        received += 1
    assert received == 10 and bridge.silence_filled >= 30
    await bridge.stop()
