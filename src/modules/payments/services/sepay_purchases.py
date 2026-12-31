# Intentions: from money that reached our bank account to what's been bought. Three steps, each safe to repeat:
#   1. list transfers from SePay's API and keep the ones that are about us (bank_transactions)
#   2. match each to the request it pays, by the code in its message -- or as an admin said, which wins. The amount
#      never decides whose it is: many people pay the same price
#   3. work the purchase out again from ALL its requests and transfers (to_purchase), and overwrite its row
# Two ways in, like Polar's: a webhook (a TRIGGER, not the data), and the catch-up, which needs no webhook at all.
#
# The account gets transfers that have nothing to do with us too. Those are never stored: see _take_in.
# What a person has to look at (a transfer nobody can place, money we don't owe anything for) is emailed to us once,
# as it comes in. Refunds are made by hand, from the bank's app.
# References: services/payment_requests.py (asking for the money), migrations/0017_payment_requests.sql.

import json
import re
from datetime import UTC, datetime, timedelta
from functools import reduce

import pydash
from dateutil.relativedelta import relativedelta

from src.constants import SUPPORT_INBOX_EMAILS
from src.modules.payments.constants import (
    GRACE_DAYS,
    PAYMENT_CODE_LENGTH,
    PAYMENT_CODE_PREFIX,
    PLANS,
    SANDBOX_PROVIDERS,
    SEPAY_PROVIDERS,
    TRANSFER_CATCH_UP_DAYS,
    UNPAID_REQUEST_DAYS,
    Billing,
    Currency,
    PaymentEvent,
    Plan,
    Product,
    Provider,
    ProviderObject,
    SubscriptionStatus,
)
from src.modules.payments.repositories import bank_transactions as bank_transactions_repo
from src.modules.payments.repositories import payment_requests as payment_requests_repo
from src.modules.payments.repositories import subscriptions as subscriptions_repo
from src.modules.payments.services import sepay
from src.modules.payments.services.access import is_running
from src.modules.payments.services.purchases import InvalidSignature, save_purchase
from src.repositories import events as events_repo
from src.utils import redis
from src.utils.email import send_email
from src.utils.logging import log_error

# The lookahead finds overlapping ones too: "BVBV7K2M9QXA" has the real code as its second match.
_CODE_PATTERN = re.compile(rf"(?=({PAYMENT_CODE_PREFIX}[A-Z0-9]{{{PAYMENT_CODE_LENGTH}}}))")
_PERIODS = {"month": relativedelta(months=1), "year": relativedelta(years=1)}
_LOCK_TTL_SECONDS = 60
_LOCK_WAIT_SECONDS = 10


class TransferNotListed(Exception):
    """SePay told us of a transfer its API doesn't list yet."""


class TransferNotUnmatched(Exception):
    """There's no such transfer, or it already has a request."""


class UnknownPaymentRequest(Exception):
    """No request has that code."""


async def handle_webhook(provider: Provider, raw_body: bytes, headers: dict[str, str]) -> dict | None:
    """Take in the transfer a webhook is about. Returns the purchase it paid for; None when it isn't about one of our
    requests (the catch-up looks at those), or it isn't fully paid yet. Raises InvalidSignature, and TransferNotListed
    so that SePay tries again. `headers`: lower-cased names. [I/O]"""
    if not sepay.is_signature_valid(provider, raw_body, headers):
        raise InvalidSignature("webhook signature doesn't match")
    payload = json.loads(raw_body)
    codes = find_codes(f"{payload.get('code') or ''} {payload.get('content') or ''}")
    request = pydash.head(await payment_requests_repo.find_by_codes(provider, codes))
    if request is None or payload.get("transferType") != "in":
        return None
    await events_repo.insert(
        {
            "type": PaymentEvent.WEBHOOK,
            "subject_type": "user",
            "subject_ref": str(request["user_id"]),
            "direct_object_type": "bank_transfer",
            "direct_object_ref": str(payload.get("id") or ""),
            "grouping_type": "project",
            "grouping_ref": str(request["target_id"]),
            "value": {**payload, "provider": provider},
        }
    )
    transfers = await sepay.find_incoming_transfers(provider, search=request["code"])
    purchase_refs = await _take_in(provider, transfers)
    if request["purchase_ref"] not in purchase_refs:
        raise TransferNotListed(f"no transfer listed for {request['code']} yet")
    return await _refresh_purchase(provider, request["purchase_ref"])


async def catch_up_transfers(now: datetime | None = None) -> list[dict]:
    """Take in the last TRANSFER_CATCH_UP_DAYS of transfers, for whatever the webhooks missed. Returns the purchases
    they're about. One that fails is logged and left for the next round. `now`: for tests. [I/O]"""
    since = (now or datetime.now(UTC)) - timedelta(days=TRANSFER_CATCH_UP_DAYS)
    caught_up = [
        [
            await _refresh_quietly(provider, purchase_ref)
            for purchase_ref in await _take_in(provider, await sepay.find_incoming_transfers(provider, since=since))
        ]
        for provider in SEPAY_PROVIDERS
        if sepay.is_configured(provider)
    ]
    return pydash.compact(pydash.flatten(caught_up))


