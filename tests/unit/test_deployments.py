# Deployment tests (modules/deployments): the retry / rollback flow and its log, folding the log into a history,
# reading the workspace's repo, what the site's container gets, the build context, the prod env, and the
# nginx/certbot commands. Docker, git, certbot, Redis and the events table are faked; the real thing is
# checked by hand (docs/plans/deployments.md).

import io
import os
import subprocess
import tarfile
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.config import settings
from src.modules import deployments
from src.modules.deployments.constants import DEPLOYMENT_ATTEMPTS, DeploymentEvent
from src.modules.deployments.services import containers, environment, images, sites, sources
from src.modules.deployments.services import deployments as deployment_service
from src.services.devenv import templates as devenv_templates
from src.utils import nginx

_PROJECT = {"id": 42, "hash": "p42hash", "user_id": 7, "user_hash": "u7hash", "meta": {}}
_BOILERPLATE_CHECKOUT = Path(__file__).resolve().parents[3] / "biveit-boilerplate"


@pytest.fixture(autouse=True)
def _settings(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "env", "dev")
    monkeypatch.setattr(settings, "project_secret_seed", "seed-for-tests")


# --- the retry / rollback flow ---


_LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def log(monkeypatch):
    """Records the deployment log (events), the lock, domain setups and the active domain, without Postgres or
    Redis; no waiting between attempts. `state["fail"]` maps a commit (or a domain) to how many of its
    ensure_release calls fail (-1 = all)."""
    state = {
        "events": [], "released": [], "fail": {}, "lock_held": False, "active": "old.com", "on": [], "redis": {},
        "not_ready": set(), "error": RuntimeError, "operations": {}, "removed": 0,
    }  # fmt: skip

    async def insert(event):
        state["events"] = [*state["events"], {**event, "created_at": datetime.now(UTC)}]
        return event

    async def find(criteria):
        return [event for event in state["events"] if all(event.get(key) == value for key, value in criteria.items())]

    async def check_domain_ready(project, domain):
        if domain in state["not_ready"]:
            raise deployment_service.sites.DomainNotReady(f"{domain}'s DNS records aren't found")

    async def ensure_release(project, conversation_id, commit, domain):
        state["released"] = [*state["released"], commit]
        state["on"] = [*state["on"], domain]
        broken = commit if state["fail"].get(commit) else domain if state["fail"].get(domain) else None
        if broken:
            state["fail"] = {**state["fail"], broken: state["fail"][broken] - 1}
            raise state["error"](f"{broken} broke")

    async def get_active_domain(project):
        return state["active"]

    async def get_site_domains(project):
        # The active domain became active long ago, unless something's activated it during the test.
        return (
            [{"domain": state["active"], "activated_at": state.get("active_since", _LONG_AGO)}]
            if state["active"]
            else []
        )

    async def activate(project_id, domain):
        state["active"], state["active_since"] = domain, datetime.now(UTC)

    async def set_value(key, value, ttl):
        state["redis"] = {**state["redis"], key: value}

    async def get_value(key):
        return state["redis"].get(key)

    async def flag_exists(key):
        return key in state["redis"]

    async def start_operation(value):
        operation_id = uuid.uuid4()
        state["operations"] = {
            **state["operations"],
            operation_id: [{"id": 1, "created_at": datetime.now(UTC), "value": value}],
        }
        return operation_id

    async def record_operation(operation_id, value):
        events = state["operations"][operation_id]
        state["operations"] = {
            **state["operations"],
            operation_id: [*events, {"id": len(events) + 1, "created_at": datetime.now(UTC), "value": value}],
        }

    async def get_operation_events(operation_id):
        return state["operations"].get(operation_id, [])

    async def remove_site_container(project_id):
        state["removed"] += 1

    async def no_sleep(seconds):
        pass

    async def nothing(*args):
        pass

    async def delete(key):
        state["redis"] = {name: value for name, value in state["redis"].items() if name != key}
        if key == deployment_service._get_lock_key(42):
            state["lock_held"] = False

    monkeypatch.setattr(deployment_service.events_repo, "insert", insert)
    monkeypatch.setattr(deployment_service.long_running_ops, "start", start_operation)
    monkeypatch.setattr(deployment_service.long_running_ops, "record", record_operation)
    monkeypatch.setattr(deployment_service.long_running_ops, "get_events", get_operation_events)
    monkeypatch.setattr(deployment_service.events_repo, "find", find)
    monkeypatch.setattr(deployment_service.sites, "check_domain_ready", check_domain_ready)
    monkeypatch.setattr(deployment_service.redis, "flag_exists", flag_exists)
    monkeypatch.setattr(deployment_service, "ensure_release", ensure_release)
    monkeypatch.setattr(deployment_service.containers, "remove_site_container", remove_site_container)
    monkeypatch.setattr(deployment_service.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(deployment_service.images, "prune_images", nothing)
    monkeypatch.setattr(deployment_service.redis, "delete", delete)
    monkeypatch.setattr(deployment_service.redis, "set_value", set_value)
    monkeypatch.setattr(deployment_service.redis, "get_value", get_value)
    monkeypatch.setattr(deployment_service.sites, "get_active_domain", get_active_domain)
    monkeypatch.setattr(deployment_service.sites, "get_site_domains", get_site_domains)
    monkeypatch.setattr(deployment_service.site_domains_repo, "activate", activate)
    monkeypatch.setattr(deployment_service, "log_error", lambda *args, **kwargs: None)
    return state


def _types(state):
    return [(event["type"], event["direct_object_ref"]) for event in state["events"]]


async def test_a_deployment_retries_through_transient_failures(log):
    log["fail"] = {"new": 2}
    await deployment_service._roll_out(_PROJECT, 9, "run1", "new", "old", None)
    assert log["released"] == ["new", "new", "new"]
    assert _types(log) == [
        (DeploymentEvent.ATTEMPT_FAILED, "new"),
        (DeploymentEvent.ATTEMPT_FAILED, "new"),
        (DeploymentEvent.SUCCEEDED, "new"),
    ]
    assert [event["value"]["attempt"] for event in log["events"][:2]] == [1, 2]


async def test_a_deployment_that_never_comes_up_rolls_back_to_what_was_live(log):
    log["fail"] = {"new": -1}
    await deployment_service._roll_out(_PROJECT, 9, "run1", "new", "old", None)
    assert log["released"] == ["new"] * DEPLOYMENT_ATTEMPTS + ["old"]
    assert _types(log)[-1] == (DeploymentEvent.ROLLED_BACK, "old")
    assert "new broke" in log["events"][-1]["value"]["error"]
    assert all(event["grouping_ref"] == "run1" and event["subject_ref"] == "42" for event in log["events"])


async def test_a_first_deployment_that_fails_has_nothing_to_roll_back_to(log):
    log["fail"] = {"new": -1}
    await deployment_service._roll_out(_PROJECT, 9, "run1", "new", None, None)
    assert log["released"] == ["new"] * DEPLOYMENT_ATTEMPTS
    assert _types(log)[-1] == (DeploymentEvent.FAILED, "new")
    # Nothing's live then: its container goes, so a retry deploys instead of switching a broken site's domain.
    assert log["removed"] == 1


async def test_a_failed_redeploy_of_the_live_commit_leaves_its_container(log):
    log["fail"] = {"live1": -1}
    await deployment_service._roll_out(_PROJECT, 9, "run1", "live1", "live1", None)
    assert _types(log)[-1] == (DeploymentEvent.FAILED, "live1") and log["removed"] == 0


async def test_a_failed_rollback_is_logged_as_failed_and_the_lock_still_goes(log):
    log["fail"] = {"new": -1, "old": -1}
    log["lock_held"] = True
    await deployment_service._roll_out(_PROJECT, 9, "run1", "new", "old", None)
    assert _types(log)[-1] == (DeploymentEvent.FAILED, "old")
    assert log["lock_held"] is False


async def test_a_code_deployment_serves_the_active_domain(log):
    await deployment_service._roll_out(_PROJECT, 9, "run1", "new", "old", None)
    assert log["on"] == ["old.com"] and log["active"] == "old.com"


async def _first_release(log, domain):
    """A first release on `domain`, as deploy would start it (its STARTED event) and roll it out."""
    await deployment_service._record(DeploymentEvent.STARTED, _PROJECT, "run1", "new", {"domain": domain})
    await deployment_service._roll_out(_PROJECT, 9, "run1", "new", None, domain)


async def test_the_first_release_on_a_domain_makes_it_active_once_its_up(log):
    log["active"] = None
    await _first_release(log, "shop.com")
    assert log["on"] == ["shop.com"] and log["active"] == "shop.com"


async def test_a_first_release_that_fails_leaves_no_active_domain_and_says_why(log):
    log["active"], log["fail"] = None, {"shop.com": -1}
    await _first_release(log, "shop.com")
    assert log["active"] is None and log["on"] == ["shop.com"] * DEPLOYMENT_ATTEMPTS
    failure = (await deployment_service.get_activation(_PROJECT))["failure"]
    assert (failure["domain"], failure["cause"]) == ("shop.com", "release") and "shop.com broke" in failure["error"]


async def test_a_first_release_on_a_domain_without_its_records_fails_at_once(log):
    log["active"], log["not_ready"] = None, {"mine.com"}
    await _first_release(log, "mine.com")
    # No build, no certificate attempt, no tries.
    assert log["released"] == [] and log["active"] is None
    assert (await deployment_service.get_activation(_PROJECT))["failure"]["cause"] == "dns"


async def test_a_certificate_failure_says_so(log):
    log["active"], log["fail"], log["error"] = None, {"shop.com": -1}, deployment_service.sites.SiteSetupFailed
    await _first_release(log, "shop.com")
    assert (await deployment_service.get_activation(_PROJECT))["failure"]["cause"] == "certificate"


async def test_the_domain_being_set_up_is_the_locks_value(log):
    log["redis"] = {deployment_service._get_lock_key(42): "shop.com"}
    assert (await deployment_service.get_activation(_PROJECT))["domain"] == "shop.com"
    log["redis"] = {deployment_service._get_lock_key(42): ""}  # a code deployment
    assert (await deployment_service.get_activation(_PROJECT))["domain"] is None


async def _switch(log, domain):
    """A switch to `domain` on the live site ("live1"), as activate_domain would start it (its operation, the lock)
    and run it. Returns how it went (get_domain_switch)."""
    operation_id = await deployment_service.long_running_ops.start(
        {"kind": "domain_switch", "project_id": 42, "domain": domain, "commit": "live1"}
    )
    log["lock_held"] = True
    await deployment_service._switch_domain(_PROJECT, 9, "live1", domain, operation_id)
    return await deployments.get_domain_switch(_PROJECT, operation_id)


async def test_switching_domains_sets_the_new_one_up_then_makes_it_active_no_deployment(log):
    log["fail"] = {"new.com": 2}  # two tries fail, the third works
    switch = await _switch(log, "new.com")
    assert log["on"] == ["new.com"] * 3 and set(log["released"]) == {"live1"}
    assert log["active"] == "new.com" and log["events"] == [] and log["lock_held"] is False
    assert (switch["domain"], switch["state"], switch["error"]) == ("new.com", "succeeded", None)


async def test_a_failed_switch_keeps_the_old_domain_active_and_puts_its_setup_back(log):
    log["fail"] = {"new.com": -1}
    switch = await _switch(log, "new.com")
    assert log["active"] == "old.com" and log["on"] == ["new.com"] * DEPLOYMENT_ATTEMPTS + ["old.com"]
    assert (switch["state"], switch["cause"]) == ("failed", "release") and "new.com broke" in switch["error"]
    # Told through its operation only: no deployment, and nothing the status or fulfilment decides from.
    assert log["events"] == [] and log["lock_held"] is False
    assert (await deployment_service.get_activation(_PROJECT))["failure"] is None


async def test_a_switch_to_a_domain_without_its_records_fails_at_once(log):
    log["not_ready"] = {"new.com"}
    switch = await _switch(log, "new.com")
    assert log["on"] == ["old.com"]  # only the old one's setup, put back
    assert (switch["state"], switch["cause"]) == ("failed", "dns")


def _switch_events(project_id=42, outcome=None, started_at=_LONG_AGO):
    started = {
        "id": 1,
        "created_at": started_at,
        "value": {"kind": "domain_switch", "project_id": project_id, "domain": "new.com"},
    }
    return [started, *([{"id": 2, "created_at": started_at, "value": outcome}] if outcome else [])]


def test_a_switch_without_an_outcome_is_running_until_its_deadline_then_interrupted():
    operation_id, now = uuid.uuid4(), datetime.now(UTC)
    running = deployment_service._fold_domain_switch(_PROJECT, operation_id, _switch_events(started_at=now), now)
    assert running["state"] == "running"
    late = now + timedelta(minutes=16)
    assert (
        deployment_service._fold_domain_switch(_PROJECT, operation_id, _switch_events(started_at=now), late)["state"]
        == "interrupted"
    )


def test_another_projects_operation_isnt_a_switch_of_this_one():
    operation_id, now = uuid.uuid4(), datetime.now(UTC)
    assert deployment_service._fold_domain_switch(_PROJECT, operation_id, _switch_events(project_id=7), now) is None
    assert deployment_service._fold_domain_switch(_PROJECT, operation_id, [], now) is None


@pytest.fixture
def deploy_world(monkeypatch, log):
    """deploy()'s surroundings: an app in the workspace, the dev container, the repo (`commit`) and docker
    (`live`) faked; the lock is a flag; the background half only recorded."""

    async def nothing(*args):
        pass

    async def set_if_absent(key, ttl, value="1"):
        if log["lock_held"]:
            return False
        log["lock_held"] = True
        log["redis"] = {**log["redis"], key: value}
        return True

    async def commit_workspace(project, conversation_id):
        if log.get("commit_fails"):
            raise RuntimeError("git broke")
        return "c0ffee"

    async def get_live_release(project_id):
        return log.get("live", {"commit": "old", "deployed_at": "then", "running": True})

    monkeypatch.setattr(deployment_service.devenv, "has_app", lambda project, conversation_id: True)
    monkeypatch.setattr(deployment_service.devenv, "ensure_workspace", nothing)
    monkeypatch.setattr(deployment_service.devenv, "ensure_container", nothing)
    monkeypatch.setattr(deployment_service.sources, "commit_workspace", commit_workspace)
    monkeypatch.setattr(deployment_service.containers, "get_live_release", get_live_release)
    monkeypatch.setattr(deployment_service.redis, "set_if_absent", set_if_absent)
    monkeypatch.setattr(deployment_service, "spawn", lambda coro: log.update(spawned=True) or coro.close())

    async def get_cooldown_until(project):
        return log.get("cooldown_until")

    monkeypatch.setattr(deployment_service, "get_cooldown_until", get_cooldown_until)


async def test_deploy_pins_a_commit_and_hands_the_rest_to_the_background(deploy_world, log):
    result = await deployments.deploy(_PROJECT, 9)
    assert result["commit"] == "c0ffee" and log["spawned"]
    assert _types(log) == [(DeploymentEvent.STARTED, "c0ffee")]
    assert log["events"][0]["value"] == {"previous_commit": "old", "domain": None}
    with pytest.raises(deployments.DeploymentInProgress):
        await deployments.deploy(_PROJECT, 9)


async def test_setting_a_domain_up_with_nothing_live_is_a_full_deployment_on_it(deploy_world, log):
    # E.g. "Try again" after a first release that never came up (its container was taken down): a build, not a switch.
    log["live"] = None
    assert await deployments.activate_domain(_PROJECT, 9, "shop.com") is None
    assert _types(log) == [(DeploymentEvent.STARTED, "c0ffee")]
    assert log["events"][0]["value"] == {"previous_commit": None, "domain": "shop.com"}


async def test_deploy_lets_go_of_the_lock_when_it_cant_even_start(deploy_world, log):
    log["commit_fails"] = True
    with pytest.raises(RuntimeError, match="git broke"):
        await deployments.deploy(_PROJECT, 9)
    assert log["lock_held"] is False and not log["events"]


async def test_there_is_nothing_to_deploy_before_the_app_exists(deploy_world, monkeypatch):
    monkeypatch.setattr(deployment_service.devenv, "has_app", lambda project, conversation_id: False)
    with pytest.raises(deployments.NothingToDeploy):
        await deployments.deploy(_PROJECT, 9)


async def test_a_user_waits_out_the_cooldown_but_the_platform_doesnt(deploy_world, log):
    log["cooldown_until"] = datetime.now(UTC) + timedelta(minutes=3)
    with pytest.raises(deployments.DeploymentCooldown):
        await deployments.deploy(_PROJECT, 9)
    assert not log["events"]
    assert (await deployments.deploy(_PROJECT, 9, enforce_cooldown=False))["commit"] == "c0ffee"


@pytest.mark.parametrize(("minutes_ago", "waits"), [(2, True), (6, False)])
async def test_the_cooldown_runs_from_the_last_deployment_start(monkeypatch, minutes_ago, waits):
    started_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)

    async def find(criteria):
        assert criteria["type"] == DeploymentEvent.STARTED
        return [{"created_at": started_at - timedelta(hours=1)}, {"created_at": started_at}]

    monkeypatch.setattr(deployment_service.events_repo, "find", find)
    until = await deployment_service.get_cooldown_until(_PROJECT)
    assert (until == started_at + timedelta(minutes=5)) if waits else until is None


