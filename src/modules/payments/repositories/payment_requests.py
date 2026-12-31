# Intentions: data access for `payment_requests` -- what we asked someone to pay by bank transfer.
# Schema: migrations/0017_payment_requests.sql.

from datetime import datetime
from typing import Any

import pydash

from src.utils import postgres

_WRITABLE_COLUMNS = [
    "provider", "code", "purchase_ref", "user_id", "target_type", "target_id", "product", "plan", "amount",
    "regular_amount", "bank_account_key", "terms_version",
]  # fmt: skip
_COLUMNS = f"id, {', '.join(_WRITABLE_COLUMNS)}, created_at"

# What came in for request `r`: the transfers an admin gave it, and the ones with its code that weren't given to another.
_RECEIVED = """
    SELECT COALESCE(sum(t.amount), 0) AS received FROM bank_transactions t
    WHERE t.payment_request_id = r.id
        OR (t.payment_request_id IS NULL AND t.provider = r.provider AND t.code = r.code)
"""


async def insert(row: dict[str, Any]) -> dict:
    values = pydash.pick(row, *_WRITABLE_COLUMNS)
    inserted = await postgres.fetchrow(
        f"INSERT INTO payment_requests {postgres.to_insert_clause(values)} RETURNING {_COLUMNS}", values
    )
    assert inserted is not None  # an insert always returns its row
    return inserted


async def find(criteria: dict[str, Any]) -> list[dict]:
    """Requests matching `criteria` (column = value, ANDed), oldest first, each with `received`: what's come in for it."""
    where = pydash.pick(criteria, "id", *_WRITABLE_COLUMNS)
    sql = f"""
        SELECT {_COLUMNS}, paid.received::bigint AS received
        FROM payment_requests r CROSS JOIN LATERAL ({_RECEIVED}) paid
        WHERE {postgres.to_where_clause(where)}
        ORDER BY created_at, id
    """
    return await postgres.fetch(sql, where)


async def find_by_codes(provider: str, codes: list[str]) -> list[dict]:
    if not codes:
        return []
    return await postgres.fetch(
        f"SELECT {_COLUMNS} FROM payment_requests WHERE provider = $provider AND code = ANY($codes)",
        {"provider": provider, "codes": codes},
    )


async def find_unpaid_amounts(provider: str, created_after: datetime) -> list[int]:
    """What's still to come in for each request made since `created_after` that isn't fully paid."""
    sql = f"""
        SELECT DISTINCT (r.amount - paid.received)::bigint AS remaining
        FROM payment_requests r CROSS JOIN LATERAL ({_RECEIVED}) paid
        WHERE r.provider = $provider AND r.created_at > $created_after AND paid.received < r.amount
    """
    rows = await postgres.fetch(sql, {"provider": provider, "created_after": created_after})
    return [row["remaining"] for row in rows]
