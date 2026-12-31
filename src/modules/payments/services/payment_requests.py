# Intentions: asking someone to pay by bank transfer -- a `payment_requests` row, and what they need to pay it (the QR,
# and the same thing spelled out). Nothing is made at SePay: a QR is only a link with our account, the amount and the
# code in it. First payments and renewals are the same thing, except that a renewal carries on an earlier purchase.
# References: services/sepay_purchases.py (what happens once money comes in).

from datetime import datetime, timedelta

import pydash

from src.dto.projects import Project
from src.dto.users import User
from src.modules.payments.constants import (
    PAYMENT_CODE_CHARSET,
    PAYMENT_CODE_LENGTH,
    PAYMENT_CODE_PREFIX,
    PLANS,
    RENEWAL_WINDOW_DAYS,
    SANDBOX_BANK_ACCOUNT,
    SANDBOX_PROVIDERS,
    Currency,
    Plan,
    Product,
    Provider,
    TargetType,
)
from src.modules.payments.repositories import bank_accounts as bank_accounts_repo
from src.modules.payments.repositories import payment_requests as payment_requests_repo
from src.modules.payments.repositories import subscriptions as subscriptions_repo
from src.modules.payments.services import sepay
from src.modules.payments.services.access import is_in_grace, is_running
from src.utils.common import generate_code


class NoBankAccount(Exception):
    """No admin has added a bank account yet, so there's nowhere to transfer to."""


async def request_plan_payment(
    provider: Provider,
    user: User,
    project: Project,
    plan: Plan,
    terms_version: str | None = None,
    renewed: dict | None = None,
) -> dict:
    """Ask for a plan's (or the design's) VND price, on the active bank account: to_transfer's shape. `renewed`: the
    subscription row it's the next period of. Asking again for the same thing gives the same request while it isn't
    paid, so reopening the payment screen doesn't leave a trail of codes. Raises NoBankAccount, and sepay.SepayError
    where a transfer wouldn't be noticed. [I/O]"""
    if not sepay.is_configured(provider):
        raise sepay.SepayError(f"{provider}: not set up here, so a transfer would go unnoticed")
    account = None if provider in SANDBOX_PROVIDERS else await bank_accounts_repo.get_active()
    if account is None and provider not in SANDBOX_PROVIDERS:
        raise NoBankAccount("no active bank account to ask for the money on")
    asked = {
        "provider": provider,
        "user_id": user["id"],
        "target_type": TargetType.PROJECT,
        "target_id": project["id"],
        "product": PLANS[plan]["product"],
        "plan": plan,
    }
    offer = {
        "amount": PLANS[plan]["prices"][Currency.VND],
        "bank_account_id": account["id"] if account else None,
        "terms_version": terms_version,
    }
    same_purchase = [
        request
        for request in await payment_requests_repo.find(asked)
        if request["received"] < request["amount"]
        and request["purchase_ref"] == (renewed["provider_ref"] if renewed else request["code"])
    ]
    # One that's partly paid is finished as it was, whatever has changed since: the money is already on its code.
    reusable = pydash.find_last(same_purchase, lambda request: request["received"] > 0) or pydash.find_last(
        same_purchase, lambda request: pydash.pick(request, *offer) == offer
    )
    if reusable:
        return to_transfer(reusable, await _get_bank_account(reusable))
    code = f"{PAYMENT_CODE_PREFIX}{generate_code(PAYMENT_CODE_CHARSET, PAYMENT_CODE_LENGTH)}"
    request = await payment_requests_repo.insert(
        {
            **asked,
            **offer,
            "code": code,
            "purchase_ref": renewed["provider_ref"] if renewed else code,
            "regular_amount": pydash.get(PLANS[plan], ["regular_prices", Currency.VND]),
        }
    )
    return to_transfer({**request, "received": 0}, account or SANDBOX_BANK_ACCOUNT)


async def get_transfer(project_id: int, code: str) -> dict | None:
    """One of a project's payment requests as it stands (to_transfer), or None. [I/O: reads]"""
    criteria = {"target_type": TargetType.PROJECT, "target_id": project_id, "code": code}
    request = pydash.head(await payment_requests_repo.find(criteria))
    return to_transfer(request, await _get_bank_account(request)) if request else None


async def find_renewable_plan(provider: Provider, project_id: int, now: datetime) -> dict | None:
    """The project's plan paid by transfer, when its next period can be paid: from RENEWAL_WINDOW_DAYS before it runs
    out until its grace period is over (after that, it's a new purchase). None otherwise. [I/O: reads]"""
    rows = await subscriptions_repo.find(
        {
            "target_type": TargetType.PROJECT,
            "target_id": project_id,
            "product": Product.PLAN,
            "provider": provider,
        }
    )
    return pydash.find_last(
        rows,
        lambda row: (
            is_in_grace(row, now)
            or (is_running(row, now) and row["ends_at"] <= now + timedelta(days=RENEWAL_WINDOW_DAYS))
        ),
    )


def to_transfer(request: dict, account: dict) -> dict:
    """[Pure] What the buyer needs to pay a request (with its `received`) to its bank account, in VND: {code, plan,
    amount, received, remaining (0 once it's paid; what the QR is for), bank, account_number, account_holder, qr_url}."""
    remaining = max(request["amount"] - request["received"], 0)
    return {
        **pydash.pick(request, "code", "plan", "amount", "received"),
        "remaining": remaining,
        "bank": account["bank"],
        "account_number": account["account_number"],
        "account_holder": account["holder"],
        "qr_url": sepay.to_qr_url(account, remaining, request["code"]) if remaining else None,
    }


async def _get_bank_account(request: dict) -> dict:
    """The account a request asked to pay to, whichever is active now. [I/O: reads]"""
    if request["bank_account_id"] is None:
        return SANDBOX_BANK_ACCOUNT
    account = await bank_accounts_repo.get(request["bank_account_id"])
    assert account is not None  # they're never deleted
    return account
