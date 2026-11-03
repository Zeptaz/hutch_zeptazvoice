"""Last-line defence against personal data in logs.

Code paths already log masked numbers (``****1234``) and digit counts, never
digits. This filter catches mistakes: it rewrites every log record so that

* any run of 9 or more digits (a phone number, with or without +94) keeps only
  its last 4 digits;
* a value after ``pin``, ``otp``, ``code`` or ``digits`` (``pin=1234``,
  ``"otp": "123456"``) is replaced with ``[redacted]``.

Install once at process start with :func:`install`.
"""

from __future__ import annotations

import logging
import re

_PHONE = re.compile(r"(?<![\w-])\+?(\d[\d ]{7,}\d)(?![\w-])")
_SECRET = re.compile(r"""(?i)(\b(?:pin|otp|code|digits)\b["']?\s*[:=]\s*["']?)([0-9]{3,8})""")


def redact(text: str) -> str:
    text = _SECRET.sub(lambda m: m.group(1) + "[redacted]", text)

    def mask(match: re.Match) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        return "*" * (len(digits) - 4) + digits[-4:] if len(digits) >= 9 else match.group(0)

    return _PHONE.sub(mask, text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a broken format string must not drop the record
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, ()
        return True


def install() -> None:
    root = logging.getLogger()
    if not any(isinstance(f, RedactingFilter) for f in root.filters):
        root.addFilter(RedactingFilter())
    for handler in root.handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())
