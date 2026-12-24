# The buyer's orders (services/orders): what one shows, which purchases count, and that Polar being unreachable only
# costs the payments list.

from datetime import UTC, datetime

import pytest

from src.modules import payments
from src.modules.payments.services import polar
from src.repositories import projects as projects_repo
from src.services import orders

_WHEN = datetime(2026, 12, 19, tzinfo=UTC)
_USER = {"id": 7}
_DESIGN_SNAPSHOT = {
    "status": "paid", "currency": "usd", "net_amount": 14900, "tax_amount": 1490, "total_amount": 16390,
    "refunded_amount": 0, "refunded_tax_amount": 0, "created_at": "2026-12-19T08:00:00Z",
}  # fmt: skip
_PLAN_SNAPSHOT = {
    "currency": "usd",
    "amount": 34900,
    "recurring_interval": "year",
    "created_at": "2026-12-19T09:00:00Z",
}


def _row(**changes) -> dict:
    return {
        "id": 1, "provider": "polar", "provider_object": "order", "provider_ref": "ord-1", "billing": "lifetime",
        "user_id": 7, "target_type": "PROJECT", "target_id": 42, "product": "one_time", "plan": "ai_design",
        "product_data": {}, "status": "active", "renews_at": None, "ends_at": None, "trial_ends_at": None,
        "custom_data": {"plan": "ai_design", "regular_price": 219, "terms_version": "2026-12-19"},
        "snapshot": _DESIGN_SNAPSHOT, "created_at": _WHEN, "updated_at": _WHEN, "deleted_at": None, **changes,
    }  # fmt: skip


_YEARLY = {
    "id": 2, "provider_object": "subscription", "provider_ref": "sub-1", "billing": "recurring", "product": "plan",
    "plan": "yearly", "custom_data": {"plan": "yearly", "regular_price": 499}, "snapshot": _PLAN_SNAPSHOT,
}  # fmt: skip


@pytest.fixture
def stored(monkeypatch):
    """The user's purchases; records what was asked for."""
    asked = {}

    def install(rows, projects=({"id": 42, "name": "Cozy", "is_open": True},)):
        async def find(criteria, include_deleted=False):
            asked["find"] = (criteria, include_deleted)
            return rows

        async def find_names(project_ids):
            return list(projects)

        monkeypatch.setattr(payments, "find_subscriptions", find)
        monkeypatch.setattr(projects_repo, "find_names", find_names)
        return asked

    return install


async def test_the_design_shows_what_was_agreed_and_paid(stored):
    asked = stored([_row()])
    [order] = await orders.get_orders(_USER)
    assert asked["find"] == ({"user_id": 7}, True)
    assert (order["price"], order["regular_price"], order["interval"]) == (149, 219, None)
    assert (order["project_name"], order["terms_version"], order["status"]) == ("Cozy", "2026-12-19", "active")
    assert order["payments"] == [
        {"paid_at": "2026-12-19T08:00:00Z", "price": 149, "tax": 14.9, "total": 163.9, "refunded": 0}
    ]


async def test_a_plan_lists_its_payments_and_newest_order_comes_first(stored, monkeypatch):
    async def find_subscription_orders(provider, subscription_ref):
        assert (provider, subscription_ref) == ("polar", "sub-1")
        return [{**_DESIGN_SNAPSHOT, "net_amount": 34900}, {**_DESIGN_SNAPSHOT, "status": "pending"}]

    monkeypatch.setattr(polar, "find_subscription_orders", find_subscription_orders)
    stored([_row(), _row(**_YEARLY)])
    plan, design = await orders.get_orders(_USER)
    assert (plan["plan"], design["plan"]) == ("yearly", "ai_design")
    assert (plan["price"], plan["interval"]) == (349, "year")
    assert [payment["price"] for payment in plan["payments"]] == [349]


async def test_polar_being_down_only_loses_the_payments(stored, monkeypatch):
    async def fail(provider, subscription_ref):
        raise polar.ProviderError("down")

    monkeypatch.setattr(polar, "find_subscription_orders", fail)
    stored([_row(**_YEARLY)])
    [order] = await orders.get_orders(_USER)
    assert order["payments"] is None
    assert order["price"] == 349


async def test_admin_set_plans_arent_orders_but_removed_and_orphaned_ones_are(stored):
    stored([_row(provider="admin"), _row(id=3, deleted_at=_WHEN)], projects=())
    [order] = await orders.get_orders(_USER)
    assert (order["id"], order["status"], order["project_name"], order["is_project_open"]) == (3, "ended", None, False)


def test_a_changed_plan_drops_the_price_it_was_first_bought_at():
    row = _row(**{**_YEARLY, "custom_data": {"plan": "monthly", "regular_price": 59}})
    assert orders.to_order(row, None, [])["regular_price"] is None
