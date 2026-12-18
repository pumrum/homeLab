"""Authenticator-app codes (TOTP, RFC 6238): the same 6 digits a phone shows for the same key.

The key is the base32 text the site shows when two-factor authentication is set up, behind the
QR code. A code is never logged, and the key is masked like a password.
"""

import base64
import binascii
import hashlib
import hmac
import struct
import time
from collections.abc import Callable

STEP_S = 30
DIGITS = 6
# A code with less time left than this might expire before the site checks it, so wait for
# the next one
MIN_LEFT_S = 5


class TotpKeyError(ValueError):
    """The stored key isn't base32 text. The message never holds the key."""


def _key_bytes(key: str) -> bytes:
    text = "".join(key.split()).upper().rstrip("=")
    try:
        return base64.b32decode(text + "=" * (-len(text) % 8))
    except (binascii.Error, ValueError):
        raise TotpKeyError("the stored TOTP key isn't base32 text") from None


def code_at(key: str, counter: int, digits: int = DIGITS) -> str:
    """The code for one 30-second step, counted from 1970."""
    digest = hmac.new(_key_bytes(key), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**digits).zfill(digits)


def check_key(key: str) -> None:
    """Raise TotpKeyError now, rather than at the code page, if the key can't make codes."""
    if not _key_bytes(key):
        raise TotpKeyError("the stored TOTP key is empty")


_used: dict[str, int] = {}  # each key's last step used, by a hash of the key


def fresh_code(key: str, clock: Callable[[], float] = time.time,
               sleep: Callable[[float], None] = time.sleep) -> str:
    """A code with at least MIN_LEFT_S left, and never one this process already sent.

    Sites refuse a code used once, which a second sign-in with the same key within 30
    seconds would do. Either way this waits for the next step: at most 30 seconds.
    """
    check_key(key)
    tag = hashlib.sha256(key.encode()).hexdigest()
    now = clock()
    counter, into = divmod(now, STEP_S)
    if STEP_S - into < MIN_LEFT_S or _used.get(tag) == int(counter):
        sleep(STEP_S - into + 0.1)
        counter = int(clock() // STEP_S)
    _used[tag] = int(counter)
    return code_at(key, int(counter))
