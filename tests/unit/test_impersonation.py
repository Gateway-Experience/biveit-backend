# An admin's "view as" (services/users/impersonation + its two endpoints): who may be viewed as, the audit events,
# and getting back to the admin's own session. The users repo and the events log are faked.

import jwt
import pytest
from fastapi.testclient import TestClient

from src.app import create_app
from src.constants import ACCESS_TOKEN_COOKIE, ImpersonationEvent
from src.services.users import impersonation
from src.utils import auth

_SECRET = "test-jwt-secret-of-a-realistic-length-0001"
# A full users row: the endpoints hand it back as the User response model, which wants every field.
_ROW = {
    "hash": "h",
    "first_name": None,
    "last_name": None,
    "profile_picture": None,
    "language": "en",
    "platform": "WEB",
    "platform_id": None,
    "tags": [],
    "meta": {},
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
    "deleted_at": None,
    "has_password": True,
}
_ADMIN = {**_ROW, "id": 1, "username": "admin@biveit.com", "user_type": "USER", "role": "ADMIN"}
_OTHER_ADMIN = {**_ROW, "id": 3, "username": "other@biveit.com", "user_type": "USER", "role": "ADMIN"}
_USER = {**_ROW, "id": 2, "username": "someone@x.com", "user_type": "USER", "role": None}


@pytest.fixture
def recorded(monkeypatch):
    monkeypatch.setattr(auth.settings, "jwt_secret", _SECRET)
    records = {user["id"]: user for user in [_ADMIN, _OTHER_ADMIN, _USER]}
    events = []

    async def get_user(user_id):
        return records.get(user_id)

    async def insert_event(event):
        events.append(event)  # test double: collecting what was logged
        return event

    monkeypatch.setattr(impersonation.users_repo, "get", get_user)
    monkeypatch.setattr(auth.users, "get", get_user)
    monkeypatch.setattr(impersonation.events_repo, "insert", insert_event)
    return events


def _token_from(response):
    return response.cookies.get(ACCESS_TOKEN_COOKIE)


def test_an_admin_views_as_a_user_and_comes_back(recorded):
    client = TestClient(create_app())
    client.cookies.set(ACCESS_TOKEN_COOKIE, auth.mint_access_token(1, "admin@biveit.com", "USER"))

    started = client.post("/api/admin/users/2/impersonate")
    assert started.status_code == 200 and started.json()["id"] == 2 and started.json()["impersonated_by"] == 1
    claims = jwt.decode(_token_from(started), _SECRET, algorithms=["HS256"])
    assert claims["sub"] == "2" and claims["act"] == {"sub": "1"}

    client.cookies.set(ACCESS_TOKEN_COOKIE, _token_from(started))
    me = client.get("/api/me").json()
    assert me["id"] == 2 and me["impersonated_by"] == 1
    # The user's session can't reach the admin dashboard, even with an admin behind it.
    assert client.get("/api/admin/users").status_code == 403

    stopped = client.post("/api/auth/impersonation/stop")
    assert stopped.status_code == 200 and stopped.json()["id"] == 1 and "impersonated_by" not in stopped.json()
    assert "act" not in jwt.decode(_token_from(stopped), _SECRET, algorithms=["HS256"])
    assert [(event["type"], event["subject_ref"], event["direct_object_ref"]) for event in recorded] == [
        (ImpersonationEvent.STARTED, "1", "2"),
        (ImpersonationEvent.STOPPED, "1", "2"),
    ]


def test_who_can_be_viewed_as(recorded):
    client = TestClient(create_app())
    client.cookies.set(ACCESS_TOKEN_COOKIE, auth.mint_access_token(1, "admin@biveit.com", "USER"))
    assert client.post("/api/admin/users/3/impersonate").json() == {"detail": "CANNOT_IMPERSONATE"}
    assert client.post("/api/admin/users/99/impersonate").status_code == 404
    client.cookies.set(ACCESS_TOKEN_COOKIE, auth.mint_access_token(2, "someone@x.com", "USER"))
    assert client.post("/api/admin/users/1/impersonate").status_code == 403
    assert recorded == []


def test_stopping_from_a_normal_session(recorded):
    client = TestClient(create_app())
    client.cookies.set(ACCESS_TOKEN_COOKIE, auth.mint_access_token(2, "someone@x.com", "USER"))
    response = client.post("/api/auth/impersonation/stop")
    assert response.status_code == 409 and response.json() == {"detail": "NOT_IMPERSONATING"}


async def test_no_viewing_as_from_inside_a_view_as(recorded):
    with pytest.raises(impersonation.CannotImpersonate):
        await impersonation.start_impersonation({**_USER, "impersonated_by": 1}, 2)
