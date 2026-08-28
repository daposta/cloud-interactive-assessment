"""MSISDN normalisation.

Agents type phone numbers in every local shape: 0803..., 234803..., +234803...,
with spaces or dashes. They all mean the same phone. Normalising at the edge
means the idempotency fingerprint, the operator call and the audit trail all
agree on one representation, so "0803 123 4567" and "+2348031234567" cannot
become two different vends.
"""

from __future__ import annotations

import re

from src.core.errors import ValidationError

_NON_DIGIT = re.compile(r"[^0-9+]")
_NG_COUNTRY_CODE = "234"
_NG_NATIONAL_LENGTH = 10  # digits after the leading 0 or country code


def normalise_msisdn(raw: str) -> str:
    """Return the E.164 digits (no '+') for a Nigerian mobile number."""
    if not raw or not raw.strip():
        raise ValidationError("msisdn is required")

    cleaned = _NON_DIGIT.sub("", raw.strip()).lstrip("+")

    if cleaned.startswith(_NG_COUNTRY_CODE):
        national = cleaned[len(_NG_COUNTRY_CODE) :]
    elif cleaned.startswith("0"):
        national = cleaned[1:]
    else:
        national = cleaned

    if len(national) != _NG_NATIONAL_LENGTH or not national.isdigit():
        raise ValidationError(f"msisdn {raw!r} is not a valid Nigerian mobile number", msisdn=raw)
    if national[0] not in "789":
        raise ValidationError(f"msisdn {raw!r} does not look like a mobile number", msisdn=raw)

    return f"{_NG_COUNTRY_CODE}{national}"
