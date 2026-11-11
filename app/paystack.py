"""Paystack: M-Pesa charge, transaction verify, and webhook signature check.

TEST MODE ONLY for now (a JBN Media sk_test_ key). The secret key is sent only in the
Authorization header and is never logged.
"""

import hashlib
import hmac
import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)


def verify_paystack_signature(secret_key: str, body: bytes, header: str | None) -> bool:
    """x-paystack-signature = hex HMAC-SHA512 of the raw request body, keyed with the secret key."""
    if not secret_key or not header:
        return False
    expected = hmac.new(secret_key.encode(), body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, header.strip())


@dataclass
class ChargeResult:
    ok: bool  # the M-Pesa prompt was requested (customer now approves it on their phone)
    status: str | None = None  # Paystack's data.status, e.g. "pay_offline"
    message: str | None = None


@dataclass
class VerifyResult:
    found: bool  # False on network/API trouble or unknown reference
    status: str | None = None  # "success", "failed", "abandoned", "ongoing", "pending", "reversed", ...
    amount: int | None = None  # in subunits (KES cents)
    currency: str | None = None
    not_found: bool = False  # Paystack said this reference doesn't exist


class PaystackClient:
    def __init__(self, secret_key: str, base_url: str = "https://api.paystack.co",
                 transport: httpx.AsyncBaseTransport | None = None):
        if secret_key.startswith("sk_live_"):
            log.error("A LIVE Paystack key was given; this build is test-mode only, so payments are disabled")
            secret_key = ""
        self.configured = bool(secret_key)
        self.http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {secret_key}"},
            timeout=httpx.Timeout(20.0, connect=5.0),
            transport=transport,
        )

    async def charge_mpesa(self, *, amount_kes: int, phone: str, email: str, reference: str) -> ChargeResult:
        """phone is normalised 2547XXXXXXXX; Paystack's docs use +254 format for M-Pesa."""
        if not self.configured:
            log.error("PAYSTACK_SECRET_KEY is not set; cannot charge")
            return ChargeResult(False, message="not configured")
        payload = {
            "email": email,
            "amount": amount_kes * 100,
            "currency": "KES",
            "reference": reference,
            "mobile_money": {"phone": f"+{phone}", "provider": "mpesa"},
        }
        try:
            r = await self.http.post("/charge", json=payload)
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.error("Paystack charge %s failed: %s", reference, type(e).__name__)
            return ChargeResult(False, message="network error")
        data = body.get("data") or {}
        status = data.get("status")
        if r.status_code >= 400 or not body.get("status") or status == "failed":
            log.warning("Paystack charge %s rejected: HTTP %s, %s", reference, r.status_code,
                        data.get("gateway_response") or body.get("message"))
            return ChargeResult(False, status, data.get("gateway_response") or body.get("message"))
        return ChargeResult(True, status, data.get("display_text") or body.get("message"))

    async def verify(self, reference: str) -> VerifyResult:
        if not self.configured:
            return VerifyResult(False)
        try:
            r = await self.http.get(f"/transaction/verify/{reference}")
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.error("Paystack verify %s failed: %s", reference, type(e).__name__)
            return VerifyResult(False)
        if r.status_code in (400, 404) and not body.get("status"):
            return VerifyResult(False, not_found=True)
        if r.status_code >= 400 or not body.get("status"):
            log.warning("Paystack verify %s: HTTP %s %s", reference, r.status_code, body.get("message"))
            return VerifyResult(False)
        data = body.get("data") or {}
        return VerifyResult(True, data.get("status"), data.get("amount"), data.get("currency"))

    async def aclose(self) -> None:
        await self.http.aclose()
