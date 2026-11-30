# Intentions: the Contact us form's endpoint. Public on purpose: it's also for visitors and people who can't get into
# their account. Someone signed in gets their account noted on the request.
#   POST /support/requests  {email, message}: 429 TOO_MANY_SUPPORT_REQUESTS when the hourly limits are used up
# Behind nginx, uvicorn fills request.client from X-Forwarded-For (it trusts 127.0.0.1), so that's the visitor's address.
# References: services/support_requests (the rules), controllers/admin (where admins read them)

import pydash
from fastapi import APIRouter, Depends, HTTPException, Request

from src.dto.support_requests import CreateSupportRequest
from src.dto.users import User
from src.services import support_requests as support_service
from src.utils.auth import get_current_user_optional
from src.utils.logging import log_http_error

router = APIRouter()


@router.post("/support/requests")
async def create_support_request(
    body: CreateSupportRequest, request: Request, user: User | None = Depends(get_current_user_optional)
) -> dict:
    ip_address = request.client.host if request.client else "unknown"
    try:
        await support_service.submit(body.email, body.message, ip_address, pydash.get(user, "id"))
        return {"received": True}
    except support_service.TooManySupportRequests as error:
        raise HTTPException(status_code=429, detail="TOO_MANY_SUPPORT_REQUESTS") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error
