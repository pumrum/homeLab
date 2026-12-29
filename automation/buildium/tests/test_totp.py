import base64

import pytest

from buildium_portal import totp
from buildium_portal.totp import TotpKeyError, code_at, fresh_code

# RFC 6238's SHA-1 test key, as base32 like a site shows a key
RFC_KEY = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize(("seconds", "code"), [
    (59, "287082"),
    (1111111109, "081804"),  # a leading zero stays
    (1234567890, "005924"),
    (2000000000, "279037"),
])
def test_codes_match_the_rfc_test_vectors(seconds, code):
    # The RFC lists 8 digits; an app shows their last 6
    assert code_at(RFC_KEY, seconds // 30) == code


def test_a_key_can_be_typed_the_way_a_site_shows_it():
    shown = " ".join(RFC_KEY[i:i + 4] for i in range(0, len(RFC_KEY), 4)).lower()
    assert code_at(shown, 1) == code_at(RFC_KEY, 1)


@pytest.mark.parametrize("key", ["not base32!", "", "   "])
def test_a_bad_key_fails_without_showing_it(key):
    with pytest.raises(TotpKeyError) as raised:
        fresh_code(key, clock=lambda: 0, sleep=lambda s: None)
    assert "base32" in str(raised.value) or "empty" in str(raised.value)
    if key.strip():
        assert key not in str(raised.value)


class Clock:
    def __init__(self, now):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def nothing_used(monkeypatch):
    monkeypatch.setattr(totp, "_used", {})


def test_a_code_with_time_left_is_sent_at_once():
    clock = Clock(30 * 100 + 10)
    assert fresh_code(RFC_KEY, clock, clock.sleep) == code_at(RFC_KEY, 100)
    assert clock.slept == []


def test_a_code_about_to_expire_waits_for_the_next():
    clock = Clock(30 * 100 + 27)
    assert fresh_code(RFC_KEY, clock, clock.sleep) == code_at(RFC_KEY, 101)
    assert clock.slept == [pytest.approx(3.1)]


def test_a_code_is_never_sent_twice():
    clock = Clock(30 * 100 + 1)
    first = fresh_code(RFC_KEY, clock, clock.sleep)
    clock.now += 5
    second = fresh_code(RFC_KEY, clock, clock.sleep)
    assert (first, second) == (code_at(RFC_KEY, 100), code_at(RFC_KEY, 101))
    assert clock.slept == [pytest.approx(24.1)]


def test_another_key_in_the_same_step_doesnt_wait():
    clock = Clock(30 * 100 + 1)
    fresh_code(RFC_KEY, clock, clock.sleep)
    fresh_code("JBSWY3DPEHPK3PXP", clock, clock.sleep)
    assert clock.slept == []
