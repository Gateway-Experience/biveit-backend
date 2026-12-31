# Intentions: which of our bank accounts buyers transfer to, run by admins without a deploy: adding one, and switching
# which one new QRs are for. A request already made keeps the account its QR shows (payment_requests.bank_account_id).
# Every change is emailed to us: whoever can change this can send our customers' money elsewhere, so a change nobody
# expected has to be noticed.

from src.constants import SUPPORT_INBOX_EMAILS
from src.modules.payments.repositories import bank_accounts as bank_accounts_repo
from src.utils.email import send_email
from src.utils.logging import log_error


class UnknownBankAccount(Exception):
    """There's no such account."""


async def add_bank_account(bank: str, account_number: str, holder: str, admin_id: int) -> dict:
    """Add an account, or put right the holder's name of one we have. The first one is used right away; after that,
    adding one changes nothing for buyers until it's switched to. `bank`: one of constants.BANKS. [I/O]"""
    account = await bank_accounts_repo.upsert(bank, account_number, holder, admin_id)
    await _tell_us("added", account, admin_id)
    return account


async def activate_bank_account(account_id: int, admin_id: int) -> None:
    """Switch new QRs to this account, in effect at once. Raises UnknownBankAccount. [I/O]"""
    account = await bank_accounts_repo.get(account_id)
    if account is None:
        raise UnknownBankAccount(account_id)
    await bank_accounts_repo.activate(account_id)
    await _tell_us("switched to", {**account, "is_active": True}, admin_id)


async def _tell_us(what: str, account: dict, admin_id: int) -> None:
    """A failed email is only logged: the change is made, and the admin page shows it."""
    try:
        used = "New payment QR codes ask for the money here." if account["is_active"] else "It isn't used yet."
        await send_email(
            SUPPORT_INBOX_EMAILS,
            f"Bank account {what}: {account['bank']} {account['account_number']}",
            f"{account['bank']} {account['account_number']}, {account['holder']}\n\n{used}\n\n"
            f"Done by admin #{admin_id}. If that wasn't one of us, switch back on the admin page right away.",
        )
    except Exception as error:
        log_error(error, "couldn't tell us about a bank account change", {"bank_account_id": account["id"]})
