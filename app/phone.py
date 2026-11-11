"""Kenyan M-Pesa phone numbers."""

import re

_KE_MOBILE = re.compile(r"^254[17]\d{8}$")


def normalise_mpesa_phone(raw: str | None) -> str | None:
    """Return 2547XXXXXXXX / 2541XXXXXXXX, or None if this isn't a Kenyan mobile number.

    Accepts 0712 345 678, 712345678, +254712345678, 254-712-345678 and the 01XX equivalents.
    """
    if not raw:
        return None
    digits = re.sub(r"[\s\-().]", "", raw.strip())
    if digits.startswith("+"):
        digits = digits[1:]
    if not digits.isdigit():
        return None
    if len(digits) == 10 and digits.startswith("0"):
        digits = "254" + digits[1:]
    elif len(digits) == 9 and digits[0] in "17":
        digits = "254" + digits
    return digits if _KE_MOBILE.match(digits) else None
