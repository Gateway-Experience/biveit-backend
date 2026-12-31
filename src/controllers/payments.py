# Intentions: the payment provider's side of payments (modules/payments) -- its webhooks, one endpoint per provider
# world, so the path says which one sent it (and so which secret checks it and which API it's re-fetched from):
#   POST /payments/webhook            live Polar
#   POST /payments/webhook/sandbox    the Polar sandbox
#   POST /payments/webhook/sepay            SePay, bank transfers. Signed too (X-SePay-Signature); it wants exactly
#   POST /payments/webhook/sepay/sandbox    {"success": true} back. The second one is its Test mode
# Signed (Standard Webhooks headers), no login. 401 on a bad signature; 200 once taken in (the project it's about is
# then fulfilled -- services/launch/fulfilment); 500 makes Polar retry.
# And for the signed-in user:
#   GET  /payments/portal  (auth)  {url}: Polar's customer portal for them (live, or the sandbox in sandbox mode) --
#                                  where they manage or cancel their subscriptions; the profile page links to it.
#   GET  /me/orders        (auth)  what they've bought, newest first (services/orders.to_order)

from fastapi import APIRouter, Depends, HTTPException, Request

from src.dto.users import User
from src.modules import payments
from src.services import orders as orders_service
from src.services.launch import fulfilment
from src.utils.auth import get_current_user
from src.utils.logging import log_http_error

router = APIRouter()


async def _receive_webhook(provider: payments.Provider, request: Request) -> dict:
    try:
        # Starlette hands header names over lower-cased.
        await fulfilment.handle_payment_webhook(provider, await request.body(), dict(request.headers))
        return {"ok": True}
    except payments.InvalidSignature as error:
        raise HTTPException(status_code=401, detail="INVALID_SIGNATURE") from error
    except Exception as error:
        # A 5xx makes the provider retry later -- which is what a failure to take one in should do.
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/payments/webhook")
async def receive_webhook(request: Request) -> dict:
    return await _receive_webhook(payments.Provider.POLAR, request)


@router.post("/payments/webhook/sandbox")
async def receive_sandbox_webhook(request: Request) -> dict:
    return await _receive_webhook(payments.Provider.POLAR_SANDBOX, request)


@router.post("/payments/webhook/sepay")
async def receive_sepay_webhook(request: Request) -> dict:
    await _receive_webhook(payments.Provider.SEPAY, request)
    return {"success": True}


@router.post("/payments/webhook/sepay/sandbox")
async def receive_sepay_sandbox_webhook(request: Request) -> dict:
    await _receive_webhook(payments.Provider.SEPAY_SANDBOX, request)
    return {"success": True}


@router.get("/me/orders")
async def get_my_orders(request: Request, user: User = Depends(get_current_user)) -> list[dict]:
    try:
        return await orders_service.get_orders(user)
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.get("/payments/portal")
async def get_portal(user: User = Depends(get_current_user)) -> dict:
    return {"url": payments.get_billing_portal_url(user)}