# --- the history ---


def _event(event_type, run_id, commit, minute, value=None):
    return {
        "type": event_type,
        "grouping_ref": run_id,
        "direct_object_ref": commit,
        "created_at": datetime(2026, 10, 26, tzinfo=UTC) + timedelta(minutes=minute),
        "value": value or {},
    }


async def test_the_history_folds_each_run_newest_first(monkeypatch):
    events = [
        _event(DeploymentEvent.STARTED, "r1", "a", 0),
        _event(DeploymentEvent.SUCCEEDED, "r1", "a", 1),
        _event(DeploymentEvent.STARTED, "r2", "b", 2),
        _event(DeploymentEvent.ATTEMPT_FAILED, "r2", "b", 3, {"attempt": 1, "error": "boom"}),
        _event(DeploymentEvent.ROLLED_BACK, "r2", "a", 4, {"error": "boom"}),
        _event(DeploymentEvent.STARTED, "r3", "c", 5),
    ]

    async def find(criteria):
        assert criteria == {"subject_type": "project", "subject_ref": "42", "grouping_type": "deployment"}
        return events

    async def not_deploying(key):
        return False

    monkeypatch.setattr(deployment_service.events_repo, "find", find)
    monkeypatch.setattr(deployment_service.redis, "flag_exists", not_deploying)
    newest, rolled_back, succeeded = await deployments.list_deployments(_PROJECT)
    assert (newest["id"], newest["outcome"], newest["finished_at"]) == ("r3", "interrupted", None)
    assert (rolled_back["commit"], rolled_back["outcome"], rolled_back["live_commit"]) == ("b", "rolled_back", "a")
    assert rolled_back["attempts"][0]["error"] == "boom" and rolled_back["error"] == "boom"
    assert (succeeded["outcome"], succeeded["live_commit"]) == ("succeeded", "a")


