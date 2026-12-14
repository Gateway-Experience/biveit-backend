# Intentions: an admin viewing the app as one of its users ("view as" on the admin dashboard), to debug from their
# side. It's just a session: a token for the user, carrying the admin's id as its `act` claim (utils/auth). So
# every request in it knows there's an admin behind it (utils/auth.is_impersonating), and getting back out mints the
# admin's own session from that claim -- nothing to keep on the side, and the admin can't get stranded as the user.
# Both ends land in `events` (ImpersonationEvent), the audit trail of who looked at whose account.
#
# Full access for now: the admin can do whatever the user can, AI usage and purchases included. Tighten it per route
# with is_impersonating once that matters.

from src.constants import ImpersonationEvent, UserRole
from src.dto.users import User
from src.repositories import events as events_repo
from src.repositories import users as users_repo
from src.services.users.users import UserNotFound, issue_session
from src.utils.auth import mint_access_token

__all__ = ["CannotImpersonate", "NotImpersonating", "start_impersonation", "stop_impersonation"]


class CannotImpersonate(Exception):
    """The target is an admin (viewing as one would hand out admin powers), or the caller is already viewing as
    someone. 409."""


class NotImpersonating(Exception):
    """Asked to stop viewing as someone, from a normal session. 409."""


async def _record(event_type: ImpersonationEvent, admin_id: int, user_id: int) -> None:
    await events_repo.insert(
        {
            "type": event_type,
            "subject_type": "user",
            "subject_ref": str(admin_id),
            "direct_object_type": "user",
            "direct_object_ref": str(user_id),
        }
    )


async def start_impersonation(admin: User, user_id: int) -> dict:
    """The admin's {user, token} session as user `user_id`, the user carrying `impersonated_by` like every request
    in that session will. Raises UserNotFound, CannotImpersonate."""
    if admin.get("impersonated_by") is not None:
        raise CannotImpersonate("already viewing as someone")
    user = await users_repo.get(user_id)
    if user is None:
        raise UserNotFound(user_id)
    if user.get("role") == UserRole.ADMIN:
        raise CannotImpersonate("can't view as another admin")
    await _record(ImpersonationEvent.STARTED, admin["id"], user_id)
    token = mint_access_token(user["id"], user.get("username"), user["user_type"], impersonated_by=admin["id"])
    return {"user": {**user, "impersonated_by": admin["id"]}, "token": token}


async def stop_impersonation(user: User) -> dict:
    """Back to the admin's own {user, token} session, from a "view as" one (`user`: the viewed-as user, as
    utils/auth resolved it). Raises NotImpersonating, UserNotFound (the admin's gone meanwhile)."""
    admin_id = user.get("impersonated_by")
    if admin_id is None:
        raise NotImpersonating()
    admin = await users_repo.get(admin_id)
    if admin is None:
        raise UserNotFound(admin_id)
    await _record(ImpersonationEvent.STOPPED, admin_id, user["id"])
    return issue_session(admin)
