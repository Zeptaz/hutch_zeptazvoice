"""Prometheus metrics for a telephony worker (scraped from GET /metrics).

Labels are bounded (disposition, purpose); no call id, number or digit ever
becomes a label value.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

ACTIVE_CALLS = Gauge("telephony_active_calls", "Phone calls currently connected to this worker")
CALLS = Counter("telephony_calls_total", "Phone calls finished, by disposition", ["disposition"])
CALL_SECONDS = Histogram("telephony_call_duration_seconds", "Phone call duration",
                         buckets=(15, 30, 60, 90, 120, 180, 300, 600))
REPLY_LATENCY = Histogram("telephony_reply_latency_seconds",
                          "Caller stopped (keypad submit or reply request) to first reply audio frame",
                          buckets=(0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 8.0))
UNDERRUNS = Counter("telephony_playout_underruns_total", "20 ms ticks with reply audio due but not yet received")
SILENCE_FILLED = Counter("telephony_silence_filled_total", "20 ms silence frames inserted for PBX audio gaps")
KEYPAD = Counter("telephony_keypad_entries_total", "Keypad entries delivered to Resolve", ["purpose", "outcome"])
SETUP_FAILURES = Counter("telephony_setup_failures_total", "Calls refused before audio started", ["reason"])
