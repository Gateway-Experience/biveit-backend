# Intentions: request authentication. FastAPI dependencies a route declares to require (or merely
# detect) a caller's identity:
#
#   @router.get("/me")
#   async def me(user: User = Depends(get_current_user)) -> dict:
#       return {"id": user["id"]}
#
# Two independent schemes live here:
#   - USER auth: a JWT (HS256, secret in settings.jwt_secret), from the `Authorization: Bearer` header
#     or, failing that, the httpOnly session cookie (set by every login -- see set_access_cookie). The
#     JWT `sub` carries the user's id, and the dependency RELOADS the user record -- the token is proof
#     of identity, the db row is the source of truth for everything else.
#     A token can also carry an `act` claim (RFC 8693's "actor"): the id of an ADMIN viewing the app as that user
#     (the admin dashboard's "view as", services/users/impersonation). Such a session resolves to the TARGET user's
#     record with `impersonated_by` added, so every route knows it's an admin behind the wheel -- check it with
#     is_impersonating(user). The admin is re-checked on every request: demote them and the session stops working.
#   - SUPER-USER auth: a single shared secret (settings.admin_token) sent as the bearer credential.
#     Not a person, so there's no record to return.
#
# Each comes in a STRICT and a LENIENT flavour. Strict (get_current_user / require_superuser) raises
# 401/403 and the route never runs. Lenient (get_current_user_optional / get_maybe_superuser) returns
# None/False so the route can serve a degraded-but-valid response -- an anonymous visitor, or the
# public subset of a config list. References: src/repositories/users.

import hmac
import warnings
from datetime import timedelta
from typing import Any

import jwt
import pydash
from fastapi import Depends, HTTPException, Response
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer
from jwt.warnings import InsecureKeyLengthWarning

from src.config import settings
from src.constants import ACCESS_TOKEN_COOKIE, IMPERSONATION_EXPIRY_SECONDS, SIGNED_IN_COOKIE, UserRole
from src.dto.users import User
from src.repositories import users
from src.utils.common import utc_now

# PyJWT warns (not raises) on every encode/decode when the HS256 secret is < 32 bytes (RFC 7518). It's
# a real signal about secret strength, but it's a DEPLOYMENT/config concern (the secret is set per-env,
# not something this code can fix), and left unfiltered it fires on EVERY token verify -- flooding the
# logs. Silence it here, the sole jwt call site; secret strength is enforced by choosing a proper
# JWT_SECRET per env.
warnings.filterwarnings("ignore", category=InsecureKeyLengthWarning)

# auto_error=False so a missing/malformed header yields None (our own 401 below) rather than
# HTTPBearer's own 403 -- one consistent 401 for every auth failure, and it's what lets the lenient
# dependencies see "no credentials" instead of being short-circuited.
_bearer = HTTPBearer(auto_error=False)
_session_cookie = APIKeyCookie(name=ACCESS_TOKEN_COOKIE, auto_error=False)

_FORBIDDEN = HTTPException(status_code=403, detail="FORBIDDEN")


