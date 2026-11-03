"""Per-process registry of phone calls handled by this telephony worker.

Asterisk registers a call's caller and dialed numbers just before it opens the
AudioSocket, and reads the call's disposition just after it closes. Both
requests reach the same worker as the audio (the dialplan picks one worker per
call), so this registry can be local memory. Entries expire after an hour.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class CallRecord:
    call_id: str
    caller_number: str
    dialed_number: str
    registered_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    ended_at: float | None = None
    disposition: str = "pending"  # pending | hangup | transfer:<queue> | fallback
    reason: str = ""
    binding_id: str | None = None


class CallRegistry:
    TTL_SECONDS = 3600

    def __init__(self) -> None:
        self._calls: dict[str, CallRecord] = {}

    def register(self, call_id: str, caller_number: str, dialed_number: str) -> CallRecord:
        self._expire()
        record = self._calls.get(call_id)
        if record is None:
            record = CallRecord(call_id, caller_number, dialed_number)
            self._calls[call_id] = record
        return record

    def get(self, call_id: str) -> CallRecord | None:
        return self._calls.get(call_id)

    def active(self) -> list[CallRecord]:
        return [r for r in self._calls.values() if r.started_at is not None and r.ended_at is None]

    def _expire(self) -> None:
        cutoff = time.monotonic() - self.TTL_SECONDS
        for call_id in [k for k, r in self._calls.items() if r.registered_at < cutoff]:
            del self._calls[call_id]
