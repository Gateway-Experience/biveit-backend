# Contact us tests: a message is saved even when email fails, the open form is capped, and only admins read them.
# `support_requests` gets an in-memory stand-in.

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.constants import (
    MAX_SUPPORT_REQUESTS_PER_HOUR,
    MAX_SUPPORT_REQUESTS_PER_HOUR_PER_IP,
    SUPPORT_INBOX_EMAILS,
    SUPPORT_MESSAGE_MAX_LENGTH,
    UserRole,
)
from src.controllers.admin import router as admin_router
from src.controllers.support_requests import router as support_requests_router
from src.repositories import support_requests as support_requests_repo
from src.services import support_requests as support_service
from src.utils import auth

_ADMIN_ID = 6
_FORM = {"email": "visitor@example.com", "message": "Can you build a booking site for my hotel?"}


@pytest.fixture
def saved_requests(monkeypatch):
    """In-memory support_requests, keeping "only an open one can be ticked off"."""
    rows = []

    async def fake_insert(row):
        saved = {**row, "id": len(rows) + 1, "answered_at": None, "answered_by": None}
        rows.append(saved)
        return saved

    async def fake_count_created(_since, ip_address=None):
        return len([row for row in rows if ip_address is None or row["ip_address"] == ip_address])

    async def fake_find(is_answered, _limit):
        return [row for row in rows if (row["answered_at"] is not None) == is_answered]

    async def fake_mark_answered(request_id, answered_by, answered_at):
        row = next((row for row in rows if row["id"] == request_id and row["answered_at"] is None), None)
        if row is not None:
            row.update({"answered_by": answered_by, "answered_at": answered_at.isoformat()})
        return row

    monkeypatch.setattr(support_requests_repo, "insert", fake_insert)
    monkeypatch.setattr(support_requests_repo, "count_created", fake_count_created)
    monkeypatch.setattr(support_requests_repo, "find", fake_find)
    monkeypatch.setattr(support_requests_repo, "mark_answered", fake_mark_answered)
    return rows


@pytest.fixture
def sent_emails(monkeypatch):
    emails = []

    async def fake_send_email(to, subject, body, reply_to=None):
        emails.append({"to": to, "subject": subject, "body": body, "reply_to": reply_to})

    monkeypatch.setattr(support_service, "send_email", fake_send_email)
    return emails


def _make_form_client(user=None):
    app = FastAPI()
    app.include_router(support_requests_router)
    app.dependency_overrides[auth.get_current_user_optional] = lambda: user
    return TestClient(app)


@pytest.fixture
def form_client():
    return _make_form_client()


def _make_admin_client(role):
    app = FastAPI()
    app.include_router(admin_router)
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": _ADMIN_ID, "role": role}
    return TestClient(app)


def test_a_message_is_saved_and_our_inboxes_are_told(form_client, saved_requests, sent_emails):
    response = form_client.post("/support/requests", json=_FORM)

    assert response.status_code == 200
    assert [row["email"] for row in saved_requests] == [_FORM["email"]]
    assert [email["to"] for email in sent_emails] == [SUPPORT_INBOX_EMAILS]
    # Only their message: the reply quotes the alert, so nothing internal may be in it.
    assert sent_emails[0]["body"] == _FORM["message"]


def test_pressing_reply_on_the_alert_answers_the_sender(form_client, saved_requests, sent_emails):
    form_client.post("/support/requests", json=_FORM)

    assert sent_emails[0]["reply_to"] == _FORM["email"]
    # The sender sees "Re: <subject>", so it mustn't read like an internal note.
    assert sent_emails[0]["subject"] == f"Your biveit message #{saved_requests[0]['id']}"
    assert _FORM["email"] not in sent_emails[0]["subject"]


def test_a_signed_in_sender_gets_their_account_noted(saved_requests, sent_emails):
    _make_form_client({"id": 42}).post("/support/requests", json=_FORM)

    assert saved_requests[0]["user_id"] == 42


def test_a_visitor_has_no_account_noted(form_client, saved_requests, sent_emails):
    form_client.post("/support/requests", json=_FORM)

    assert saved_requests[0]["user_id"] is None


def test_a_failed_email_still_saves_the_message(form_client, saved_requests, monkeypatch):
    async def fail_send_email(*_args, **_kwargs):
        raise OSError("resend is down")

    monkeypatch.setattr(support_service, "send_email", fail_send_email)

    assert form_client.post("/support/requests", json=_FORM).status_code == 200
    assert len(saved_requests) == 1


def test_one_address_is_capped(form_client, saved_requests, sent_emails):
    responses = [
        form_client.post("/support/requests", json=_FORM) for _ in range(MAX_SUPPORT_REQUESTS_PER_HOUR_PER_IP + 1)
    ]

    assert [r.status_code for r in responses[:-1]] == [200] * MAX_SUPPORT_REQUESTS_PER_HOUR_PER_IP
    assert responses[-1].status_code == 429
    assert len(saved_requests) == MAX_SUPPORT_REQUESTS_PER_HOUR_PER_IP
    assert len(sent_emails) == MAX_SUPPORT_REQUESTS_PER_HOUR_PER_IP


def test_address_hopping_hits_the_overall_cap(form_client, saved_requests, sent_emails):
    saved_requests.extend({"ip_address": f"10.0.0.{n}"} for n in range(MAX_SUPPORT_REQUESTS_PER_HOUR))

    assert form_client.post("/support/requests", json=_FORM).status_code == 429
    assert sent_emails == []


@pytest.mark.parametrize(
    "bad_form",
    [
        {**_FORM, "email": "not-an-email"},
        {**_FORM, "email": "a@b.co\nBcc: x@y.co"},
        {**_FORM, "message": "   "},
        {**_FORM, "message": "x" * (SUPPORT_MESSAGE_MAX_LENGTH + 1)},
    ],
)
def test_a_bad_form_is_refused(form_client, saved_requests, sent_emails, bad_form):
    assert form_client.post("/support/requests", json=bad_form).status_code == 422
    assert saved_requests == []
    assert sent_emails == []


@pytest.mark.parametrize("role", [None, "USER"])
def test_only_admins_can_read_or_tick_off(saved_requests, role):
    client = _make_admin_client(role)

    assert client.get("/admin/support-requests").status_code == 403
    assert client.post("/admin/support-requests/1/answered").status_code == 403


def test_ticking_off_moves_it_to_answered_once(form_client, saved_requests, sent_emails):
    form_client.post("/support/requests", json=_FORM)
    client = _make_admin_client(UserRole.ADMIN)

    assert [row["id"] for row in client.get("/admin/support-requests").json()] == [1]
    assert client.post("/admin/support-requests/1/answered").status_code == 200
    assert client.get("/admin/support-requests").json() == []
    assert [row["answered_by"] for row in client.get("/admin/support-requests", params={"answered": True}).json()] == [
        _ADMIN_ID
    ]
    assert client.post("/admin/support-requests/1/answered").status_code == 409