def test_a_run_still_going_is_running_and_a_failed_one_leaves_nothing_live():
    running = deployment_service._fold_deployment([_event(DeploymentEvent.STARTED, "r", "a", 0)], True)
    assert running["outcome"] == "running"
    failed = deployment_service._fold_deployment(
        [_event(DeploymentEvent.STARTED, "r", "a", 0), _event(DeploymentEvent.FAILED, "r", "a", 1, {"error": "x"})],
        False,
    )
    assert (failed["outcome"], failed["live_commit"], failed["error"]) == ("failed", None, "x")


# --- the workspace's repo ---


@pytest.fixture
def repo(monkeypatch):
    state = {"running": True, "output": ""}

    async def is_container_running(project_id):
        return state["running"]

    async def run_in_container(project_id, argv, cwd=None, user=None, env=None, timeout_seconds=600):
        state["ran"] = (argv, cwd, env)
        return state["output"]

    monkeypatch.setattr(sources.devenv, "is_container_running", is_container_running)
    monkeypatch.setattr(sources.devenv, "run_in_container", run_in_container)
    return state


async def test_changes_since_a_commit_are_a_new_head_or_anything_uncommitted(repo):
    repo["output"] = "abc\n"
    assert await sources.has_changes_since(_PROJECT, 9, "abc") is False
    assert repo["ran"][1] == "/project/9"
    assert await sources.has_changes_since(_PROJECT, 9, "def") is True
    repo["output"] = "abc\n M backend/main.py\n"
    assert await sources.has_changes_since(_PROJECT, 9, "abc") is True
    repo["output"] = ""  # no repo yet
    assert await sources.has_changes_since(_PROJECT, 9, "abc") is True
    assert await sources.has_changes_since(_PROJECT, 9, None) is True


