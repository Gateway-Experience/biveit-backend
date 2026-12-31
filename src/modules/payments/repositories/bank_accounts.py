# Intentions: data access for `bank_accounts` -- the accounts of ours that buyers transfer to.
# Schema: migrations/0017_payment_requests.sql.

from src.utils import postgres

_COLUMNS = "id, bank, account_number, holder, is_active, added_by, created_at"


async def get(account_id: int) -> dict | None:
    return await postgres.fetchrow(
        f"SELECT {_COLUMNS} FROM bank_accounts WHERE id = $account_id", {"account_id": account_id}
    )


async def get_active() -> dict | None:
    """The one new QRs are for. None before the first is added."""
    return await postgres.fetchrow(f"SELECT {_COLUMNS} FROM bank_accounts WHERE is_active")


async def get_all() -> list[dict]:
    """Oldest first."""
    return await postgres.fetch(f"SELECT {_COLUMNS} FROM bank_accounts ORDER BY id")


async def upsert(bank: str, account_number: str, holder: str, added_by: int) -> dict:
    """Add an account -- active right away if it's the first. One we have already only gets its holder's name put right."""
    account = await postgres.fetchrow(
        f"""
        INSERT INTO bank_accounts (bank, account_number, holder, added_by, is_active)
        VALUES ($bank, $account_number, $holder, $added_by, NOT EXISTS (SELECT 1 FROM bank_accounts WHERE is_active))
        ON CONFLICT (bank, account_number) DO UPDATE SET holder = EXCLUDED.holder
        RETURNING {_COLUMNS}
        """,
        {"bank": bank, "account_number": account_number, "holder": holder, "added_by": added_by},
    )
    assert account is not None  # an upsert always returns its row
    return account


async def activate(account_id: int) -> None:
    """Make it the active one, in the same statement that stops the other from being it."""
    await postgres.execute(
        "UPDATE bank_accounts SET is_active = (id = $account_id) WHERE is_active OR id = $account_id",
        {"account_id": account_id},
    )
