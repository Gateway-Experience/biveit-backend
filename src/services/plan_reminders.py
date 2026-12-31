# Intentions: what nobody does for us when a plan isn't charged automatically:
#   - its owner hears that the next period is due (send_due_reminders): plans paid by bank transfer only, a card's
#     provider charges it by itself. Four emails, see _REMINDERS.
#   - WE hear when a plan is past its grace period and the site is still up (alert_overdue_plans), whoever took the
#     payment: nothing takes a site down by itself, that's done by hand.
# Each one sent is an event, so it's never sent twice -- and it's told apart by when the plan ran out, so the next period
# gets its own. The event comes after the email: dying in between sends it again, rather than never.
# References: modules/payments/services/access (grace periods), app.py (the sweep).

from datetime import UTC, datetime, timedelta

import pydash

from src.config import settings
from src.constants import SUPPORT_INBOX_EMAILS, UserLanguage
from src.dto.projects import Project
from src.modules import deployments, payments
from src.repositories import events as events_repo
from src.repositories import projects as projects_repo
from src.repositories import users as users_repo
from src.utils.email import send_email
from src.utils.logging import log_error

# When each goes out, from when the plan runs out, earliest first. Grace is payments.GRACE_DAYS: the last one is 2 days
# before that's over.
_REMINDERS = {
    "week_before": timedelta(days=-7),
    "day_before": timedelta(days=-1),
    "due": timedelta(0),
    "last_call": timedelta(days=payments.GRACE_DAYS - 2),
}
# Only plans that got overdue this recently are alerted about: not every old one, the first time this runs.
_OVERDUE_ALERT_DAYS = 3

_EMAIL_COPY = {
    UserLanguage.VI: {
        "before": {
            "subject": "Gói biveit của {project} sẽ hết hạn ngày {ends_on}",
            "text": "Gói dịch vụ cho trang web {project} đã được thanh toán đến hết ngày {ends_on}.\n\n"
            "Để gia hạn, hãy mở dự án và quét mã QR: {link}\n\n"
            "Số tiền: {price} đ. Thanh toán sớm không làm mất ngày sử dụng nào.",
        },
        "after": {
            "subject": "Gói biveit của {project} đã hết hạn",
            "text": "Gói dịch vụ cho trang web {project} đã hết hạn ngày {ends_on}. Trang web vẫn hoạt động, nhưng "
            "có thể bị ngừng sau ngày {grace_ends_on} nếu chưa được gia hạn.\n\n"
            "Để gia hạn, hãy mở dự án và quét mã QR: {link}\n\n"
            "Số tiền: {price} đ.",
        },
    },
    UserLanguage.EN: {
        "before": {
            "subject": "Your biveit plan for {project} runs out on {ends_on}",
            "text": "The plan for {project} is paid until {ends_on}.\n\n"
            "To renew it, open the project and scan the QR code: {link}\n\n"
            "Amount: {price} VND. Paying early doesn't cost you any days.",
        },
        "after": {
            "subject": "Your biveit plan for {project} has run out",
            "text": "The plan for {project} ran out on {ends_on}. The site is still up, but may be taken offline after "
            "{grace_ends_on} if the plan isn't renewed.\n\n"
            "To renew it, open the project and scan the QR code: {link}\n\n"
            "Amount: {price} VND.",
        },
    },
}


def to_due_reminder(ends_at: datetime, now: datetime) -> str | None:
    """[Pure] Which reminder a plan running out at `ends_at` is due, sent or not: only the latest, so catching up after
    an outage doesn't send several at once. None before the first and once the grace period is over."""
    if now >= ends_at + timedelta(days=payments.GRACE_DAYS):
        return None
    return pydash.find_last(list(_REMINDERS), lambda reminder: ends_at + _REMINDERS[reminder] <= now)


async def send_due_reminders(now: datetime | None = None) -> list[int]:
    """Email the owners of the plans that are due a reminder. One that fails is logged and tried again next time.
    Returns the subscriptions emailed about. `now`: for tests. [I/O]"""
    current = now or datetime.now(UTC)
    plans = await payments.find_subscriptions({"product": payments.Product.PLAN})
    due = [
        (plan, reminder)
        for plan in plans
        if plan["provider"] in payments.SEPAY_PROVIDERS and (reminder := to_due_reminder(plan["ends_at"], current))
    ]
    return pydash.compact([await _send_quietly(_send_reminder, plan, reminder) for plan, reminder in due])


