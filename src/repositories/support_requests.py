# Intentions: data access for `support_requests` -- what people send through Contact us.
# Schema: migrations/0015_support_requests.sql.

from datetime import datetime

import pydash

from src.utils import postgres

_COLUMNS = "id, email, message, user_id, ip_address, answered_by, answered_at, created_at"

_FIND_WITH_ANSWERER = """
    SELECT support_requests.id, support_requests.email, support_requests.message, support_requests.user_id,
           support_requests.answered_at, support_requests.created_at, users.username AS answered_by_username
    FROM support_requests
    LEFT JOIN users ON users.id = support_requests.answered_by
    WHERE (support_requests.answered_at IS NOT NULL) = $is_answered
    ORDER BY support_requests.id DESC
    LIMIT $limit
"""

_MARK_ANSWERED = f"""
    UPDATE support_requests SET answered_at = $answered_at, answered_by = $answered_by
    WHERE id = $request_id AND answered_at IS NULL
    RETURNING {_COLUMNS}
"""


async def insert(row: dict) -> dict:
    return await postgres.fetchrow(
        f"INSERT INTO support_requests {postgres.to_insert_clause(row)} RETURNING {_COLUMNS}", row
    )


async def count_created(since: datetime, ip_address: str | None = None) -> int:
    """How many came in at or after `since`, from that address or (without one) from anywhere."""
    ip_clause = " AND ip_address = $ip_address" if ip_address else ""
    params = {"since": since, **({"ip_address": ip_address} if ip_address else {})}
    row = await postgres.fetchrow(
        f"SELECT count(*) AS created_count FROM support_requests WHERE created_at >= $since{ip_clause}", params
    )
    return pydash.get(row, "created_count", 0)


async def find(is_answered: bool, limit: int) -> list[dict]:
    """Open or answered requests, newest first, with which admin dealt with them."""
    return await postgres.fetch(_FIND_WITH_ANSWERER, {"is_answered": is_answered, "limit": limit})


async def mark_answered(request_id: int, answered_by: int, answered_at: datetime) -> dict | None:
    """Tick off an open request and return it -- None if there's no such id or another admin got there first."""
    return await postgres.fetchrow(
        _MARK_ANSWERED, {"request_id": request_id, "answered_by": answered_by, "answered_at": answered_at}
    )
