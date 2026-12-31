# The admin dashboard's endpoints (controllers/admin): admins only -- 401 with nobody logged in, 403 for a
# normal user -- and what they hand back. platform_status, the repo and close_project are faked: what's under
# test is the gate and the wiring.

import pytest
from fastapi.testclient import TestClient

from src.app import create_app
from src.controllers import admin
from src.utils.auth import get_current_user

_ADMIN = {"id": 1, "username": "admin@biveit.com", "user_type": "USER", "role": "ADMIN"}
_USER = {"id": 2, "username": "someone@x.com", "user_type": "USER", "role": None}
_PROJECT = {
    "id": 16,
    "name": "Portfolio",
    "stage": "building",
    "description": None,
    "bootstrap_data": {"description": "A portfolio site"},
    "user_id": 2,
}
_DEVENV = {"busy": False, "preview_url": "https://abc.dev.example.com", "servers": []}
_SECTION = {"title": "Platform", "rows": [{"label": "env", "value": "local"}]}


@pytest.fixture
def services(monkeypatch):
    calls = {"stopped": [], "restored": [], "opened": [], "marked_active": []}

    async def find_projects(criteria):
        return [_PROJECT] if criteria == {"id": 16} else []

    async def get_platform_sections():
        return [_SECTION]

    async def list_projects():
        return [{"id": 16, "name": "Portfolio", "is_running": True}]

    async def get_project_sections(project, conversation_id):
        return [{"title": "Project", "rows": [{"label": "conversation", "value": str(conversation_id)}]}]

    async def close_project(project):
        calls["stopped"] = [*calls["stopped"], project["id"]]
        return {"sessions": {}, "dev_servers": [], "container": True}

    async def get_current_conversation(project_id, user_id):
        return {"id": 13}

    async def get_devenv_status(project, conversation_id):
        return _DEVENV

    async def restore_devenv(project, conversation_id):
        calls["restored"] = [*calls["restored"], (project["id"], conversation_id)]

    async def mark_active(conversation_id):
        calls["marked_active"] = [*calls["marked_active"], conversation_id]

    async def open_project(project):
        calls["opened"] = [*calls["opened"], project["id"]]

    async def is_container_running(project_id):
        return True

    async def get_user_overviews():
        return [{"id": 1, "email": "admin@biveit.com"}]

    async def list_features():
        return [{"key": "FEATURE_SHOW_PRICES", "enabled": False}]

    async def are_purchases_open(currency="usd"):
        return currency == "vnd"

    monkeypatch.setattr(admin.features, "list_features", list_features)
    monkeypatch.setattr(admin.checkouts, "are_purchases_open", are_purchases_open)
    monkeypatch.setattr(admin.projects_repo, "find", find_projects)
    monkeypatch.setattr(admin.user_service, "get_user_overviews", get_user_overviews)
    monkeypatch.setattr(admin.projects_service, "open_project", open_project)
    monkeypatch.setattr(admin.devenv, "is_container_running", is_container_running)
    monkeypatch.setattr(admin.agent_service, "get_current_conversation", get_current_conversation)
    monkeypatch.setattr(admin.agent_service, "restore_devenv", restore_devenv)
    monkeypatch.setattr(admin.activity, "mark_active", mark_active)
    monkeypatch.setattr(admin.devenv, "get_devenv_status", get_devenv_status)
    monkeypatch.setattr(admin.devenv, "has_app", lambda project, conversation_id: True)
    monkeypatch.setattr(admin.platform_status, "get_platform_sections", get_platform_sections)
    monkeypatch.setattr(admin.platform_status, "list_projects", list_projects)
    monkeypatch.setattr(admin.platform_status, "get_project_sections", get_project_sections)
    monkeypatch.setattr(admin.platform_status, "get_server_usage", lambda: {"cpu": {"percent": 12.5}})
    monkeypatch.setattr(admin.projects_service, "close_project", close_project)
    return calls


def _client_as(user):
    app = create_app()
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/admin/server-usage"),
        ("GET", "/api/admin/platform"),
        ("GET", "/api/admin/projects/16"),
        ("POST", "/api/admin/projects/16/stop"),
        ("GET", "/api/admin/users"),
        ("GET", "/api/admin/features"),
    ],
)
def test_only_admins_get_in(method, path, services):
    assert _client_as(None).request(method, path).status_code == 401
    assert _client_as(_USER).request(method, path).status_code == 403
    assert _client_as(_ADMIN).request(method, path).status_code == 200
    assert services["stopped"] == ([16] if path.endswith("/stop") else [])  # only the admin's call got through


