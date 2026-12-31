# Intentions: data access for `bank_transactions` -- the money that came in by bank transfer.
# Schema: migrations/0017_payment_requests.sql.

from typing import Any

import pydash

from src.utils import postgres

_WRITABLE_COLUMNS = ["provider", "provider_ref", "amount", "content", "code", "transferred_at", "raw"]
_COLUMNS = f"id, {', '.join(_WRITABLE_COLUMNS)}, payment_request_id, assigned_by, created_at"
_UNMATCHED = "code IS NULL AND payment_request_id IS NULL"


async def insert_new(row: dict[str, Any]) -> dict | None:
    """Insert a transfer, or None if we have it already."""
    values = pydash.pick(row, *_WRITABLE_COLUMNS)
    return await postgres.fetchrow(
        f"""
        INSERT INTO bank_transactions {postgres.to_insert_clause(values)}
        ON CONFLICT (provider, provider_ref) DO NOTHING RETURNING {_COLUMNS}
        """,
        values,
    )


async def get(transaction_id: int) -> dict | None:
    return await postgres.fetchrow(
        f"SELECT {_COLUMNS} FROM bank_transactions WHERE id = $transaction_id", {"transaction_id": transaction_id}
    )


async def find_by_requests(provider: str, requests: list[dict]) -> list[dict]:
    """The transfers that pay any of these requests (payment_requests rows of that provider), oldest first."""
    sql = f"""
        SELECT {_COLUMNS} FROM bank_transactions
        WHERE payment_request_id = ANY($request_ids)
            OR (payment_request_id IS NULL AND provider = $provider AND code = ANY($codes))
        ORDER BY transferred_at, id
    """
    params = {
        "provider": provider,
        "request_ids": pydash.pluck(requests, "id"),
        "codes": pydash.pluck(requests, "code"),
    }
    return await postgres.fetch(sql, params)


async def find_unmatched() -> list[dict]:
    """The transfers nobody knows the request of, newest first."""
    return await postgres.fetch(f"SELECT {_COLUMNS} FROM bank_transactions WHERE {_UNMATCHED} ORDER BY id DESC")


async def assign(transaction_id: int, payment_request_id: int, assigned_by: int) -> dict | None:
    """Say which request an unmatched transfer pays. None if it isn't unmatched (anymore)."""
    return await postgres.fetchrow(
        f"""
        UPDATE bank_transactions SET payment_request_id = $payment_request_id, assigned_by = $assigned_by
        WHERE id = $transaction_id AND {_UNMATCHED} RETURNING {_COLUMNS}
        """,
        {"transaction_id": transaction_id, "payment_request_id": payment_request_id, "assigned_by": assigned_by},
    )