async def assign_transfer(transaction_id: int, code: str, admin_id: int) -> dict | None:
    """An admin says which request an unmatched transfer pays. Returns the purchase, None if it isn't fully paid yet.
    Raises TransferNotUnmatched, UnknownPaymentRequest. [I/O]"""
    transfer = await bank_transactions_repo.get(transaction_id)
    if transfer is None:
        raise TransferNotUnmatched(transaction_id)
    request = pydash.head(await payment_requests_repo.find_by_codes(transfer["provider"], [code.strip().upper()]))
    if request is None:
        raise UnknownPaymentRequest(code)
    if not await bank_transactions_repo.assign(transaction_id, request["id"], admin_id):
        raise TransferNotUnmatched(transaction_id)
    return await _refresh_purchase(Provider(transfer["provider"]), request["purchase_ref"])


def find_codes(text: str) -> list[str]:
    """[Pure] What could be one of our codes in a transfer's message: banks and people add words around it, change its
    case, and put spaces or punctuation in it. Not all of them are: an ordinary word can look like one."""
    return pydash.uniq(_CODE_PATTERN.findall(re.sub(r"[^A-Z0-9]", "", text.upper())))


def to_purchase(requests: list[dict], transfers: list[dict]) -> dict | None:
    """[Pure] A purchase's `subscriptions` row, from all its requests (oldest first) and the transfers that pay them.
    None while none is fully paid. A plan is paid until its periods, in the order they were paid, run out."""
    settled = [
        settlement
        for request in requests
        if (settlement := _to_settlement(request, [item for item in transfers if _is_for(item, request)]))
    ]
    if not settled:
        return None
    paid = sorted(settled, key=lambda settlement: settlement["paid_at"])
    first, latest = requests[0], paid[-1]["request"]
    interval = PLANS[Plan(latest["plan"])]["interval"]
    is_plan = first["product"] == Product.PLAN
    return {
        "provider": first["provider"],
        "provider_object": ProviderObject.SUBSCRIPTION if is_plan else ProviderObject.ORDER,
        "provider_ref": first["purchase_ref"],
        "billing": Billing.RECURRING if is_plan else Billing.LIFETIME,
        **pydash.pick(first, "user_id", "target_type", "target_id", "product"),
        "plan": latest["plan"],
        "product_data": {},
        "status": SubscriptionStatus.ACTIVE,
        # Nothing renews by itself: it's paid until then.
        "renews_at": None,
        "ends_at": reduce(_add_period, paid, None) if is_plan else None,
        "created_at": paid[0]["paid_at"],
        "custom_data": {
            "user_id": first["user_id"],
            "project_id": first["target_id"],
            "product": first["product"],
            "plan": first["plan"],
            "currency": Currency.VND,
            "regular_price": first["regular_amount"],
            "terms_version": first["terms_version"],
        },
        # What the buyer's order shows (subscriptions.get_purchase_terms, find_payments).
        "snapshot": {
            "ordered_at": first["created_at"].isoformat(),
            "currency": Currency.VND,
            "price": latest["amount"],
            "interval": interval,
            "payments": [_to_payment(settlement) for settlement in reversed(paid)],
        },
    }


def _is_for(transfer: dict, request: dict) -> bool:
    """[Pure] Whether a transfer pays a request: the one an admin gave it, else the one whose code it has."""
    if transfer["payment_request_id"]:
        return transfer["payment_request_id"] == request["id"]
    return transfer["code"] == request["code"]


def _to_settlement(request: dict, transfers: list[dict]) -> dict | None:
    """[Pure] When a request got fully paid -- by the transfer that completed its amount -- and with how much:
    {request, paid_at, received}. None if it isn't."""
    in_order = sorted(transfers, key=lambda transfer: transfer["transferred_at"])
    completing = pydash.find(
        range(len(in_order)),
        lambda index: sum(transfer["amount"] for transfer in in_order[: index + 1]) >= request["amount"],
    )
    if completing is None:
        return None
    return {
        "request": request,
        "paid_at": in_order[completing]["transferred_at"].astimezone(UTC),
        "received": sum(transfer["amount"] for transfer in in_order),
    }


def _add_period(paid_until: datetime | None, settlement: dict) -> datetime:
    """[Pure] Until when a plan is paid with one more period: on from where it was paid until, so paying early or in
    the grace period neither loses nor gains days. Paid after that, it starts over from the payment."""
    paid_at = settlement["paid_at"]
    is_continued = paid_until is not None and paid_at < paid_until + timedelta(days=GRACE_DAYS)
    start = paid_until if is_continued and paid_until else paid_at
    return start + _PERIODS[PLANS[Plan(settlement["request"]["plan"])]["interval"]]


def _to_payment(settlement: dict) -> dict:
    """[Pure] A paid request as a payment of the buyer's order (polar.to_payment's shape). The VND price is all there
    is to pay: nothing is added on top of it as tax."""
    return {
        "paid_at": settlement["paid_at"].isoformat(),
        "price": settlement["request"]["amount"],
        "tax": 0,
        "total": settlement["received"],
        "refunded": 0,
    }


