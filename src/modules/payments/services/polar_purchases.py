# Intentions: our copy of what's been bought at Polar, kept in step with it. Polar is the source of truth: a purchase is
# always (re)read from Polar and our row overwritten with what it says now -- never patched from a webhook's payload --
# so reading late, twice or out of order can't leave a stale row.
# Two ways in, both through refresh_subscription / refresh_order:
# - handle_webhook, as Polar tells us something changed (the fast path). A webhook is a TRIGGER, not the data: its raw
#   payload is appended to `events` (payment.webhook, the history), then the object it's about is read fresh. One about
#   something that isn't ours (no metadata of ours, another deployment's) is recorded and nothing else happens.
# - catch_up_purchases, every PURCHASE_CATCH_UP_SECONDS, for whatever the webhooks missed: Polar retries a failed
#   delivery for a while, but an endpoint it's disabled (or a long outage) loses events for good. It re-reads
#   running purchases we haven't heard about in a while, and looks for paid checkouts that never got a row.
# Both kinds of Polar object land in `subscriptions`: a Polar subscription as a recurring row, an order as a lifetime
# one -- but only an order for the one-time purchase. Polar also makes orders for a subscription's payments (its first
# one, renewals, plan changes); those just refresh their subscription's row.
# Whose a purchase is comes from the metadata our checkout attached, which Polar copies onto the object. Without it
# (bought some other way, e.g. a checkout link from the dashboard), or opened by another deployment of ours (its
# `origin` -- one Polar sandbox can feed prod and dev boxes), there's nothing for us to keep.
# References: migrations/0011_subscriptions.sql (the table), services/polar.py (the objects' shapes),
# services/purchases.py (saving the row, the same for every provider).

import json
from datetime import UTC, datetime, timedelta

import pydash

from src.modules.payments.constants import (
    CHECKOUT_CATCH_UP_DAYS,
    POLAR_PROVIDERS,
    PURCHASE_STALE_SECONDS,
    RUNNING_STATUSES,
    Billing,
    PaymentEvent,
    Product,
    Provider,
    ProviderObject,
    SubscriptionStatus,
    TargetType,
)
from src.modules.payments.repositories import subscriptions as subscriptions_repo
from src.modules.payments.services import catalog, polar
from src.modules.payments.services.checkouts import get_origin
from src.modules.payments.services.purchases import InvalidSignature, save_purchase
from src.repositories import events as events_repo
from src.utils.logging import log_error

# What still needs Polar's word now and then: running ones (a cancelled one runs until its ends_at), and orders not
# paid yet.
_UNSETTLED_STATUSES = [*RUNNING_STATUSES, SubscriptionStatus.CANCELLED, SubscriptionStatus.PENDING]


async def handle_webhook(provider: Provider, raw_body: bytes, headers: dict[str, str]) -> dict | None:
    """Record a webhook from that Polar and bring the row it's about up to date. `headers`: lower-cased names. Returns
    that row, or None when it's about nothing we keep. Raises InvalidSignature."""
    if not polar.is_signature_valid(provider, raw_body, headers):
        raise InvalidSignature("webhook signature doesn't match")
    payload = json.loads(raw_body)
    event_type, data = payload.get("type") or "", payload.get("data") or {}
    metadata = data.get("metadata") or {}
    await events_repo.insert(
        {
            "type": PaymentEvent.WEBHOOK,
            "subject_type": "user",
            "subject_ref": str(metadata.get("user_id") or ""),
            "direct_object_type": event_type.partition(".")[0],  # subscription | order | refund | checkout | ...
            "direct_object_ref": str(data.get("id") or ""),
            "grouping_type": "project",
            "grouping_ref": str(metadata.get("project_id") or ""),
            "value": {**payload, "provider": provider, "webhook_id": headers.get("webhook-id")},
        }
    )
    try:
        if event_type.startswith("subscription."):
            return await refresh_subscription(provider, data["id"])
        if event_type.startswith("order."):
            return await refresh_order(provider, data["id"])
        if event_type.startswith("refund."):
            return await refresh_order(provider, data["order_id"])
    except polar.ProviderError as error:
        # Intentions: an object that Polar itself doesn't know (404) never will, so there's nothing to keep -- answering
        # with an error would only make Polar retry it, and enough failures in a row disable the whole endpoint.
        if error.status != 404:
            raise
    return None


async def refresh_subscription(provider: Provider, subscription_ref: str) -> dict | None:
    """Read a Polar subscription and upsert our recurring row from it. None when it isn't ours. [I/O]"""
    fresh = await polar.get_subscription(provider, subscription_ref)
    owner = fresh.get("metadata") or {}
    if not _is_ours(owner):
        return None
    item = catalog.describe_product(provider, fresh.get("product_id") or "") or {}
    status = polar.to_subscription_status(fresh)
    return await save_purchase(
        {
            "provider": provider,
            "provider_object": ProviderObject.SUBSCRIPTION,
            "provider_ref": subscription_ref,
            "billing": Billing.RECURRING,
            "user_id": int(owner["user_id"]),
            "target_type": TargetType.PROJECT,
            "target_id": int(owner["project_id"]),
            "product": item.get("product") or owner.get("product"),
            "plan": item.get("plan"),
            "product_data": {"domain": owner.get("domain")} if item.get("product") == Product.DOMAIN else {},
            "status": status,
            # It renews at the end of the period only while it's running and not set to cancel.
            "renews_at": _to_datetime(fresh.get("current_period_end")) if status in RUNNING_STATUSES else None,
            "ends_at": _to_datetime(fresh.get("ends_at") or fresh.get("ended_at")),
            "trial_ends_at": _to_datetime(fresh.get("trial_end")),
            "custom_data": owner,
            "snapshot": fresh,
        }
    )


