"""Per-call token metering and phone-specific speaking rules."""

from types import SimpleNamespace as NS

from adapters.hutch.adapter import PHONE_SESSION_RULES, SESSION_RULES, session_memory_snapshot
from core.services.usage import UsageMeter


def usage(prompt_audio, prompt_text, response_audio):
    return NS(prompt_token_count=prompt_audio + prompt_text, response_token_count=response_audio,
              cached_content_token_count=0, thoughts_token_count=0,
              prompt_tokens_details=[NS(modality="AUDIO", token_count=prompt_audio),
                                     NS(modality=NS(value="TEXT"), token_count=prompt_text)],
              response_tokens_details=[NS(modality="AUDIO", token_count=response_audio)])


def test_meter_sums_every_turn_by_modality_and_ignores_messages_without_usage():
    meter = UsageMeter()
    meter.observe(NS(usage_metadata=usage(100, 400, 75)))
    meter.observe(NS(usage_metadata=None))
    meter.observe(NS())
    meter.observe(NS(usage_metadata=usage(50, 600, 125)))
    totals = meter.as_dict()
    assert totals["reports"] == 2
    assert totals["prompt_tokens"] == 1150 and totals["response_tokens"] == 200
    assert totals["prompt_by_modality"] == {"AUDIO": 150, "TEXT": 1000}
    assert totals["response_by_modality"] == {"AUDIO": 200}


def test_phone_replies_carry_keypad_rules_and_browser_replies_keep_screen_rules():
    phone = session_memory_snapshot({"reply_text": "Type your ID.", "keypad": {"purpose": "retailer_id"}})
    browser = session_memory_snapshot({"reply_text": "Here is your balance."})
    assert phone["rules"] == PHONE_SESSION_RULES and browser["rules"] == SESSION_RULES
    assert not any("screen" in rule for rule in PHONE_SESSION_RULES)
    assert any("keypad" in rule for rule in PHONE_SESSION_RULES)