def mint_access_token(user_id: int, username: str | None, user_type: str, *, impersonated_by: int | None = None) -> str:
    """Issue an HS256 access token for a user (the LOGIN side, symmetric with _decode_session). `sub`
    is the user's id (stringified -- JWT wants a string sub). `username` and `user_type` ride along as convenience claims (e.g. for FE display
    without a round-trip) -- but they're NOT authoritative: get_current_user reloads the user record,
    which stays the source of truth for authz. Expires after settings.jwt_expiry_seconds. Raises if no
    jwt_secret is configured -- you can't mint what you can't later verify (fail closed at both ends).
    `impersonated_by`: the admin's id, for an admin's "view as" session -- goes in as the `act` claim, and the token
    lives only IMPERSONATION_EXPIRY_SECONDS."""
    if not settings.jwt_secret:
        raise RuntimeError("jwt_secret not configured; cannot mint access tokens")
    now = utc_now()
    expiry_seconds = IMPERSONATION_EXPIRY_SECONDS if impersonated_by is not None else settings.jwt_expiry_seconds
    payload = {
        "sub": str(user_id),
        "username": username,
        "userType": user_type,
        "iat": now,
        "exp": now + timedelta(seconds=expiry_seconds),
        **({"act": {"sub": str(impersonated_by)}} if impersonated_by is not None else {}),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def _to_user_id(subject: Any) -> int | None:
    """[Pure] A JWT `sub` (a stringified id) -> the id, or None when it isn't one."""
    return int(subject) if isinstance(subject, str) and subject.isdigit() else None


def _decode_session(token: str) -> tuple[int, int | None] | None:
    """[Pure] Verify the HS256 token and return (user id, impersonating admin's id or None), or None on any JWT
    problem (bad signature, expired, malformed, missing or non-numeric sub, a malformed `act`). Fail closed: no
    configured secret -> no token is ever valid. jwt.decode enforces exp by default."""
    if not settings.jwt_secret:
        return None
    try:
        claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
    except jwt.InvalidTokenError:
        return None
    user_id = _to_user_id(claims.get("sub"))
    actor_id = _to_user_id(pydash.get(claims, "act.sub")) if "act" in claims else None
    if user_id is None or ("act" in claims and actor_id is None):
        return None
    return user_id, actor_id


async def _resolve_user(creds: HTTPAuthorizationCredentials | None, cookie_token: str | None) -> User | None:
    """The shared lookup behind both user dependencies: credentials -> the live user record, or None if
    anything at all is wrong (no token, bad token, unknown or deleted user). An explicit Bearer header
    wins over the cookie. Having ONE resolver is what keeps the strict and lenient flavours from
    drifting apart. An impersonation token also needs its admin to still be an admin; the record then comes
    back with `impersonated_by` on it."""
    token = creds.credentials if creds is not None else cookie_token
    session = _decode_session(token) if token else None
    if session is None:
        return None
    user_id, admin_id = session
    user = await users.get(user_id)
    if user is None or admin_id is None:
        return user
    admin = await users.get(admin_id)
    return {**user, "impersonated_by": admin_id} if admin and admin.get("role") == UserRole.ADMIN else None


def is_impersonating(user: User) -> bool:
    """[Pure] Whether this session is an admin viewing the app as `user`, rather than the user themselves. The hook
    for anything that should behave differently then (blocking payments, keeping analytics clean, ...)."""
    return user.get("impersonated_by") is not None


async def get_current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    cookie_token: str | None = Depends(_session_cookie),
) -> User:
    """Route dependency: the authenticated user's record, or 401. Use this on anything that needs a
    logged-in caller."""
    user = await _resolve_user(creds, cookie_token)
    if user is None:
        # Also drops the signed-in marker: a session that's gone bad (deleted user, rotated secret) would
        # otherwise keep bouncing the landing site to the app, and the app to Log in.
        raise HTTPException(
            status_code=401,
            detail="UNAUTHORIZED",
            headers={"WWW-Authenticate": "Bearer", "Set-Cookie": _build_clear_signed_in_header()},
        )
    return user


async def get_current_user_optional(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    cookie_token: str | None = Depends(_session_cookie),
) -> User | None:
    """Route dependency: the authenticated user's record, or None when the caller is anonymous or their
    token doesn't check out. For endpoints that serve both -- the route decides what an absent user
    means. NOTE a bad token is indistinguishable from no token here (both -> None), deliberately: a
    lenient route has already said it doesn't care why."""
    return await _resolve_user(creds, cookie_token)


# --- The session cookie ---------------------------------------------------------------------------
# The access token as an httpOnly cookie: JS can't read it (an XSS can't lift the session), and the
# browser sends it on its own -- including on full-page navigations, which is what Google login needs.
# SameSite=Lax keeps it off cross-site subrequests (CSRF). Host-only (no Domain), so it's scoped to the
# API host. Secure everywhere but local, where the dev server is plain http.


