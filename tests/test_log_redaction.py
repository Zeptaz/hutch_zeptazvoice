import logging

from core.system.log_redaction import RedactingFilter, redact


def test_phone_numbers_keep_only_last_four_digits_and_secrets_are_removed():
    assert redact("caller +94785550013 rang") == "caller *******0013 rang"
    assert redact("from 0771234567") == "from ******4567"
    assert redact('{"otp": "482913", "pin": 1234}') == '{"otp": "[redacted]", "pin": [redacted]}'
    assert redact("digits=700121 code: 99812") == "digits=[redacted] code: [redacted]"
    # UUIDs, timestamps and short numbers are left alone.
    sample = "call=4b1f6f2e-7c55-4a3e-9d3b-2f1f6a0c9e11 at 2026-11-03 frames=1925"
    assert redact(sample) == sample


def test_filter_rewrites_formatted_records():
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "caller %s", ("+94785550013",), None)
    RedactingFilter().filter(record)
    assert record.getMessage() == "caller *******0013"