async def _take_in(provider: Provider, transfers: list[dict]) -> list[str]:
    """Keep the transfers that are about us, and alert us of the ones a person has to look at. Returns the purchases
    (purchase_ref) the transfers are for, new to us or not. About us: it has a request's code, or it's for exactly what
    an unpaid request still asks (its code got lost, most likely). The rest is private and isn't stored. [I/O]"""
    codes_by_transfer = {transfer["provider_ref"]: _find_transfer_codes(transfer) for transfer in transfers}
    requests = await payment_requests_repo.find_by_codes(
        provider, pydash.uniq(pydash.flatten(list(codes_by_transfer.values())))
    )
    requests_by_code = pydash.key_by(requests, "code")
    unpaid_amounts = await payment_requests_repo.find_unpaid_amounts(
        provider, datetime.now(UTC) - timedelta(days=UNPAID_REQUEST_DAYS)
    )
    matched = [
        {
            **transfer,
            "provider": provider,
            "code": pydash.find(codes_by_transfer[transfer["provider_ref"]], lambda code: code in requests_by_code),
        }
        for transfer in transfers
    ]
    ours = [transfer for transfer in matched if transfer["code"] or transfer["amount"] in unpaid_amounts]
    added = pydash.compact([await bank_transactions_repo.insert_new(transfer) for transfer in ours])
    for transfer in added:
        await _alert_if_odd(transfer, requests_by_code.get(transfer["code"]))
    return pydash.uniq([requests_by_code[transfer["code"]]["purchase_ref"] for transfer in ours if transfer["code"]])


def _find_transfer_codes(transfer: dict) -> list[str]:
    """[Pure] The possible codes of a transfer: the one SePay found, and whatever we find in the message ourselves (for
    a code with a space in it, or if SePay's dashboard isn't set up for our codes)."""
    return find_codes(f"{transfer['raw'].get('code') or ''} {transfer['content']}")


async def _refresh_purchase(provider: Provider, purchase_ref: str) -> dict | None:
    """Work a purchase out again from everything that was asked and paid for it, and save it. One at a time each: two
    at once could end with the one that knew less written last. None while nothing's fully paid. [I/O]"""
    async with redis.lock(f"payments:purchase:{purchase_ref}", _LOCK_TTL_SECONDS, _LOCK_WAIT_SECONDS):
        requests = await payment_requests_repo.find({"provider": provider, "purchase_ref": purchase_ref})
        purchase = to_purchase(requests, await bank_transactions_repo.find_by_requests(provider, requests))
        return await save_purchase(purchase) if purchase else None


async def _refresh_quietly(provider: Provider, purchase_ref: str) -> dict | None:
    try:
        return await _refresh_purchase(provider, purchase_ref)
    except Exception as error:
        log_error(error, "a transfer couldn't be taken in; the next round tries again", {"purchase_ref": purchase_ref})
        return None


async def _alert_if_odd(transfer: dict, request: dict | None) -> None:
    """Email us about a new transfer that needs a person. Real money only. A failed email is only logged: the transfer
    is saved, and the unmatched ones are on the admin page. [I/O]"""
    if transfer["provider"] in SANDBOX_PROVIDERS:
        return
    try:
        problem = await _find_problem(transfer, request)
        if problem:
            await send_email(
                SUPPORT_INBOX_EMAILS,
                f"Bank transfer to look at: {transfer['amount']:,} VND",
                f"{problem}\n\nAmount: {transfer['amount']:,} VND\nMessage: {transfer['content']}\n"
                f"Code: {transfer['code'] or 'none'}\nProject: {request['target_id'] if request else 'unknown'}\n"
                f"Transfer #{transfer['id']}, SePay {transfer['provider_ref']}",
            )
    except Exception as error:
        log_error(error, "couldn't alert about a bank transfer", {"bank_transaction_id": transfer["id"]})


async def _find_problem(transfer: dict, request: dict | None) -> str | None:
    """What's odd about a transfer we just kept, in words, or None. [I/O: reads]"""
    if request is None:
        return (
            "It has no payment code we know, but it's exactly what someone still has to pay. Assign it to their "
            "request from the admin side, if it's theirs."
        )
    transfers = await bank_transactions_repo.find_by_requests(transfer["provider"], [request])
    excess = sum(item["amount"] for item in transfers) - request["amount"]
    if excess > 0:
        return f"Request {request['code']} got {excess:,} VND more than it asked. Refund it by hand."
    if excess < 0:
        return None
    bought = await subscriptions_repo.find(
        {**pydash.pick(request, "target_type", "target_id", "product")}, include_deleted=True
    )
    if any(row["provider_ref"] == request["purchase_ref"] and row["deleted_at"] for row in bought):
        return "It pays for a plan an admin has removed, so it gives nothing. Refund it, or set the plan by hand."
    others = [row for row in bought if row["provider_ref"] != request["purchase_ref"] and not row["deleted_at"]]
    if any(is_running(row, datetime.now(UTC)) for row in others):
        return f"The project already has a running {request['product']}, so this was paid twice. Refund one by hand."
    return None