def set_access_cookie(response: Response, token: str, *, is_guest: bool = False) -> None:
    """The session cookie, plus the signed-in marker for a real (non-guest) user. `is_guest`: a guest has a
    session too, but the landing page is still theirs, so no marker (and any old one goes)."""
    response.set_cookie(
        ACCESS_TOKEN_COOKIE,
        token,
        max_age=settings.jwt_expiry_seconds,
        httponly=True,
        secure=settings.env != "local",
        samesite="lax",
    )
    if is_guest:
        clear_signed_in_cookie(response)
    else:
        set_signed_in_cookie(response)


def clear_access_cookie(response: Response) -> None:
    # Must mirror set_access_cookie's attributes, or the browser treats it as a different cookie.
    response.delete_cookie(ACCESS_TOKEN_COOKIE, httponly=True, secure=settings.env != "local", samesite="lax")
    clear_signed_in_cookie(response)


# --- The signed-in marker -------------------------------------------------------------------------
# Intentions: the landing site (biveit.com) is for visitors who aren't signed in. It used to find out by
# calling GET /me, which meant drawing the whole page first and then redirecting a second later. This
# cookie lets it decide before drawing anything: readable by JS (it's only a "1", no token), and set for
# the parent domain (settings.root_domain) so the landing host can see it. It's a hint, not
# auth: the session cookie stays the proof. Set by every login and refreshed by GET /me (so sessions from
# before it existed pick it up); dropped on logout and on any 401 (see get_current_user).
# References: biveit-landing's layouts/Base.astro.


def set_signed_in_cookie(response: Response) -> None:
    response.set_cookie(
        SIGNED_IN_COOKIE,
        "1",
        max_age=settings.jwt_expiry_seconds,
        domain=settings.root_domain or None,
        secure=settings.env != "local",
        samesite="lax",
    )


def clear_signed_in_cookie(response: Response) -> None:
    # Same Domain as set_signed_in_cookie, or the browser treats it as a different cookie.
    response.delete_cookie(
        SIGNED_IN_COOKIE,
        domain=settings.root_domain or None,
        secure=settings.env != "local",
        samesite="lax",
    )


def _build_clear_signed_in_header() -> str:
    """[Pure-ish] The Set-Cookie header value that drops the marker, for responses we don't build ourselves
    (a raised HTTPException)."""
    scratch_response = Response()
    clear_signed_in_cookie(scratch_response)
    return scratch_response.headers["set-cookie"]


async def require_admin(user: User = Depends(get_current_user)) -> User:
    """Route dependency: the logged-in caller's record if they're an admin (users.role ADMIN) -- 401 when
    nobody's logged in, 403 for everyone else. Unlike require_superuser, this is a PERSON, logged in the
    normal way: what the admin dashboard uses."""
    if user.get("role") != UserRole.ADMIN:
        raise _FORBIDDEN
    return user


def require_superuser(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> None:
    """Route dependency gating super-user-only endpoints. Fail closed: no configured admin_token ->
    nobody is a super user. Constant-time compare avoids a token-timing leak. This secret isn't a
    person, so there's no record to return -- success yields None."""
    if not _is_superuser(creds):
        raise _FORBIDDEN


def get_maybe_superuser(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> bool:
    """Route dependency: WHETHER the caller presented the super-user secret, without requiring it. For
    endpoints whose response WIDENS for an operator rather than being gated outright -- the config
    reads, where a normal caller sees the public subset and a super user sees everything."""
    return _is_superuser(creds)


def _is_superuser(creds: HTTPAuthorizationCredentials | None) -> bool:
    """[Pure] The shared constant-time check behind both super-user dependencies."""
    expected = settings.admin_token
    return bool(expected and creds is not None and hmac.compare_digest(creds.credentials, expected))
