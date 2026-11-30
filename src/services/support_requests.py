# Intentions: taking in what people send through Contact us. It's saved first, so nothing gets lost even when email is
# down; the email to our inboxes is only a nudge. Admins read and tick them off at /admin/support.
# The form is open to anyone, so it's capped per address and overall. The overall cap is what protects the table and our
# inboxes from someone hopping between addresses. We never email the address they typed: otherwise the form could be
# used to send mail to strangers.
# References: controllers/support_requests (the form), controllers/admin (the admin side)

from datetime import timedelta

from src.constants import MAX_SUPPORT_REQUESTS_PER_HOUR, MAX_SUPPORT_REQUESTS_PER_HOUR_PER_IP, SUPPORT_INBOX_EMAILS
from src.repositories import support_requests as support_requests_repo
from src.utils.common import utc_now
from src.utils.email import send_email
from src.utils.logging import log_error


class TooManySupportRequests(Exception):
    pass


async def submit(email: str, message: str, ip_address: str, user_id: int | None = None) -> None:
    """Save a request and tell our inboxes. `user_id` is whoever was signed in when it was sent, if anyone. Raises
    TooManySupportRequests when the form's hourly limits are used up."""
    an_hour_ago = utc_now() - timedelta(hours=1)
    is_over_limit = (
        await support_requests_repo.count_created(an_hour_ago, ip_address) >= MAX_SUPPORT_REQUESTS_PER_HOUR_PER_IP
        or await support_requests_repo.count_created(an_hour_ago) >= MAX_SUPPORT_REQUESTS_PER_HOUR
    )
    if is_over_limit:
        raise TooManySupportRequests(f"support form limit reached for {ip_address}")
    support_request = await support_requests_repo.insert(
        {"email": email, "message": message, "ip_address": ip_address, "user_id": user_id}
    )
    await _alert_inboxes(support_request)


def to_reply_subject(support_request_id: int) -> str:
    """[Pure] The subject both the alert and our reply carry. Written for the person who wrote in: pressing Reply on the
    alert sends them "Re: <this>". The admin page's Reply link uses the same words (biveit-frontend AdminSupport.tsx)."""
    return f"Your biveit message #{support_request_id}"


async def _alert_inboxes(support_request: dict) -> None:
    """Email our inboxes about a new request. A failed email mustn't fail the form: the request is already saved.
    Reply-To is the address they typed, so an admin answers with the mail app's own Reply button. That sends nothing by
    itself: a person still chooses to reply, so the form can't be used to mail strangers.
    The body is their message and nothing else: mail apps quote it in the reply, so any note of ours would reach them."""
    try:
        await send_email(
            SUPPORT_INBOX_EMAILS,
            to_reply_subject(support_request["id"]),
            support_request["message"],
            reply_to=support_request["email"],
        )
    except Exception as error:
        log_error(error, meta={"support_request_id": support_request["id"]})