async def refresh_order(provider: Provider, order_ref: str) -> dict | None:
    """Read a Polar order and upsert the row it's about: its subscription's, for one of a subscription's payments; a
    lifetime row, for the one-time purchase. None when it isn't ours (or isn't a purchase of its own). [I/O]"""
    fresh = await polar.get_order(provider, order_ref)
    if fresh.get("subscription_id"):
        return await refresh_subscription(provider, fresh["subscription_id"])
    owner = fresh.get("metadata") or {}
    item = catalog.describe_product(provider, fresh.get("product_id") or "") or {}
    if not _is_ours(owner) or item.get("product") != Product.ONE_TIME:
        return None
    return await save_purchase(
        {
            "provider": provider,
            "provider_object": ProviderObject.ORDER,
            "provider_ref": order_ref,
            "billing": Billing.LIFETIME,
            "user_id": int(owner["user_id"]),
            "target_type": TargetType.PROJECT,
            "target_id": int(owner["project_id"]),
            "product": Product.ONE_TIME,
            "plan": item["plan"],
            "product_data": {},
            "status": polar.to_order_status(fresh),
            "custom_data": owner,
            "snapshot": fresh,
            # When it was paid; the column's default (now) if Polar didn't say.
            **pydash.omit_by({"created_at": _to_datetime(fresh.get("created_at"))}, pydash.is_none),
        }
    )


async def catch_up_purchases(now: datetime | None = None) -> list[dict]:
    """Bring in what the webhooks missed (see the top of this file), in two parts:
      1. every unsettled row whose updated_at (when we last read it from Polar) is older than PURCHASE_STALE_SECONDS
         is read again (Polar's rows only: an admin's has nothing at Polar to read; a soft-deleted one is left alone) -- a webhook refreshes a row whenever it changes, so only the quiet ones are asked about
      2. every checkout of the last CHECKOUT_CATCH_UP_DAYS without a row is looked up by its orders (they carry its
         checkout_id): a paid one brings its subscription / order in
    One that fails is logged and left for the next round; the rest still go. Returns the rows refreshed. `now`: for
    tests. [I/O]"""
    current = now or datetime.now(UTC)
    stale_rows = await subscriptions_repo.find_stale(
        _UNSETTLED_STATUSES, current - timedelta(seconds=PURCHASE_STALE_SECONDS), POLAR_PROVIDERS
    )
    checkouts = await events_repo.find(
        {"type": PaymentEvent.CHECKOUT_CREATED}, created_after=current - timedelta(days=CHECKOUT_CATCH_UP_DAYS)
    )
    known_checkout_ids = {
        str(pydash.get(row, "custom_data.checkout_id"))
        for row in await subscriptions_repo.find_by_checkout_ids([str(checkout["id"]) for checkout in checkouts])
    }
    missing_checkouts = [checkout for checkout in checkouts if str(checkout["id"]) not in known_checkout_ids]
    refreshed_stale = [await _refresh_quietly(_refresh_row, row) for row in stale_rows]
    refreshed_missing = [await _refresh_quietly(_refresh_checkout, checkout) for checkout in missing_checkouts]
    return pydash.compact([*refreshed_stale, *pydash.flatten(refreshed_missing)])


async def _refresh_row(row: dict) -> dict | None:
    """Read one of our rows again from the Polar it was made in."""
    refresh = refresh_subscription if row["provider_object"] == ProviderObject.SUBSCRIPTION else refresh_order
    return await refresh(Provider(row["provider"]), row["provider_ref"])


async def _refresh_checkout(checkout: dict) -> list[dict | None]:
    """Bring in whatever a checkout of ours bought (nothing, if it was never paid)."""
    provider = Provider(checkout["value"].get("provider") or Provider.POLAR)
    orders = await polar.find_checkout_orders(provider, str(checkout["id"]))
    return [await refresh_order(provider, order["id"]) for order in orders]


async def _refresh_quietly(refresh, item: dict):
    """Run one refresh of the catch-up; a failure is logged (the round goes on, the next one tries it again)."""
    try:
        return await refresh(item)
    except Exception as error:
        log_error(error, "a purchase couldn't be caught up; the next round tries again", {"item_id": item.get("id")})
        return None


def _is_ours(metadata: dict) -> bool:
    """[Pure-ish] Whether a purchase was started by one of THIS deployment's checkouts (see the top of this file)."""
    return bool(metadata.get("project_id") and metadata.get("user_id")) and metadata.get("origin") == get_origin()


def _to_datetime(value: str | None) -> datetime | None:
    """[Pure] Polar's ISO-8601 timestamps (Python 3.11+ reads a trailing Z) as aware datetimes."""
    return datetime.fromisoformat(value) if value else None
