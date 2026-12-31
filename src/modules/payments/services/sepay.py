# Intentions: the SePay client. SePay watches our bank account and tells us what comes in; it knows nothing about what
# we sell, and never holds the money. So all we need from it: the QR that fills in a transfer, checking its webhooks,
# and listing the account's incoming transfers.
#
# How it works (https://developer.sepay.vn/en):
# - API: Bearer token, 3 calls a second. Live and Test mode are separate worlds (own token, own base URL), like Polar's.
# - Webhooks: X-SePay-Signature "sha256=<hex HMAC-SHA256 of '<X-SePay-Timestamp>.<raw body>'>". A webhook's `id` is NOT
#   the API's for the same transfer, which is why transfers are only ever kept from the API.
# - Times have no timezone: they're Vietnam's.
# - It has to be told what our codes look like (Company settings > Payment code structure): prefix PAYMENT_CODE_PREFIX,
#   PAYMENT_CODE_LENGTH letters and digits.
# References: services/sepay_purchases.py (what's made of the transfers).

import hashlib
import hmac
import time
from datetime import datetime
from urllib.parse import urlencode

from src.config import settings
from src.modules.payments.constants import VIETNAM_TIMEZONE, WEBHOOK_TOLERANCE_SECONDS, Provider
from src.utils import http

_API_URLS = {
    Provider.SEPAY: "https://userapi.sepay.vn/v2",
    Provider.SEPAY_SANDBOX: "https://userapi-sandbox.sepay.vn/v2",
}
_QR_URL = "https://vietqr.app/img"
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_PAGE_SIZE = 100


class SepayError(Exception):
    """SePay refused or failed a call, or isn't set up here."""


def is_configured(provider: Provider) -> bool:
    """[Pure-ish] Whether we could tell that a transfer came in. Without that, nobody should be asked to make one."""
    return bool(_get_credentials(provider)["token"])


def to_qr_url(bank_account: dict, amount: int, code: str) -> str:
    """[Pure] The image of a VietQR code that fills in a transfer: to that account (constants.BANK_ACCOUNTS), for that
    amount, with the code as its message."""
    params = {"acc": bank_account["account_number"], "bank": bank_account["bank"], "amount": amount, "des": code}
    return f"{_QR_URL}?{urlencode(params)}"


async def find_incoming_transfers(provider: Provider, *, search: str = "", since: datetime | None = None) -> list[dict]:
    """The transfers into our accounts, oldest first (to_transfer): the ones mentioning `search`, and / or made from
    `since` on. [I/O]"""
    params = {
        "transfer_type": "in",
        "transaction_date_sort": "asc",
        "per_page": _PAGE_SIZE,
        **({"q": search} if search else {}),
        **({"transaction_date_from": since.astimezone(VIETNAM_TIMEZONE).strftime(_TIME_FORMAT)} if since else {}),
    }
    first = await _get_page(provider, params, 1)
    # One page after the other: SePay only takes 3 calls a second.
    others = [await _get_page(provider, params, page) for page in range(2, _get_last_page(first) + 1)]
    return [to_transfer(raw) for response in [first, *others] for raw in response.get("data") or []]


def to_transfer(raw: dict) -> dict:
    """[Pure] SePay's transaction as a `bank_transactions` row -- all but which request it's for."""
    return {
        "provider_ref": raw["id"],
        "amount": int(raw["amount_in"]),
        "content": raw.get("transaction_content") or "",
        "transferred_at": datetime.strptime(raw["transaction_date"], _TIME_FORMAT).replace(tzinfo=VIETNAM_TIMEZONE),
        "raw": raw,
    }


def is_signature_valid(provider: Provider, raw_body: bytes, headers: dict[str, str], now: float | None = None) -> bool:
    """[Pure-ish] Whether a webhook was signed with that SePay's secret (see the top of this file), and isn't older (or
    newer) than WEBHOOK_TOLERANCE_SECONDS. `headers`: lower-cased names. `now`: for tests."""
    secret, timestamp = _get_credentials(provider)["webhook_secret"], headers.get("x-sepay-timestamp", "")
    if not secret or not timestamp.isdecimal():
        return False
    if abs((now if now is not None else time.time()) - int(timestamp)) > WEBHOOK_TOLERANCE_SECONDS:
        return False
    signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={signature}".encode(), headers.get("x-sepay-signature", "").encode())


def _get_credentials(provider: Provider) -> dict:
    if provider == Provider.SEPAY:
        return {"token": settings.sepay_api_token, "webhook_secret": settings.sepay_webhook_secret}
    return {"token": settings.sepay_sandbox_api_token, "webhook_secret": settings.sepay_sandbox_webhook_secret}


def _get_last_page(response: dict) -> int:
    return int(((response.get("meta") or {}).get("pagination") or {}).get("last_page") or 1)


async def _get_page(provider: Provider, params: dict, page: int) -> dict:
    token = _get_credentials(provider)["token"]
    if not token:
        raise SepayError(f"{provider}: no API token configured")
    status, response, _headers = await http.request(
        "GET",
        f"{_API_URLS[provider]}/transactions?{urlencode({**params, 'page': page})}",
        headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
    )
    if not 200 <= status < 300:
        raise SepayError(f"{provider} GET transactions: {status} {response.get('message')}")
    return response
