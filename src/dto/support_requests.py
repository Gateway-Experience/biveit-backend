# Support typing: what the Contact us form sends.

from typing import Annotated

from pydantic import BaseModel, StringConstraints

from src.constants import EMAIL_PATTERN, SUPPORT_MESSAGE_MAX_LENGTH


class CreateSupportRequest(BaseModel):
    """POST /support/requests body. `email` is where to reply, not a proven identity."""

    email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=255, pattern=EMAIL_PATTERN)]
    message: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=SUPPORT_MESSAGE_MAX_LENGTH)
    ]