async def test_changes_are_unknown_while_the_dev_container_sleeps(repo):
    repo["running"] = False
    assert await sources.has_changes_since(_PROJECT, 9, "abc") is None


async def test_committing_the_workspace_returns_the_commit_and_leaves_the_repos_config_alone(repo):
    repo["output"] = "[main 1a2b3c] Deploy\n1a2b3c4d\n"
    assert await sources.commit_workspace(_PROJECT, 9) == "1a2b3c4d"
    argv, cwd, env = repo["ran"]
    assert cwd == "/project/9" and env["GIT_COMMITTER_NAME"] == "biveit"
    assert "git config" not in argv[-1]


# --- downloading the code ---


def _git(repo, *args):
    """git in `repo`, as a throwaway identity; its output."""
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args]
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout


def test_the_code_download_is_the_apps_now_without_deps_or_envs_and_leaves_the_repo_alone(tmp_path):
    """The real archive script, with real git, on a workspace-shaped folder (no container needed for this)."""
    files = {
        "backend/main.py": "print('hi')",
        "backend/.gitignore": ".env\n.env.local*\n.venv\n",
        "backend/.env.local": "JWT_SECRET=dev-secret",
        "backend/.env.example": "JWT_SECRET=",
        "backend/.venv/lib.py": "dependency",
        "frontend/src/App.tsx": "export default 1",
        "frontend/.gitignore": "node_modules\ndist\n",
        "frontend/.env": "VITE_API_BASE_URL=/api",
        "frontend/node_modules/react/index.js": "dependency",
        "frontend/dist/index.html": "build output",
        "artifacts/spec.md": "the spec",
    }
    for relative_path, content in files.items():
        (tmp_path / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative_path).write_text(content)
    os.symlink("/etc/passwd", tmp_path / "backend" / "leak")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "backend/main.py")
    _git(tmp_path, "commit", "-q", "-m", "first")
    head_before, status_before = _git(tmp_path, "rev-parse", "HEAD"), _git(tmp_path, "status", "--porcelain")

    result = subprocess.run(
        ["sh", "-c", sources._ARCHIVE_SCRIPT, "sh", "cozy-bakery"], cwd=tmp_path, capture_output=True, check=True
    )
    with zipfile.ZipFile(io.BytesIO(result.stdout)) as archive:
        names = sorted(name for name in archive.namelist() if not name.endswith("/"))
        assert names == [
            "cozy-bakery/backend/.env.example",
            "cozy-bakery/backend/.gitignore",
            "cozy-bakery/backend/leak",
            "cozy-bakery/backend/main.py",
            "cozy-bakery/frontend/.gitignore",
            "cozy-bakery/frontend/src/App.tsx",
        ]
        # A link goes in as a link (its target, as text) -- never what it points at.
        assert archive.read("cozy-bakery/backend/leak") == b"/etc/passwd"
    assert _git(tmp_path, "rev-parse", "HEAD") == head_before
    assert _git(tmp_path, "status", "--porcelain") == status_before
    assert not list((tmp_path / ".git").glob("biveit-download-*"))


