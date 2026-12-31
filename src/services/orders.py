# Intentions: a user's orders -- everything they've bought from us, with what they agreed to when they bought it. The
# e-commerce law (122/2025/QH15, article 12.3) wants that to stay readable from the buyer's account: what it is, the
# price, tax, promotion and payment method (how it's delivered is the FE's text, by product).
# One order per purchase (a `subscriptions` row), with its payments under it: one for the design, one per period for a
# plan or a domain. A plan an admin set by hand was never ordered, so it isn't one.
# References: modules/payments/services/purchases (where the rows are saved).

import asyncio
from datetime import UTC, datetime

from src.dto.users import User
from src.modules import payments
from src.repositories import projects as projects_repo
from src.utils.logging import log_error


async def get_orders(user: User) -> list[dict]:
    """The user's orders, newest first (see to_order). Ones for a deleted project, or that an admin took away, are
    still there: they were bought all the same. [I/O: reads, and Polar's for recurring ones]"""
    rows = await payments.find_subscriptions({"user_id": user["id"]}, include_deleted=True)
    bought = [row for row in rows if row["provider"] != payments.Provider.ADMIN]
    projects = {
        project["id"]: project for project in await projects_repo.find_names([row["target_id"] for row in bought])
    }
    payment_lists = await asyncio.gather(*[_find_payments_quietly(row) for row in bought])
    orders = [
        to_order(row, projects.get(row["target_id"]), order_payments)
        for row, order_payments in zip(bought, payment_lists, strict=True)
    ]
    return sorted(orders, key=lambda order: order["ordered_at"], reverse=True)


async def _find_payments_quietly(row: dict) -> list[dict] | None:
    """The order's payments; None when Polar can't be asked right now (the rest of the order still shows)."""
    try:
        return await payments.find_payments(row)
    except Exception as error:
        log_error(error, "an order's payments couldn't be read", {"subscription_id": row["id"]})
        return None


def to_order(row: dict, project: dict | None, order_payments: list[dict] | None) -> dict:
    """[Pure] A purchase as its buyer sees it. Amounts are in whole units of `currency`.
    - price: before tax; per `interval` (month / year) when it renews, else once
    - regular_price: the price outside the sale it was bought in, or None (none, or bought before we kept it)
    - trial_ends_at: until when a domain's free first year runs
    - terms_version: the Terms the buyer agreed to (None before we kept it)
    - payments: [{paid_at, price, tax, total, refunded}], newest first; None when they couldn't be read"""
    terms, recorded = payments.get_purchase_terms(row), row["custom_data"] or {}
    # A plan changed since (monthly -> yearly) isn't the one the recorded price was for.
    is_as_ordered = recorded.get("plan") == row["plan"]
    return {
        "id": row["id"],
        "number": row["provider_ref"],
        "product": row["product"],
        "plan": row["plan"],
        "domain": (row["product_data"] or {}).get("domain"),
        "project_id": row["target_id"],
        "project_name": project["name"] if project else None,
        "is_project_open": bool(project and project["is_open"]),
        "ordered_at": terms["ordered_at"] or row["created_at"].isoformat(),
        "status": _to_status(row),
        "currency": terms["currency"] or payments.Currency.USD,
        "price": terms["price"],
        "regular_price": recorded.get("regular_price") if is_as_ordered else None,
        "interval": terms["interval"],
        "renews_at": None if row["deleted_at"] else row["renews_at"],
        "ends_at": row["ends_at"],
        "trial_ends_at": row["trial_ends_at"],
        "terms_version": recorded.get("terms_version"),
        "payments": order_payments,
    }


def _to_status(row: dict) -> str:
    """[Pure-ish] Where an order stands now. Over, whatever its row says: one an admin took away, and one paid by
    transfer that has run out (nobody writes that down, see payments.is_running)."""
    has_run_out = row["provider"] in payments.SEPAY_PROVIDERS and not payments.is_running(row, datetime.now(UTC))
    return payments.SubscriptionStatus.ENDED if row["deleted_at"] or has_run_out else row["status"]
