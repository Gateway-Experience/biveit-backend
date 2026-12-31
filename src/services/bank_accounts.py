# Intentions: which of our bank accounts new payment QRs are for. The accounts are in code (payments.BANK_ACCOUNTS); the
# pick is a setting, so an admin can switch without a deploy. Only new requests follow it: one already made keeps the
# account its QR shows.

from src.constants import ConfigName
from src.modules import payments
from src.repositories import system_configurations
from src.services import system_config


class UnknownBankAccount(Exception):
    """There's no such account in payments.BANK_ACCOUNTS."""


async def get_active_key() -> str:
    """[I/O: cached read]"""
    return payments.to_bank_account_key(await system_config.get(ConfigName.ACTIVE_BANK_ACCOUNT))


async def list_accounts() -> list[dict]:
    """Every account as the admin page shows it: [{key, bank, account_number, holder, active}]. [I/O: cached read]"""
    active_key = await get_active_key()
    return [{"key": key, **account, "active": key == active_key} for key, account in payments.BANK_ACCOUNTS.items()]


async def set_active(key: str, admin_id: int) -> None:
    """Switch the account new QRs are for, in effect at once. Raises UnknownBankAccount. [I/O]"""
    if key not in payments.BANK_ACCOUNTS:
        raise UnknownBankAccount(key)
    await system_configurations.upsert(
        ConfigName.ACTIVE_BANK_ACCOUNT, key, is_private=True, meta={"updated_by": admin_id}
    )
    await system_config.force_load()