def test_the_dashboard_reads(services):
    client = _client_as(_ADMIN)
    assert client.get("/api/admin/server-usage").json() == {"cpu": {"percent": 12.5}}
    assert client.get("/api/admin/platform").json() == {
        "sections": [_SECTION],
        "projects": [{"id": 16, "name": "Portfolio", "is_running": True}],
    }
    assert client.get("/api/admin/users").json() == [{"id": 1, "email": "admin@biveit.com"}]
    detail = client.get("/api/admin/projects/16", params={"conversation": 13}).json()
    assert detail["project"] == {"id": 16, "name": "Portfolio", "stage": "building", "description": "A portfolio site"}
    assert (
        detail["is_running"] is True
        and detail["devenv"] == _DEVENV
        and detail["sections"][0]["rows"][0]["value"] == "13"
    )


def test_switching_a_feature(services, monkeypatch):
    switched = []

    async def set_enabled(key, enabled, admin_id):
        if key != "FEATURE_SHOW_PRICES":
            raise admin.features.UnknownFeature(key)
        switched.append((key, enabled, admin_id))

    monkeypatch.setattr(admin.features, "set_enabled", set_enabled)
    path = "/api/admin/features/FEATURE_SHOW_PRICES"
    assert _client_as(_USER).put(path, json={"enabled": True}).status_code == 403
    client = _client_as(_ADMIN)
    assert client.put(path, json={"enabled": True}).json() == {
        "features": [{"key": "FEATURE_SHOW_PRICES", "enabled": False}],
        "purchases_open": {"usd": False, "vnd": True},
    }
    assert client.put("/api/admin/features/NOPE", json={"enabled": True}).status_code == 404
    assert client.put(path, json={"enabled": "yes"}).status_code == 422
    assert switched == [("FEATURE_SHOW_PRICES", True, 1)]


def test_starting_the_project(services):
    assert _client_as(_ADMIN).post("/api/admin/projects/16/start").status_code == 202
    assert services["opened"] == [16]
    assert _client_as(_ADMIN).post("/api/admin/projects/99/start").status_code == 404
    assert _client_as(_USER).post("/api/admin/projects/16/start").status_code == 403
    assert services["opened"] == [16]


def test_starting_the_dev_servers(services, monkeypatch):
    client = _client_as(_ADMIN)
    response = client.post("/api/admin/projects/16/dev-servers/start")
    assert response.status_code == 202 and services["restored"] == [(16, 13)]
    assert services["marked_active"] == [13]  # restarts the idle clock, or the sweep would stop it again
    assert client.post("/api/admin/projects/99/dev-servers/start").status_code == 404
    assert _client_as(_USER).post("/api/admin/projects/16/dev-servers/start").status_code == 403

    monkeypatch.setattr(admin.devenv, "has_app", lambda project, conversation_id: False)
    response = client.post("/api/admin/projects/16/dev-servers/start")
    assert response.status_code == 409 and response.json()["detail"] == "BUILDING_NOT_STARTED"
    assert services["restored"] == [(16, 13)] and services["marked_active"] == [13]  # nothing to start without an app


def test_an_unknown_project_is_404(services):
    client = _client_as(_ADMIN)
    assert client.get("/api/admin/projects/99").status_code == 404
    assert client.post("/api/admin/projects/99/stop").status_code == 404
    assert services["stopped"] == []


@pytest.fixture
def deploying(services, monkeypatch):
    """The deployments module and the owner's conversation faked; records the domains set and what's deployed."""
    calls = {"domains": [], "deployed": []}

    async def find_projects(criteria):
        return [{**_PROJECT, "user_id": 2}] if criteria == {"id": 16} else []

    async def get_current_conversation(project_id, user_id):
        assert user_id == 2  # as its owner
        return {"id": 13}

    async def set_domains(project, domains):
        calls["domains"] = [*calls["domains"], domains]
        return domains

    async def deploy(project, conversation_id, enforce_cooldown=True):
        assert not enforce_cooldown  # an admin's deploy skips the user cooldown
        calls["deployed"] = [*calls["deployed"], (project["id"], conversation_id)]
        return {"run_id": "r1", "commit": "abc"}

    async def open_project(project):
        calls["opened"] = [*calls["opened"], project["id"]]

    async def is_container_running(project_id):
        return True

    async def get_user_overviews():
        return [{"id": 1, "email": "admin@biveit.com"}]

    monkeypatch.setattr(admin.projects_repo, "find", find_projects)
    monkeypatch.setattr(admin.user_service, "get_user_overviews", get_user_overviews)
    monkeypatch.setattr(admin.projects_service, "open_project", open_project)
    monkeypatch.setattr(admin.devenv, "is_container_running", is_container_running)
    monkeypatch.setattr(admin.agent_service, "get_current_conversation", get_current_conversation)
    monkeypatch.setattr(admin.deployments, "set_domains", set_domains)
    monkeypatch.setattr(admin.deployments, "deploy", deploy)
    monkeypatch.setattr(admin.deployments, "get_default_domain", lambda project: "p16hash.prod.biveitapp.com")
    return calls


