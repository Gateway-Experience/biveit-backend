# Intentions: what taking in a purchase is, whichever provider it went through: its row (`subscriptions`) saved, and
# analytics told when it got paid for. How a provider's purchases become rows is that provider's own file.
# References: services/polar_purchases.py (Polar's), migrations/0011_subscriptions.sql (the table).

from uuid import NAMESPACE_URL, uuid5

import pydash

from src.constants import AnalyticsEvent
from src.modules.payments.constants import SANDBOX_PROVIDERS, SubscriptionStatus
from src.modules.payments.repositories import subscriptions as subscriptions_repo
from src.utils import analytics

# Bought: paid, or in a free first period (see save_purchase).
_PAID_STATUSES = {SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING}


class InvalidSignature(Exception):
    """A webhook whose signature doesn't match -- not from the provider it claims to be from."""


async def save_purchase(row: dict) -> dict:
    """Upsert a purchase row, and tell analytics when this is the moment it got paid for: it's new, or was only
    pending, and now it's active (paid) or trialing (a domain's free first year -- bought, nothing charged yet). Later
    changes (renewals, cancels) aren't purchases. Polar sends several webhooks per purchase and the catch-up re-reads
    too, so the event carries a fixed uuid: should two racing reads both see it as new, PostHog keeps one."""
    key = pydash.pick(row, "provider", "provider_object", "provider_ref")
    previous = pydash.head(await subscriptions_repo.find(key, include_deleted=True))
    saved = await subscriptions_repo.upsert(row)
    is_just_paid = saved["status"] in _PAID_STATUSES and (
        not previous or previous["status"] == SubscriptionStatus.PENDING
    )
    if is_just_paid:
        analytics.capture(
            saved["user_id"],
            AnalyticsEvent.PAYMENT_SUCCEEDED,
            {
                "project_id": saved["target_id"],
                "product": saved["product"],
                "plan": saved["plan"],
                "status": saved["status"],
                "sandbox": saved["provider"] in SANDBOX_PROVIDERS,
            },
            {"uuid": str(uuid5(NAMESPACE_URL, f"payment_succeeded:{saved['provider']}:{saved['provider_ref']}"))},
        )
    return saved
