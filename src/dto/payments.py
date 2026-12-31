# Payments typing (modules/payments, controllers/admin): the request CONTRACTS for the admin's side of bank transfers.

import re
from typing import Annotated

from pydantic import AfterValidator, BaseModel, BeforeValidator, StringConstraints

from src.modules.payments import BANKS


def _check_bank(bank: str) -> str:
    if bank not in BANKS:
        raise ValueError(f"not one of {', '.join(BANKS)}")
    return bank


class AddBankAccountRequest(BaseModel):
    """POST /admin/bank-accounts body. `holder` is upper-cased, as banks write it."""

    model_config = {"extra": "forbid"}

    bank: Annotated[str, AfterValidator(_check_bank)]
    # Spaces, dots and dashes are only how people write one down.
    account_number: Annotated[
        str,
        BeforeValidator(lambda value: re.sub(r"[\s.\-]", "", value) if isinstance(value, str) else value),
        StringConstraints(pattern=r"^[0-9A-Za-z]{4,32}$"),
    ]
    holder: Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=100)]


class AssignBankTransactionRequest(BaseModel):
    """POST /admin/bank-transactions/{id}/assign body: the code of the payment request the transfer pays."""

    model_config = {"extra": "forbid"}

    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16)]
