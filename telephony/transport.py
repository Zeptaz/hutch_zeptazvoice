"""The transport contract the live call loop speaks.

``app._run_hutch_live_session`` only needs these four coroutines. The browser
WebSocket (Starlette ``WebSocket``) satisfies it natively; the phone path
(``telephony.bridge.PhoneCallBridge``) adapts an Asterisk AudioSocket
connection to it. The loop never knows which one it is talking to.

Messages from ``receive()`` follow the ASGI WebSocket shape:
``{"bytes": pcm16_16k}`` for caller audio, ``{"text": json}`` for a control
message, or ``{"type": "websocket.disconnect"}`` when the caller hangs up.
Outbound ``send_bytes`` carries 24 kHz PCM16 model speech; ``send_json``
carries the event protocol (``audio_start``, ``audio_end``, ``interrupted``,
``resolve_result``, ``ended``, ...).
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class CallTransport(Protocol):
    async def receive(self) -> dict[str, Any]: ...

    async def send_json(self, data: Any) -> None: ...

    async def send_bytes(self, data: bytes) -> None: ...

    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...
