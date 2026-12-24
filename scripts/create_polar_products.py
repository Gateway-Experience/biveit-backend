# Intentions: bring a Polar world's products in line with our catalogue (payments constants: PLANS, DOMAIN_PRICE_POINTS):
# make the ones it doesn't have, and set the price of the ones it does. USD only: VND isn't paid through Polar.
# Products are matched by their `biveit_key` metadata. Prints every product id, to paste into constants.PRODUCT_IDS.
# Safe to run again: a product already right is left alone. Repricing only changes what new buyers pay: at Polar, a
# running subscription keeps the price it was bought at.
#
# Run from the backend folder, with that world's token in the env (POLAR_SANDBOX_ACCESS_TOKEN / POLAR_ACCESS_TOKEN):
#   uv run python -m scripts.create_polar_products                      # sandbox, dry run: what it would do
#   uv run python -m scripts.create_polar_products --apply              # sandbox, for real
#   uv run python -m scripts.create_polar_products --live               # live, dry run
#   uv run python -m scripts.create_polar_products --live --apply       # live, for real: real customers pay these

import asyncio
import sys

import pydash

from src.modules.payments.constants import DOMAIN_PRICE_POINTS, PLANS, Currency, Plan, Provider
from src.modules.payments.services import polar
from src.utils import http

_PLAN_NAMES = {
    Plan.AI_DESIGN: "AI design",
    Plan.SPECIALIST: "Design with a specialist",
    Plan.MONTHLY: "Monthly plan",
    Plan.YEARLY: "Yearly plan",
}


def to_product_specs() -> list[dict]:
    """[Pure] Every product we sell, as Polar's product-create body (private: only reachable through our checkouts)."""
    plans = [
        _to_spec(_PLAN_NAMES[plan_key], plan["interval"], plan["prices"][Currency.USD], plan["product_key"])
        for plan_key, plan in PLANS.items()
        if plan["is_on_sale"]
    ]
    domains = [
        _to_spec(
            f"Domain (${point['price_usd']}/year)",
            "year",
            point["price_usd"],
            point["product_key"],
        )
        for point in DOMAIN_PRICE_POINTS
    ]
    return [*plans, *domains]


def has_right_prices(product: dict, spec: dict) -> bool:
    """[Pure] Whether a product at Polar charges exactly what its spec says, and nothing else."""

    def to_comparable(prices: list[dict]) -> set[tuple]:
        return {(price["amount_type"], price.get("price_currency"), price.get("price_amount")) for price in prices}

    active_prices = [price for price in product["prices"] if not price.get("is_archived")]
    return to_comparable(active_prices) == to_comparable(spec["prices"])


def _to_spec(name: str, interval: str | None, price_usd: int, product_key: str) -> dict:
    """[Pure] One product-create body. Exclusive of tax, as we show them."""
    return {
        "name": name,
        "recurring_interval": interval,
        "prices": [
            {
                "amount_type": "fixed",
                "price_amount": price_usd * 100,
                "price_currency": Currency.USD,
                "tax_behavior": "exclusive",
            }
        ],
        "metadata": {"biveit_key": product_key},
        "visibility": "private",
    }


async def main() -> None:
    await http.connect()
    try:
        await _sync_products(sys.argv[1:])
    finally:
        await http.close()


async def _sync_products(args: list[str]) -> None:
    provider = Provider.POLAR if "--live" in args else Provider.POLAR_SANDBOX
    apply = "--apply" in args
    existing = await polar.find_products(provider)
    existing_by_key = {pydash.get(product, "metadata.biveit_key"): product for product in existing}
    print(f"{provider}: {len(existing)} products there now")
    for spec in to_product_specs():
        key = spec["metadata"]["biveit_key"]
        known = existing_by_key.get(key)
        amounts = ", ".join(f"{price['price_amount']} {price['price_currency']}" for price in spec["prices"])
        if known and has_right_prices(known, spec):
            print(f'    "{key}": "{known["id"]}",  # already right')
        elif not apply:
            print(f"    {key}: would {'reprice' if known else 'create'} {spec['name']} ({amounts}, in cents)")
        elif known:
            await polar.update_product(provider, known["id"], {"prices": spec["prices"]})
            print(f'    "{key}": "{known["id"]}",  # repriced: {amounts}')
        else:
            created = await polar.create_product(provider, spec)
            print(f'    "{key}": "{created["id"]}",  # created: {amounts}')
    if not apply:
        print("dry run -- nothing changed (add --apply)")


if __name__ == "__main__":
    asyncio.run(main())
