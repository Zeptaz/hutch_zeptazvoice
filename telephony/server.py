"""Telephony worker: AudioSocket listener plus the small control API Asterisk calls.

Run one worker per CPU core, each on its own ports::

    TELEPHONY_AUDIOSOCKET_PORT=9092 uvicorn telephony.server:app --port 8091

The dialplan registers a call (POST /calls/{id}/register), runs
``AudioSocket(${CALL_ID},worker:9092)``, then reads GET /calls/{id}/disposition
to decide between hanging up and queueing the caller for a human agent.
The control API is for the PBX only: bind it to the private network and list
the PBX address in TELEPHONY_CONTROL_ALLOWED_IPS.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from core.system.log_redaction import install as install_log_redaction
from pydantic import BaseModel, Field

from adapters.hutch.client import HutchResolveClient, ResolveClientError
from adapters.hutch.contracts import TelephonySessionRequest

from . import audiosocket, metrics
from .audiosocket import Kind
from .bridge import CallOutcome, PhoneCallBridge
from .registry import CallRegistry

logger = logging.getLogger("zeptaz.telephony")

REGISTRATION_WAIT_SECONDS = 2.0


def _allowed_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.getenv("TELEPHONY_CONTROL_ALLOWED_IPS", "127.0.0.1/32,::1/128")
    return [ipaddress.ip_network(part.strip(), strict=False) for part in raw.split(",") if part.strip()]


class Registration(BaseModel):
    caller_number: str = Field(min_length=3, max_length=20, pattern=r"^\+?[0-9]+$")
    dialed_number: str = Field(min_length=1, max_length=20, pattern=r"^\+?[0-9*#]+$")


class TelephonyWorker:
    def __init__(self, resolve: HutchResolveClient, registry: CallRegistry | None = None,
                 call_runner=None) -> None:
        self.resolve = resolve
        self.registry = registry or CallRegistry()
        self._call_runner = call_runner  # injected in tests and the load harness; defaults to app.run_call
        self.bridges: dict[str, PhoneCallBridge] = {}

    async def handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        call_id = None
        try:
            first = await asyncio.wait_for(audiosocket.read_frame(reader), timeout=5)
            if first.kind is not Kind.UUID:
                raise audiosocket.ProtocolError("first frame must be the call UUID")
            call_id = first.call_id
            await self._run(call_id, reader, writer)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, audiosocket.ProtocolError, ValueError) as exc:
            logger.warning("Rejected AudioSocket connection call=%s reason=%s", call_id, type(exc).__name__)
            writer.close()

    async def _wait_for_registration(self, call_id: str):
        deadline = time.monotonic() + REGISTRATION_WAIT_SECONDS
        while time.monotonic() < deadline:
            record = self.registry.get(call_id)
            if record is not None:
                return record
            await asyncio.sleep(0.05)
        return None

    async def _run(self, call_id: str, reader, writer) -> None:
        record = await self._wait_for_registration(call_id)
        if record is None:
            # An unregistered audio stream is refused; the dialplan's fallback routes the caller.
            metrics.SETUP_FAILURES.labels("unregistered").inc()
            logger.warning("AudioSocket call was not registered call=%s", call_id)
            writer.write(audiosocket.encode(Kind.HANGUP))
            writer.close()
            return
        record.started_at = time.monotonic()
        try:
            session = await self.resolve.open_telephony_session(TelephonySessionRequest(
                event_id=str(uuid.uuid4()), call_id=call_id,
                caller_number=record.caller_number, dialed_number=record.dialed_number))
        except ResolveClientError as exc:
            metrics.SETUP_FAILURES.labels("resolve_refused").inc()
            logger.warning("Resolve refused phone session call=%s code=%s", call_id, exc.code)
            record.disposition, record.reason, record.ended_at = "fallback", exc.code, time.monotonic()
            writer.write(audiosocket.encode(Kind.HANGUP))
            writer.close()
            return
        record.binding_id = session.binding_id
        def record_outcome(outcome: CallOutcome) -> None:
            if record.disposition == "pending":
                record.disposition, record.reason = outcome.disposition, outcome.reason

        bridge = PhoneCallBridge(reader=reader, writer=writer, resolve=self.resolve,
                                 binding_id=session.binding_id, voice_session_id=session.voice_session_id,
                                 call_id=call_id, on_close=record_outcome)
        self.bridges[call_id] = bridge
        metrics.ACTIVE_CALLS.inc()
        bridge.start()
        # Resolve's opening line (with any keypad request) is spoken as the first reply.
        await bridge.replies.put(session.opening.model_dump())
        outcome = CallOutcome()
        try:
            runner = self._call_runner
            if runner is None:
                from app import run_call as runner
            error = await runner(
                transport=bridge, binding_id=session.binding_id, session_id=session.voice_session_id,
                protocol_version=4, client_vad=False, greeting_text=None,
                input_rate=audiosocket.TELEPHONE_RATE, output_rate=audiosocket.TELEPHONE_RATE,
                channel="phone", external_replies=bridge.replies, resolve=self.resolve)
            outcome = bridge.outcome
            if error and outcome.disposition == "hangup":
                outcome = CallOutcome("fallback", error)
        finally:
            await bridge.close()
            await bridge.stop()
            self.bridges.pop(call_id, None)
            if record.disposition == "pending" or (outcome.disposition == "fallback" and record.disposition == "hangup"):
                record.disposition, record.reason = outcome.disposition, outcome.reason
            record.ended_at = time.monotonic()
            metrics.ACTIVE_CALLS.dec()
            metrics.CALLS.labels(record.disposition.split(":")[0]).inc()
            metrics.CALL_SECONDS.observe(record.ended_at - (record.started_at or record.ended_at))
            logger.info("Phone call ended call=%s disposition=%s underruns=%s frames=%s",
                        call_id, outcome.disposition, bridge.underruns, bridge.frames_sent)


@asynccontextmanager
async def lifespan(app: FastAPI):
    install_log_redaction()
    worker = TelephonyWorker(HutchResolveClient())
    host = os.getenv("TELEPHONY_AUDIOSOCKET_HOST", "0.0.0.0")
    port = int(os.getenv("TELEPHONY_AUDIOSOCKET_PORT", "9092"))
    server = await asyncio.start_server(worker.handle_connection, host, port)
    app.state.worker = worker
    app.state.allowed = _allowed_networks()
    logger.info("AudioSocket listening on %s:%s", host, port)
    try:
        yield
    finally:
        server.close()
        await server.wait_closed()
        await worker.resolve.close()


app = FastAPI(title="Zeptaz Voice telephony worker", lifespan=lifespan)


def _require_pbx(request: Request) -> None:
    try:
        client = ipaddress.ip_address(request.client.host if request.client else "")
    except ValueError:
        raise HTTPException(status_code=403, detail="control API is restricted to the PBX") from None
    if not any(client in network for network in request.app.state.allowed):
        raise HTTPException(status_code=403, detail="control API is restricted to the PBX")


@app.get("/metrics")
async def prometheus_metrics(request: Request):
    _require_pbx(request)  # same private allowlist as the PBX control API (add the Prometheus host)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/healthz")
async def healthz(request: Request):
    worker: TelephonyWorker = request.app.state.worker
    return {"status": "ok", "active_calls": len(worker.registry.active())}


@app.post("/calls/{call_id}/register")
async def register_call(call_id: str, body: Registration, request: Request):
    _require_pbx(request)
    try:
        call_id = str(uuid.UUID(call_id))
    except ValueError:
        raise HTTPException(status_code=422, detail="call id must be a UUID") from None
    request.app.state.worker.registry.register(call_id, body.caller_number, body.dialed_number)
    return {"registered": call_id}


@app.post("/calls", response_class=PlainTextResponse)
async def start_call(request: Request):
    """For Asterisk's CURL(): form body ``caller_number=..&dialed_number=..`` -> plain-text call UUID.

    Returns an empty body for a withheld or malformed caller number; the dialplan
    then routes the caller straight to an agent.
    """
    _require_pbx(request)
    form = parse_qs((await request.body())[:1024].decode("ascii", "replace"))
    try:
        body = Registration(caller_number=(form.get("caller_number") or [""])[0].strip(),
                            dialed_number=(form.get("dialed_number") or [""])[0].strip())
    except ValueError:
        return ""
    call_id = str(uuid.uuid4())
    request.app.state.worker.registry.register(call_id, body.caller_number, body.dialed_number)
    return call_id


@app.get("/calls/{call_id}/disposition", response_class=PlainTextResponse)
async def call_disposition(call_id: str, request: Request):
    """Plain text for Asterisk's CURL(): ``hangup``, ``fallback`` or ``transfer:<queue>``."""
    _require_pbx(request)
    record = request.app.state.worker.registry.get(call_id)
    # The PBX asks the moment the audio leg ends; give a finishing call up to 2 s.
    deadline = time.monotonic() + 2.0
    while record is not None and record.disposition == "pending" and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    if record is None or record.disposition == "pending":
        return "fallback"
    return record.disposition
