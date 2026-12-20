"""PIN/OTP redaction (guardrail 5).

Narrow on purpose: 4-6 digit runs are redacted ONLY when the message mentions pin/otp/passcode,
or when the message is nothing but digits. Card last-4s and amounts in normal sentences are kept.
Runs before the text reaches the LLM or any log; the caller flags every redaction in the trace.
"""
from __future__ import annotations

import re

MASK = "[REDACTED]"

_TRIGGER = re.compile(r"\b(?:m-?pin|upi\s*pin|pin|otp|pass\s*code|passcode)s?\b", re.IGNORECASE)
_DIGITS_ONLY = re.compile(r"^[\s\-.]*\d[\d\s\-.]*$")
_RUN = re.compile(r"(?<!\d)\d{4,6}(?!\d)")
_SPACED_RUN = re.compile(r"(?<!\d)(?:\d[ \-]){3,5}\d(?!\d)")  # "1 2 3 4" / "1-2-3-4"


def redact(text: str) -> tuple[str, dict | None]:
    """Return (redacted_text, flag). flag is None when nothing was redacted."""
    if not text:
        return text, None
    if _TRIGGER.search(text):
        trigger = "secret_keyword"
    elif _DIGITS_ONLY.match(text):
        trigger = "digits_only"
    else:
        return text, None

    count = 0

    def _sub(m: re.Match) -> str:
        nonlocal count
        count += 1
        return MASK

    out = _SPACED_RUN.sub(_sub, text)
    out = _RUN.sub(_sub, out)
    if count == 0:
        return text, None
    return out, {"trigger": trigger, "count": count}
