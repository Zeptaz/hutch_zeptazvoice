"""Asterisk AudioSocket wire protocol.

Each frame is: 1 byte kind, 2 bytes big-endian payload length, payload.
Asterisk's ``AudioSocket()`` dialplan application sends a UUID frame first,
then signed-linear 16-bit mono audio at 8 kHz in 20 ms frames (320 bytes), DTMF
digits as single ASCII characters, and a hangup frame when the call ends.
Asterisk has already decoded the trunk codec (G.711 A-law or mu-law), so this
service never handles G.711 directly.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from enum import IntEnum

TELEPHONE_RATE = 8000
FRAME_MS = 20
FRAME_BYTES = TELEPHONE_RATE * 2 * FRAME_MS // 1000  # 320
MAX_PAYLOAD = 65535


class Kind(IntEnum):
    HANGUP = 0x00
    UUID = 0x01
    DTMF = 0x03
    AUDIO = 0x10
    ERROR = 0xFF


@dataclass(frozen=True, slots=True)
class Frame:
    kind: Kind
    payload: bytes = b""

    @property
    def call_id(self) -> str:
        return str(uuid.UUID(bytes=self.payload))

    @property
    def digit(self) -> str:
        return self.payload.decode("ascii")


class ProtocolError(Exception):
    pass


def encode(kind: Kind, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ProtocolError("payload too large")
    return bytes((int(kind),)) + len(payload).to_bytes(2, "big") + payload


def encode_audio(pcm16_8k: bytes) -> bytes:
    return encode(Kind.AUDIO, pcm16_8k)


def encode_uuid(call_id: str) -> bytes:
    return encode(Kind.UUID, uuid.UUID(call_id).bytes)


def encode_dtmf(digit: str) -> bytes:
    return encode(Kind.DTMF, digit.encode("ascii"))


async def read_frame(reader: asyncio.StreamReader) -> Frame:
    header = await reader.readexactly(3)
    try:
        kind = Kind(header[0])
    except ValueError as exc:
        raise ProtocolError(f"unknown frame kind {header[0]:#x}") from exc
    length = int.from_bytes(header[1:3], "big")
    payload = await reader.readexactly(length) if length else b""
    if kind is Kind.UUID and length != 16:
        raise ProtocolError("UUID frame must carry 16 bytes")
    if kind is Kind.DTMF and (length != 1 or payload not in b"0123456789*#ABCD"):
        raise ProtocolError("DTMF frame must carry one keypad digit")
    if kind is Kind.AUDIO and length % 2:
        raise ProtocolError("audio frame must hold whole 16-bit samples")
    return Frame(kind, payload)