def test_the_download_folder_is_named_after_the_project_in_plain_ascii():
    assert sources.to_code_folder_name({**_PROJECT, "name": "  Cozy Bakery & Café!  "}) == "cozy-bakery-caf"
    assert sources.to_code_folder_name({**_PROJECT, "name": "Tiệm bánh"}) == "ti-m-b-nh"
    assert sources.to_code_folder_name({**_PROJECT, "name": "!!!"}) == "project-42"


async def test_there_is_nothing_to_download_before_the_app_exists(monkeypatch):
    monkeypatch.setattr(sources.devenv, "has_app", lambda project, conversation_id: False)
    with pytest.raises(deployments.NothingToDownload):
        await deployments.archive_workspace({**_PROJECT, "name": "x"}, 3)


# --- the site's container ---


def test_a_sites_port_comes_from_the_port_plan(monkeypatch):
    assert containers.get_site_port(42) == 24042  # a server's: 24000 + id
    monkeypatch.setattr(settings, "site_port_base", 12000)
    monkeypatch.setattr(settings, "project_port_slots", 1000)
    assert containers.get_site_port(1042) == 12042  # the local plan's: 12000 + id % 1000


def test_a_site_container_gets_no_host_folder_and_publishes_on_localhost_only():
    argv = containers._to_run_argv(_PROJECT, "biveit-dev-site-42:abc", "abc", ["JWT_SECRET", "MONGO_URI"])
    assert [option for option in argv if option.startswith("--volume=")] == ["--volume=biveit-dev-site-42-data:/data"]
    assert [option for option in argv if option.startswith("--publish=")] == ["--publish=127.0.0.1:24042:8080"]
    assert {"--init", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--restart=unless-stopped"} <= set(argv)
    assert "--label=biveit.commit=abc" in argv and argv[-1] == "biveit-dev-site-42:abc"
    assert not [option for option in argv if "privileged" in option or "docker.sock" in option]
    # Env vars by name only: their values never reach the command line.
    assert argv[argv.index("--env") + 1] == "JWT_SECRET" and not [
        option for option in argv if "=" in option and "SECRET" in option
    ]


# --- the build ---


def _tar(entries):
    """A tar archive of (name, kind, payload): kind "file" (payload = content) or "symlink" (payload = target)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, kind, payload in entries:
            info = tarfile.TarInfo(name)
            if kind == "symlink":
                info.type, info.linkname = tarfile.SYMTYPE, payload
                archive.addfile(info)
            else:
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def test_the_apps_go_into_the_build_container_owned_by_its_user_with_links_left_as_links():
    archive = images._to_build_archive(
        _tar([("backend/main.py", "file", b"app"), ("backend/leak", "symlink", "/etc/passwd")])
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as packed:
        members = {member.name: member for member in packed.getmembers()}
        assert list(members) == ["app", "app/backend/main.py", "app/backend/leak"]
        assert members["app"].isdir() and {(m.uid, m.gid) for m in members.values()} == {(10001, 10001)}
        assert packed.extractfile("app/backend/main.py").read() == b"app"
        assert members["app/backend/leak"].issym() and members["app/backend/leak"].linkname == "/etc/passwd"


def test_the_build_container_is_sandboxed_like_a_dev_container():
    argv = images._to_build_argv("biveit-dev-site-42-build")
    assert {"--init", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--network=biveit-projects"} <= set(argv)
    assert "--user=10001:10001" in argv and "--memory=2g" in argv and "--memory-swap=2g" in argv
    assert not [option for option in argv if option.startswith(("--volume", "--mount", "--publish", "--privileged"))]
    assert argv[-3:-1] == ["bash", "-c"] and "npm run build" in argv[-1]


async def test_a_failed_build_still_cleans_up_its_container_and_image(monkeypatch):
    state = {"ran": []}

    async def fake_run_command(argv, cwd=None, input_text=None, timeout_seconds=600, env=None):
        state["ran"] = [*state["ran"], argv]
        if argv[:2] == ["docker", "start"]:
            raise images.CommandFailed("npm ci exited 1")
        return ""

    async def nothing():
        pass

    monkeypatch.setattr(images, "run_command", fake_run_command)
    monkeypatch.setattr(images.devenv, "ensure_network", nothing)
    with pytest.raises(images.CommandFailed):
        await images.build_image(42, "biveit-dev-site-42:abc", _tar([("backend/main.py", "file", b"app")]))
    assert [argv[:3] for argv in state["ran"]] == [
        ["docker", "rm", "--force"],
        ["docker", "create", "--name=biveit-dev-site-42-build"],
        ["docker", "cp", "-"],
        ["docker", "start", "--attach"],
        ["docker", "rm", "--force"],
        ["docker", "image", "rm"],
    ]
    assert state["ran"][-1] == ["docker", "image", "rm", "biveit-dev-site-42-build:abc"]


# --- the prod env ---


@pytest.mark.skipif(
    not _BOILERPLATE_CHECKOUT.is_dir(), reason="needs the biveit-boilerplate checkout next to this repo"
)
def test_the_prod_env_has_its_own_secrets_and_database(monkeypatch):
    monkeypatch.setattr(settings, "boilerplate_dir", str(_BOILERPLATE_CHECKOUT))
    monkeypatch.setattr(settings, "project_mongo_host", "10.213.0.1:27017")
    site_env = environment.render_site_env(_PROJECT, ["https://shop.example.com"])
    dev_env = devenv_templates.render_template_file(str(_BOILERPLATE_CHECKOUT / "backend/.env.local.tmpl"), _PROJECT, 9)
    assert site_env["ENV"] == "prod" and site_env["API_RELOAD"] == "false" and site_env["API_PORT"] == "8000"
    assert site_env["MONGO_DB"] == "db_project_42" and site_env["MONGO_URI"].startswith("mongodb://site_42:")
    assert site_env["CORS_ALLOWED_ORIGINS"] == "https://shop.example.com"
    assert site_env["JWT_SECRET"] and site_env["JWT_SECRET"] not in dev_env
    assert site_env["ADMIN_TOKEN"] not in dev_env


# --- domains, nginx and certificates ---


async def test_domains_are_normalized_and_anything_else_refused(monkeypatch):
    state = {"replaced": [], "activated": []}

    async def replace(project_id, domains):
        state["replaced"] = [*state["replaced"], (project_id, domains)]

    async def activate(project_id, domain):
        state["activated"] = [*state["activated"], domain]
        return True

    monkeypatch.setattr(sites.site_domains_repo, "replace", replace)
    monkeypatch.setattr(sites.site_domains_repo, "activate", activate)
    assert await deployments.set_domains(_PROJECT, [" Shop.Example.com. ", "shop.example.com", "www.shop.io"]) == [
        "shop.example.com",
        "www.shop.io",
    ]
    assert state["replaced"] == [(42, ["shop.example.com", "www.shop.io"])]
    assert state["activated"] == ["shop.example.com"]  # the first one is served
    for bad in ["shop.example.com; include /etc/passwd", "localhost", "-x.com", "a..com", "*.example.com"]:
        with pytest.raises(deployments.InvalidDomain):
            await deployments.set_domains(_PROJECT, [bad])


@pytest.fixture
def host(tmp_path, monkeypatch):
    """The host's commands (sudo certbot / tee / nginx) faked and recorded; sites in a temp folder. `pointed`: the
    names public DNS points at us (none, by default: no www); `failing_certs`: names certbot fails for."""
    state = {"ran": [], "pointed": set(), "failing_certs": set()}

    async def fake_run_command(argv, cwd=None, input_text=None, timeout_seconds=600, env=None):
        state["ran"] = [*state["ran"], argv]
        state["written"] = input_text if argv[2:3] == ["tee"] else state.get("written")
        if argv[2:3] == ["tee"]:
            Path(argv[3]).write_text(input_text)  # like the real tee, so what's served can be read back
        if "certbot" in argv and any(f"--domains={name}" in argv for name in state["failing_certs"]):
            raise RuntimeError("certbot failed")
        return ""

    async def is_pointed_at_server(domain):
        return domain in state["pointed"]

    monkeypatch.setattr(settings, "public_hosting", True)  # a dev box's .env.local may turn it off
    monkeypatch.setattr(settings, "nginx_sites_dir", str(tmp_path))
    monkeypatch.setattr(sites, "run_command", fake_run_command)
    monkeypatch.setattr(nginx, "run_command", fake_run_command)
    monkeypatch.setattr(sites, "reaches_server", is_pointed_at_server)
    monkeypatch.setattr(sites, "log_error", lambda *args, **kwargs: None)
    return state


def _cert_names(host):
    return [argv[argv.index("certonly") :][3] for argv in host["ran"] if "certbot" in argv]


async def test_www_rides_along_once_its_dns_points_at_us(host, monkeypatch):
    monkeypatch.setattr(settings, "prod_domain", "sites.biveit.app")
    host["pointed"] = {"www.shop.io"}
    await sites.ensure_site(_PROJECT, ["shop.io"])
    assert _cert_names(host) == ["--cert-name=shop.io", "--cert-name=www.shop.io"]
    assert (
        "server_name www.shop.io;" in host["written"] and "return 301 https://shop.io$request_uri;" in host["written"]
    )
    assert await sites.is_www_served(_PROJECT, "shop.io")


async def test_no_www_without_its_record_or_certificate_and_the_domain_still_goes_up(host, monkeypatch):
    monkeypatch.setattr(settings, "prod_domain", "sites.biveit.app")
    await sites.ensure_site(_PROJECT, ["shop.io"])  # no www record
    assert _cert_names(host) == ["--cert-name=shop.io"] and "www." not in host["written"]
    host.update({"ran": [], "pointed": {"www.shop.io"}, "failing_certs": {"www.shop.io"}})
    await sites.ensure_site(_PROJECT, ["shop.io"])  # www's certificate fails: logged, the domain unharmed
    assert "server_name shop.io;" in host["written"] and "www." not in host["written"]
    assert not await sites.is_www_served(_PROJECT, "shop.io")


@pytest.mark.parametrize(
    ("domain", "www_domain"),
    [("shop.io", "www.shop.io"), ("www.shop.io", None), ("p42hash.sites.biveit.app", None)],
)
def test_which_domains_get_a_www(domain, www_domain, monkeypatch):
    monkeypatch.setattr(settings, "prod_domain", "sites.biveit.app")
    assert sites.to_www_domain(domain) == www_domain


@pytest.fixture
def www_world(monkeypatch):
    """The active domain, whether its www is served / pointed at us, the redis keys taken, and setting up faked."""
    state = {"active": "shop.io", "served": False, "pointed": True, "redis": set(), "set_up": []}

    async def get_active_domain(project):
        return state["active"]

    async def is_www_served(project, domain):
        return state["served"]

    async def is_pointed_at_server(domain):
        return state["pointed"]

    async def set_if_absent(key, ttl_seconds, value="1"):
        if key in state["redis"]:
            return False
        state["redis"] = {*state["redis"], key}
        return True

    async def delete(key):
        state["redis"] = state["redis"] - {key}

    async def ensure_site(project, domains):
        state["set_up"] = [*state["set_up"], domains]

    monkeypatch.setattr(settings, "prod_domain", "sites.biveit.app")
    monkeypatch.setattr(deployment_service.sites, "get_active_domain", get_active_domain)
    monkeypatch.setattr(deployment_service.sites, "is_www_served", is_www_served)
    monkeypatch.setattr(deployment_service.sites, "reaches_server", is_pointed_at_server)
    monkeypatch.setattr(deployment_service.sites, "ensure_site", ensure_site)
    monkeypatch.setattr(deployment_service.redis, "set_if_absent", set_if_absent)
    monkeypatch.setattr(deployment_service.redis, "delete", delete)
    return state


async def test_the_sweep_serves_a_www_that_showed_up_later(www_world):
    await deployments.ensure_www(_PROJECT)
    assert www_world["set_up"] == [["shop.io"]]
    assert www_world["redis"] == {"deployment:www-attempt:42"}  # the lock's released, the attempt remembered
    await deployments.ensure_www(_PROJECT)  # didn't take (say, no certificate): not again within the hour
    assert www_world["set_up"] == [["shop.io"]]


@pytest.mark.parametrize(
    "changes",
    [
        {"served": True},
        {"pointed": False},
        {"active": None},
        {"active": "p42hash.sites.biveit.app"},  # ours: no www
        {"redis": {"deployment:42"}},  # a deployment or switch is on it (and brings www along itself)
    ],
)
async def test_the_sweep_leaves_www_alone(www_world, changes):
    www_world.update(changes)
    await deployments.ensure_www(_PROJECT)
    assert www_world["set_up"] == []


async def test_each_domain_gets_its_certificate_then_a_server_block(host):
    await sites.ensure_site(_PROJECT, ["shop.example.com", "www.shop.io"])
    certbot_runs = [argv for argv in host["ran"] if "certbot" in argv]
    assert [argv[argv.index("certonly") :][3] for argv in certbot_runs] == [
        "--cert-name=shop.example.com",
        "--cert-name=www.shop.io",
    ]
    assert host["ran"][len(certbot_runs)][:3] == ["sudo", "-n", "tee"]
    site_text = next(argv for argv in host["ran"] if argv[2] == "tee")
    assert site_text[3].endswith("biveit-site-42.conf")


async def test_a_subdomain_of_ours_uses_the_wildcard_certificate(host, monkeypatch):
    monkeypatch.setattr(settings, "prod_domain", "sites.biveit.app")
    domains = ["p42hash.sites.biveit.app", "deep.p42hash.sites.biveit.app", "shop.example.com"]
    await sites.ensure_site(_PROJECT, domains)
    certbot_runs = [argv for argv in host["ran"] if "certbot" in argv]
    # The wildcard reaches one label down only, so the deeper one needs its own.
    assert [argv[argv.index("certonly") :][3] for argv in certbot_runs] == [
        "--cert-name=deep.p42hash.sites.biveit.app",
        "--cert-name=shop.example.com",
    ]
    assert host["written"].count("/etc/letsencrypt/live/sites.biveit.app/fullchain.pem") == 1
    assert "/etc/letsencrypt/live/shop.example.com/fullchain.pem" in host["written"]
    # HTTP/1.1 to the container, or its gzip stays off.
    assert host["written"].count("proxy_http_version 1.1;") == len(domains)


async def test_a_dev_box_runs_no_nginx_or_certbot_for_a_site(host, monkeypatch):
    monkeypatch.setattr(settings, "public_hosting", False)
    await sites.ensure_site(_PROJECT, ["shop.example.com"])
    await sites.ensure_site(_PROJECT, [])
    assert host["ran"] == []


async def test_without_domains_there_is_no_site(host, tmp_path):
    (tmp_path / "biveit-site-42.conf").write_text("old")
    await sites.ensure_site(_PROJECT, [])
    assert ["sudo", "-n", "rm", "-f", str(tmp_path / "biveit-site-42.conf")] in host["ran"]
    assert not [argv for argv in host["ran"] if "certbot" in argv]
