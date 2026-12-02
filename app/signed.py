"""The steps every signed message of the NVR shares (#684): an HMAC-SHA256 of a message with a shared secret, sent as ``sha256=<hex>``,
and compared in constant time.

Three kinds of message are signed: a webhook the NVR sends and an inbound event it receives (the time and the body, ``stamped_body``), and
the requests and answers of a failover pair (``app.failover``, which signs the method and path too). What each signs, its header names
and how long it is believed are its own, and other systems depend on them; only these steps are shared, so that a correction to one is a
correction to all. ``same`` is the comparison #371 and #681 each had to fix separately.
"""
from __future__ import annotations

import hashlib
import hmac

PREFIX = "sha256="


def mac(secret: str, message: bytes) -> str:
    """The HMAC-SHA256 of ``message`` with ``secret``, as hexadecimal."""
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def stamped_body(timestamp: str, body: bytes) -> bytes:
    """What a webhook and an inbound event sign: ``<timestamp>.<body>``."""
    return timestamp.encode("ascii", errors="replace") + b"." + body


def same(presented: str | None, expected: str) -> bool:
    """Whether a signature a caller sent is the expected one, both as ``sha256=<hex>``. Compared as bytes: comparing text raises on a
    character outside ASCII, and a header can hold one. Anything not of that form is simply not the same."""
    if not presented or not presented.startswith(PREFIX):
        return False
    return hmac.compare_digest(presented.encode("utf-8", "surrogatepass"), expected.encode("ascii"))