async def alert_overdue_plans(now: datetime | None = None) -> list[int]:
    """Tell us about the live sites whose plan just got past its grace period, for someone to take down. Returns the
    subscriptions alerted about. `now`: for tests. [I/O]"""
    current = now or datetime.now(UTC)
    plans = await payments.find_subscriptions({"product": payments.Product.PLAN})
    plans_by_project = pydash.group_by(plans, "target_id")
    overdue = [
        plan
        for project_plans in plans_by_project.values()
        if not any(payments.is_running(plan, current) or payments.is_in_grace(plan, current) for plan in project_plans)
        for plan in project_plans
        if _is_newly_overdue(plan, current)
    ]
    live_ids = await deployments.find_projects_with_active_domain(pydash.uniq(pydash.pluck(overdue, "target_id")))
    return pydash.compact(
        [await _send_quietly(_send_overdue_alert, plan, "overdue") for plan in overdue if plan["target_id"] in live_ids]
    )


def _is_newly_overdue(plan: dict, now: datetime) -> bool:
    """[Pure] Whether a plan that was in effect got past its grace period in the last _OVERDUE_ALERT_DAYS."""
    if plan["status"] in {payments.SubscriptionStatus.PENDING, payments.SubscriptionStatus.REFUNDED}:
        return False
    grace_end = payments.get_grace_end(plan)
    return grace_end <= now < grace_end + timedelta(days=_OVERDUE_ALERT_DAYS)


async def _send_quietly(send, plan: dict, kind: str) -> int | None:
    """Send one, unless it was already."""
    try:
        return plan["id"] if await send(plan, kind) else None
    except Exception as error:
        log_error(error, "a plan email couldn't be sent; the next round tries again", {"subscription_id": plan["id"]})
        return None


async def _send_reminder(plan: dict, reminder: str) -> bool:
    event = _to_event(payments.PaymentEvent.REMINDER_SENT, plan, reminder)
    if await _was_sent(event):
        return False
    user = await users_repo.get(plan["user_id"])
    project = pydash.head(await projects_repo.find({"id": plan["target_id"]}))
    # A guest has no address, and a deleted project nothing to renew.
    if not user or not user["username"] or not project:
        return False
    email = _render_reminder(user["language"], reminder, plan, project)
    await send_email(user["username"], email["subject"], email["text"])
    await events_repo.insert(event)
    return True


def _render_reminder(language: str, reminder: str, plan: dict, project: Project) -> dict:
    """[Pure-ish] {subject, text}, in the user's language (English if we don't have theirs)."""
    copy = _EMAIL_COPY[UserLanguage.VI if language == UserLanguage.VI else UserLanguage.EN]
    template = copy["before" if _REMINDERS[reminder] < timedelta(0) else "after"]
    price = payments.PLANS[payments.Plan(plan["plan"])]["prices"][payments.Currency.VND]
    values = {
        "project": project["name"],
        "ends_on": _to_local_date(plan["ends_at"]),
        "grace_ends_on": _to_local_date(payments.get_grace_end(plan)),
        "price": f"{price:,}".replace(",", "."),
        # ?renew=1: the project page opens the renewal by itself.
        "link": f"{settings.frontend_url}/projects/{project['id']}?renew=1",
    }
    return {key: text.format(**values) for key, text in template.items()}


async def _send_overdue_alert(plan: dict, kind: str) -> bool:
    event = _to_event(payments.PaymentEvent.OVERDUE_ALERTED, plan, kind)
    if await _was_sent(event):
        return False
    project_url = f"{settings.frontend_url}/admin/projects/{plan['target_id']}"
    await send_email(
        SUPPORT_INBOX_EMAILS,
        f"Plan overdue, site still up: project {plan['target_id']}",
        f"The {plan['plan']} plan ({plan['provider']}) ran out and its grace period ended on "
        f"{_to_local_date(payments.get_grace_end(plan))}. The site stays up until someone takes it down.\n\n{project_url}",
    )
    await events_repo.insert(event)
    return True


def _to_event(event_type: str, plan: dict, kind: str) -> dict:
    """[Pure] What says that this one was sent. indirect_object: which one, for which end of the plan."""
    return {
        "type": event_type,
        "subject_type": "user",
        "subject_ref": str(plan["user_id"]),
        "direct_object_type": "subscription",
        "direct_object_ref": str(plan["id"]),
        "indirect_object_type": kind,
        "indirect_object_ref": (plan["ends_at"] or plan["updated_at"]).isoformat(),
        "grouping_type": "project",
        "grouping_ref": str(plan["target_id"]),
    }


async def _was_sent(event: dict) -> bool:
    return bool(
        await events_repo.count(pydash.omit(event, "subject_type", "subject_ref", "grouping_type", "grouping_ref"))
    )


def _to_local_date(moment: datetime) -> str:
    """[Pure] As people in Vietnam write it, on their calendar: 31/12/2026."""
    return moment.astimezone(payments.VIETNAM_TIMEZONE).strftime("%d/%m/%Y")
