# Payments typing (modules/payments, controllers/admin): the request CONTRACTS for the admin's side of bank transfers.

from typing import Annotated

from pydantic import BaseModel, StringConstraints


class SetBankAccountRequest(BaseModel):
    """PUT /admin/bank-accounts/active body: a key of payments.BANK_ACCOUNTS."""

    model_config = {"extra": "forbid"}

    key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class AssignBankTransactionRequest(BaseModel):
    """POST /admin/bank-transactions/{id}/assign body: the code of the payment request the transfer pays."""

    model_config = {"extra": "forbid"}

    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16)]
