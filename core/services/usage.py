"""Per-call Gemini Live token metering.

Gemini Live attaches ``usage_metadata`` to server messages: prompt and response
token counts, broken down by modality (AUDIO, TEXT). Each model turn reports
the tokens it billed, and the prompt count re-includes the conversation
context, which is why long calls cost more per turn. The meter sums those
reports for the whole call; Voice sends the total to Resolve in the ``usage``
lifecycle event, where it is priced.
"""

from __future__ import annotations

from dataclasses import dataclass, field


def _modality(item) -> str:
    value = getattr(item, "modality", None)
    value = getattr(value, "value", value)
    return str(value or "UNKNOWN").upper().removeprefix("MEDIA_MODALITY_")


@dataclass
class UsageMeter:
    reports: int = 0
    prompt_tokens: int = 0
    response_tokens: int = 0
    cached_tokens: int = 0
    thoughts_tokens: int = 0
    prompt_by_modality: dict[str, int] = field(default_factory=dict)
    response_by_modality: dict[str, int] = field(default_factory=dict)

    def observe(self, message) -> None:
        usage = getattr(message, "usage_metadata", None)
        if usage is None:
            return
        self.reports += 1
        self.prompt_tokens += int(getattr(usage, "prompt_token_count", 0) or 0)
        self.response_tokens += int(getattr(usage, "response_token_count", 0) or 0)
        self.cached_tokens += int(getattr(usage, "cached_content_token_count", 0) or 0)
        self.thoughts_tokens += int(getattr(usage, "thoughts_token_count", 0) or 0)
        for attr, bucket in (("prompt_tokens_details", self.prompt_by_modality),
                             ("response_tokens_details", self.response_by_modality)):
            for item in getattr(usage, attr, None) or []:
                key = _modality(item)
                bucket[key] = bucket.get(key, 0) + int(getattr(item, "token_count", 0) or 0)

    def as_dict(self) -> dict:
        return {"reports": self.reports, "prompt_tokens": self.prompt_tokens, "response_tokens": self.response_tokens,
                "cached_tokens": self.cached_tokens, "thoughts_tokens": self.thoughts_tokens,
                "prompt_by_modality": dict(self.prompt_by_modality),
                "response_by_modality": dict(self.response_by_modality)}
