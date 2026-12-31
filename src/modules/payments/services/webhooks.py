# Intentions: a webhook goes to whoever knows its provider. What each makes of it is in its own file.

from src.modules.payments.constants import SEPAY_PROVIDERS, Provider
from src.modules.payments.services import polar_purchases, sepay_purchases


async def handle_webhook(provider: Provider, raw_body: bytes, headers: dict[str, str]) -> dict | None:
    """Take in a provider's webhook. `headers`: lower-cased names. Returns the purchase (its row) it changed, None if
    none did. Raises InvalidSignature; anything else means the provider should try again. [I/O]"""
    handler = sepay_purchases if provider in SEPAY_PROVIDERS else polar_purchases
    return await handler.handle_webhook(provider, raw_body, headers)
