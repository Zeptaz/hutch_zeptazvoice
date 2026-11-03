"""Provider circuit breaker: fail fast during an outage, probe for recovery."""

from core.services.breaker import CircuitBreaker


def make():
    now = [0.0]
    return CircuitBreaker(failure_threshold=3, window_seconds=60, open_seconds=30, clock=lambda: now[0]), now


def test_opens_after_repeated_failures_within_the_window():
    breaker, now = make()
    for _ in range(2):
        breaker.failure()
    assert breaker.allow() and breaker.state == "closed"
    breaker.failure()
    assert breaker.state == "open" and not breaker.allow()


def test_failures_outside_the_window_do_not_count():
    breaker, now = make()
    breaker.failure(); now[0] = 30; breaker.failure(); now[0] = 95; breaker.failure()
    assert breaker.state == "closed"


def test_half_open_lets_one_trial_through_and_its_result_decides():
    breaker, now = make()
    for _ in range(3):
        breaker.failure()
    now[0] = 31
    assert breaker.allow() and not breaker.allow()  # exactly one trial call
    breaker.failure()
    assert breaker.state == "open"
    now[0] = 62
    assert breaker.allow()
    breaker.success()
    assert breaker.state == "closed" and breaker.allow()