def test_deploying_without_a_domain_uses_the_default_one(deploying):
    client = _client_as(_ADMIN)
    response = client.post("/api/admin/projects/16/deployments", json={"domains": []})
    assert response.status_code == 202 and response.json() == {"run_id": "r1", "commit": "abc"}
    response = client.post("/api/admin/projects/16/deployments", json={"domains": ["shop.example.com"]})
    assert response.status_code == 202
    assert deploying["domains"] == [["p16hash.prod.biveitapp.com"], ["shop.example.com"]]
    assert deploying["deployed"] == [(16, 13), (16, 13)]
    assert _client_as(_USER).post("/api/admin/projects/16/deployments", json={"domains": []}).status_code == 403


def test_deploying_without_any_domain_to_use_is_refused(deploying, monkeypatch):
    monkeypatch.setattr(admin.deployments, "get_default_domain", lambda project: None)
    response = _client_as(_ADMIN).post("/api/admin/projects/16/deployments", json={"domains": []})
    assert response.status_code == 400 and response.json()["detail"] == "NO_DOMAIN"
    assert deploying["deployed"] == []


def test_a_domain_another_project_has_is_refused(deploying, monkeypatch):
    async def set_domains(project, domains):
        raise admin.deployments.DomainTaken(domains)

    monkeypatch.setattr(admin.deployments, "set_domains", set_domains)
    response = _client_as(_ADMIN).post("/api/admin/projects/16/deployments", json={"domains": ["shop.example.com"]})
    assert response.status_code == 409 and response.json()["detail"] == "DOMAIN_TAKEN"
    assert deploying["deployed"] == []


def test_setting_a_plan_says_why_it_was_refused_and_fulfils_the_project(services, monkeypatch):
    fulfilled = []

    async def create_admin_plan(project, plan, starts_at, ends_at, admin_id):
        if ends_at <= starts_at:
            raise admin.payments.InvalidPlanPeriod()
        return {"id": 5, "provider": "admin", "plan": plan, "created_at": starts_at, "ends_at": ends_at}

    async def update_admin_plan(project_id, plan, starts_at, ends_at):
        raise admin.payments.PlanNotEditable(project_id)

    async def fulfil(project_id):
        fulfilled.append(project_id)

    monkeypatch.setattr(admin.payments, "create_admin_plan", create_admin_plan)
    monkeypatch.setattr(admin.payments, "update_admin_plan", update_admin_plan)
    monkeypatch.setattr(admin.fulfilment, "fulfil", fulfil)
    client = _client_as(_ADMIN)
    body = {"plan": "yearly", "starts_at": "2026-11-04T00:00:00Z", "ends_at": "2027-11-04T00:00:00Z"}

    created = client.post("/api/admin/projects/16/plan", json=body)
    assert created.status_code == 201 and created.json()["plan"]["provider"] == "admin"
    assert fulfilled == [16]
    backwards = client.post("/api/admin/projects/16/plan", json={**body, "ends_at": "2026-11-01T00:00:00Z"})
    assert backwards.status_code == 400 and backwards.json()["detail"] == "INVALID_PERIOD"
    assert client.put("/api/admin/projects/16/plan", json=body).json()["detail"] == "PLAN_NOT_EDITABLE"
    # No timezone: refused, rather than guessed.
    assert (
        client.post("/api/admin/projects/16/plan", json={**body, "starts_at": "2026-11-04T00:00:00"}).status_code == 422
    )


@pytest.fixture
def conversation_reads(services, monkeypatch):
    """Conversation 13 exists with two messages; its files are refused like a planted symlink would be (the real
    symlink checks are storage's, tested in test_storage)."""

    async def get_conversation(conversation_id):
        return {"id": 13, "project_id": 16} if conversation_id == 13 else None

    async def find_messages(conversation_id):
        row = {"conversation_id": 13, "content": [], "model": None, "stop_reason": None, "usage": None, "meta": {}}
        return [
            {**row, "id": 1, "seq": 1, "role": "user", "created_at": "2026-11-20T10:00:00Z"},
            {**row, "id": 2, "seq": 2, "role": "assistant", "created_at": "2026-11-20T10:00:05Z"},
        ]

    async def get_conversation_file(conversation, path):
        raise admin.agent_service.FileNotAvailable(path)

    monkeypatch.setattr(admin.ai_conversations_repo, "get", get_conversation)
    monkeypatch.setattr(admin.ai_messages_repo, "find", find_messages)
    monkeypatch.setattr(admin.agent_service, "get_conversation_file", get_conversation_file)


def test_reading_any_conversation(conversation_reads):
    client = _client_as(_ADMIN)
    assert [m["seq"] for m in client.get("/api/admin/conversations/13/messages").json()] == [1, 2]
    assert client.get("/api/admin/conversations/99/messages").status_code == 404
    assert _client_as(_USER).get("/api/admin/conversations/13/messages").status_code == 403
    files_url = "/api/admin/conversations/13/files"
    assert client.get(files_url, params={"path": "uploads/../../.env"}).json()["detail"] == "FILE_NOT_FOUND"
    assert _client_as(_USER).get(files_url, params={"path": "uploads/a.png"}).status_code == 403
