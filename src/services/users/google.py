# Intentions: Google sign-in/sign-up from OIDC claims that Authlib has ALREADY verified (controllers/auth
# runs the redirect flow). This file never sees a raw request -- only trusted claims and the guest_id
# taken from the caller's own session.
#
# The wrinkle: the person may ALREADY have a Google-linked account from another device. Then there's
# nothing to promote -- we sign them into the existing account and the guest row is simply abandoned
# (merging the two is a product decision, not something to do implicitly). `is_new` tells the FE which.
#
# NO MERGING BY EMAIL: a Google sign-up whose email is already some account's username (password
# accounts use their email as username) FAILS rather than linking. Password signups aren't
# email-verified yet, so linking would hand a squatter's account to whoever proves the address -- or
# vice versa. Accepted for now: the real owner can't use Google until email verification lands and
# lets us resolve it properly.

from typing import Any

import pydash

from src.constants import USER_NAME_MAX_LENGTH, UserPlatform, UserType
from src.repositories import users as users_repo
from src.services.users.avatars import is_uploaded_avatar
from src.services.users.users import issue_session, to_signup_columns


class GoogleEmailNotVerified(Exception):
    """Google vouched for the account but not for its email -- we won't link an address nobody proved
    they own."""


class GoogleEmailTaken(Exception):
    """A NEW Google account's email is already another account's username. Not merged -- see the module
    note."""


class GoogleTermsNotAccepted(Exception):
    """This would make a NEW account, and the person hasn't agreed to the Terms (they came from the log-in page)."""


async def signin_google(
    claims: dict[str, Any],
    guest_id: int | None = None,
    signup_source: dict[str, Any] | None = None,
    language: str | None = None,
    terms_version: str | None = None,
) -> dict:
    """Sign in (or sign up) with Google. Keyed on `sub` (stable per Google account; emails can change
    hands). Three outcomes:
      - a user with this sub exists -> sign into it, refreshing the picture (a guest is left alone);
      - else, `guest_id` names a live GUEST -> promote it in place;
      - else -> create a new USER.
    `signup_source` (dto/users.SignupSource) and `language` (the app's, a UserLanguage) are kept on a new account
    only (a promoted guest included); a sign-in to an existing one leaves theirs alone. The username is the email, as for password accounts. It's set once at sign-up and NOT refreshed
    on later sign-ins -- if their Google address changes, the new one may already be someone else's. Raises GoogleEmailNotVerified if Google doesn't
    vouch for the email, GoogleEmailTaken if a new account's email is already a username, GoogleTermsNotAccepted for a new
    account without `terms_version` (the Terms they agreed to, kept on it). Only explicit
    fields are written -- nothing else from Google (tokens included) is kept."""
    if not claims.get("email_verified"):
        raise GoogleEmailNotVerified("google email not verified", {"sub": claims.get("sub")})

    existing = await users_repo.get_by_platform(UserPlatform.GOOGLE, claims["sub"])
    if existing:
        # Keep Google's picture current -- unless the user uploaded their own, which wins.
        if is_uploaded_avatar(existing.get("profile_picture")):
            return {**issue_session(existing), "is_new": False}
        refreshed = await users_repo.update(existing["id"], {"profile_picture": claims.get("picture")})
        return {**issue_session(refreshed or existing), "is_new": False}

    # Checked up front for a clean error. A concurrent signup slipping past it still hits the unique
    # constraint (DuplicateUser) -- rare enough to leave as a generic failure.
    if await users_repo.get_by_username(claims["email"]):
        raise GoogleEmailTaken("email already registered", {"sub": claims["sub"]})

    if not terms_version:
        raise GoogleTermsNotAccepted("terms not accepted", {"sub": claims["sub"]})

    guest = await users_repo.get(guest_id) if guest_id is not None else None
    signup = {
        "platform": UserPlatform.GOOGLE,
        "platform_id": claims["sub"],
        # Google's own split of the name. family_name is often missing (single-name profiles) -> "".
        # Cut to the columns' size: Google doesn't promise a length, and an overflow would fail the login.
        "first_name": (claims.get("given_name") or claims.get("name") or "")[:USER_NAME_MAX_LENGTH],
        "last_name": (claims.get("family_name") or "")[:USER_NAME_MAX_LENGTH],
        "profile_picture": claims.get("picture"),
        "user_type": UserType.USER,
        "username": claims["email"],
    }
    signup_with_source = {**signup, **to_signup_columns(None, signup_source, language, terms_version)}
    if guest and guest["user_type"] == UserType.GUEST:
        promoted = await users_repo.update(
            guest["id"], {**signup_with_source, "tags": pydash.union(guest["tags"], ["GOOGLE"])}
        )
        # None = the guest vanished between the read and the write; fall through and create instead.
        if promoted:
            return {**issue_session(promoted), "is_new": True}
    created = await users_repo.insert({**signup_with_source, "tags": ["GOOGLE"]})
    return {**issue_session(created), "is_new": True}
