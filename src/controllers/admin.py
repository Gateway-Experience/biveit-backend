# Intentions: the admin dashboard's endpoints (the FE's /admin pages) -- the platform at a glance, any
# project's details, turning a project off. Admins only (users.role ADMIN, see utils/auth.require_admin):
# 401 when nobody's logged in, 403 for everyone else.
#   GET  /admin/server-usage          the machine's CPU, memory and disk (the dashboard polls it)
#   GET  /admin/platform              {sections, projects}: services/platform_status's platform sections, and
#                                     every live project with its owner and whether its container runs
#   GET  /admin/projects/{id}         {project, conversation_id, is_running, devenv, sections}: the project (with
#                                     its current conversation's id, and its description:
#                                     the column, else the starting form's bootstrap_data.description),
#                                     whether its container runs, its dev environment as the owner's preview sees it
#                                     (devenv.get_devenv_status: busy, preview_url, servers), and its sections
#                                     (?conversation=<id>, else its newest conversation)
#   POST /admin/projects/{id}/start   turn the project back on, as its owner opening it would
#                                     (services/projects.open_project: the agent's session, and the dev environment
#                                     once building), in the background: 202, then watch GET
#   POST /admin/projects/{id}/stop    turn the project off: its runners, dev servers, container
#                                     (services/projects.close_project). Nothing on disk is touched.
#   POST /admin/projects/{id}/dev-servers/start  bring its dev environment back up -- container, servers, dev
#                                     site -- as the owner opening it would, in the background: 202, then watch GET's
#                                     devenv. 409 BUILDING_NOT_STARTED when there's no app to run yet
#   GET  /admin/projects/{id}/deployments  {status, history, default_domain} (modules/deployments)
#   POST /admin/projects/{id}/deployments  {domains}: set the site's domains -- none given = the default one,
#                                     <hash>.<PROD_DOMAIN> -- then deploy, as its owner would; 202 {run_id, commit}.
#                                     409 NOTHING_TO_DEPLOY / DEPLOYMENT_IN_PROGRESS / DOMAIN_TAKEN, 400
#                                     INVALID_DOMAIN / NO_DOMAIN
#   GET    /admin/projects/{id}/plan  {plan}: the project's plan (payments.get_project_plan: its latest plan or
#                                     one-time row that isn't deleted, expired or not), or null
#   POST   /admin/projects/{id}/plan  {plan, starts_at, ends_at}: give it one by hand. 409 PLAN_EXISTS
#   PUT    /admin/projects/{id}/plan  the same body: change the admin-set one. 404 NO_PLAN, 409 PLAN_NOT_EDITABLE (a
#                                     bought one: Polar's, delete only)
#   DELETE /admin/projects/{id}/plan  soft-delete it, bought or not (a bought one keeps billing: cancel it in Polar).
#                                     404 NO_PLAN
#     POST/PUT: 400 INVALID_PERIOD when ends_at isn't after starts_at. Each change kicks off the launch fulfilment, so
#     hosting follows right away rather than at the next sweep.
#   GET  /admin/conversations/{id}/messages  every message of any conversation, in seq order (a read-only view of
#                                     the chat). 404 CONVERSATION_NOT_FOUND
#   GET  /admin/conversations/{id}/files?path=  one of its uploads/ or artifacts/ files, as the owner's
#                                     /conversations/{id}/files serves it (the view's attachments). 404 FILE_NOT_FOUND
#   GET  /admin/users                 every live user (guests too), newest first: [{id, email, name, user_type,
#                                     is_admin, created_at, last_active_at, project_count, cost_usd}]
#                                     (services/users.get_user_overviews). The FE sorts and filters.
#   POST /admin/users/{id}/impersonate  "view as" the user: swaps the caller's session cookie for one as them (1h,
#                                     its token naming the admin -- services/users/impersonation), returns the user
#                                     (with impersonated_by). POST /auth/impersonation/stop gets the admin back.
#                                     404 USER_NOT_FOUND, 409 CANNOT_IMPERSONATE (an admin, or already viewing as someone)
#   GET  /admin/sandbox-mode          the calling admin's own sandbox mode {sandbox, effective, server_sandbox}
#   PUT  /admin/sandbox-mode          {sandbox}: switch their own purchases (payments + domains) to sandbox or back
#   GET  /admin/features              {features: [{key, group, label, description, enabled}], purchases_open}: the
#                                     feature flags (services/features), and whether anything can be bought right now
#                                     in each currency ({usd, vnd})
#   PUT  /admin/features/{key}        {enabled}: switch one, in effect at once; returns GET's shape. 404 UNKNOWN_FEATURE
#   GET  /admin/bank-accounts         {accounts: [{id, bank, account_number, holder, is_active}], banks (the ones an
#                                     account can be at)}: where payment QRs ask for the money
#   POST /admin/bank-accounts         {bank, account_number, holder}: add one (one we have gets that holder's name);
#                                     returns GET's shape
#   POST /admin/bank-accounts/{id}/activate  new QRs are for this one, in effect at once; returns GET's shape. 404
#                                     UNKNOWN_BANK_ACCOUNT. Both email our inboxes
#   GET  /admin/bank-transactions/unmatched   transfers that are probably for us, but without a code we know
#   POST /admin/bank-transactions/{id}/assign {code}: which payment request one pays. 404 PAYMENT_REQUEST_NOT_FOUND, 409
#                                     TRANSFER_NOT_UNMATCHED
#   GET  /admin/ai-usage?since=&until=   what the agents cost in [since, until) (ISO datetimes): {total_usd, users,
#                                     projects} (services/agent/usage.get_cost_report)
#   GET  /admin/ai-usage/projects/{id}?since=&until=  that project's cost per hour / day: {bucket, points}
#                                     (usage.get_project_cost_series). Both 400 INVALID_RANGE for a backwards
#                                     range or one longer than a year
#   GET  /admin/support-requests?answered=      what people sent through Contact us, newest first
#   POST /admin/support-requests/{id}/answered  tick one off once it's been replied to. 409 SUPPORT_REQUEST_NOT_OPEN
#                                     when it's gone or another admin got there first
# The same sections scripts/manage.py's `status` prints.

import asyncio
from datetime import datetime, timedelta

import pydash
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response

from src.config import settings
from src.constants import ADMIN_SUPPORT_REQUESTS_LIST_LIMIT, UserType
from src.controllers.conversations import to_file_response
from src.dto.ai_conversations import AiMessage
from src.dto.features import SetFeatureRequest
from src.dto.payments import AddBankAccountRequest, AssignBankTransactionRequest
from src.dto.projects import Project, ProjectPlanRequest, SetDomainsRequest
from src.dto.users import SetSandboxModeRequest, User
from src.modules import deployments, payments
from src.repositories import ai_conversations as ai_conversations_repo
from src.repositories import ai_messages as ai_messages_repo
from src.repositories import projects as projects_repo
from src.repositories import support_requests as support_requests_repo
from src.repositories import users as users_repo
from src.services import activity, devenv, features, platform_status
from src.services import agent as agent_service
from src.services import projects as projects_service
from src.services import users as user_service
from src.services.launch import checkouts, fulfilment
from src.utils.auth import require_admin, set_access_cookie
from src.utils.common import spawn, utc_now
from src.utils.logging import log_http_error

router = APIRouter(dependencies=[Depends(require_admin)])


async def _get_project(project_id: int) -> Project:
    project = pydash.head(await projects_repo.find({"id": project_id}))
    if project is None:
        raise HTTPException(status_code=404, detail="PROJECT_NOT_FOUND")
    return project


@router.get("/admin/server-usage")
async def get_server_usage(request: Request) -> dict:
    try:
        return await asyncio.to_thread(platform_status.get_server_usage)
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.get("/admin/platform")
async def get_platform(request: Request) -> dict:
    try:
        sections, projects = await asyncio.gather(
            platform_status.get_platform_sections(), platform_status.list_projects()
        )
        return {"sections": sections, "projects": projects}
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.get("/admin/projects/{project_id}")
async def get_project(project_id: int, request: Request, conversation: int | None = None) -> dict:
    project = await _get_project(project_id)
    try:
        current_conversation = await agent_service.get_current_conversation(project_id, project["user_id"])
        is_running, devenv_status, sections = await asyncio.gather(
            devenv.is_container_running(project_id),
            devenv.get_devenv_status(project, current_conversation["id"]),
            platform_status.get_project_sections(project, conversation),
        )
        return {
            "project": {
                **pydash.pick(project, "id", "name", "stage"),
                # What the owner wrote on the starting form lives in bootstrap_data; the column is rarely set.
                "description": project["description"] or pydash.get(project, "bootstrap_data.description"),
            },
            "conversation_id": current_conversation["id"],
            "is_running": is_running,
            "devenv": devenv_status,
            "sections": sections,
        }
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/projects/{project_id}/start", status_code=202)
async def start_project(project_id: int, request: Request) -> dict:
    """Kick off projects_service.open_project without waiting: bringing up the agent's session can take a while,
    and the dev environment comes back in the background after it anyway. Failures land in the error log (spawn)."""
    project = await _get_project(project_id)
    try:
        spawn(projects_service.open_project(project))
        return {"status": "starting"}
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/projects/{project_id}/stop")
async def stop_project(project_id: int, request: Request) -> dict:
    """What was stopped: {sessions: {conversation id: {runner}}, dev_servers, container}."""
    project = await _get_project(project_id)
    try:
        return await projects_service.close_project(project)
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/projects/{project_id}/dev-servers/start", status_code=202)
async def start_dev_servers(project_id: int, request: Request) -> dict:
    """Kick off agent_service.restore_devenv (ensure_devenv: brings up the container too if the project was
    stopped) without waiting for it: an install plus the health wait can outlast the request. Failures land in
    the error log (spawn); the devenv's busy flag shows while it runs. Counts as activity, so the idle sweep
    doesn't stop it again right away on a project that sat idle past DEVENV_IDLE_STOP_SECONDS."""
    project = await _get_project(project_id)
    try:
        conversation = await agent_service.get_current_conversation(project_id, project["user_id"])
        if not devenv.has_app(project, conversation["id"]):
            raise HTTPException(status_code=409, detail="BUILDING_NOT_STARTED")
        await activity.mark_active(conversation["id"])
        spawn(agent_service.restore_devenv(project, conversation["id"]))
        return {"status": "starting"}
    except HTTPException:
        raise
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.get("/admin/projects/{project_id}/deployments")
async def get_project_deployments(project_id: int, request: Request) -> dict:
    project = await _get_project(project_id)
    try:
        conversation = await agent_service.get_current_conversation(project_id, project["user_id"])
        status, history = await asyncio.gather(
            deployments.get_deployment_status(project, conversation["id"]), deployments.list_deployments(project)
        )
        return {"status": status, "history": history, "default_domain": deployments.get_default_domain(project)}
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/projects/{project_id}/deployments", status_code=202)
async def deploy_project(project_id: int, body: SetDomainsRequest, request: Request) -> dict:
    """The domains REPLACE the site's current ones. They're saved even when the deploy is then refused (409):
    they'd apply at the next one anyway."""
    project = await _get_project(project_id)
    domains = body.domains or pydash.compact([deployments.get_default_domain(project)])
    if not domains:
        raise HTTPException(status_code=400, detail="NO_DOMAIN")
    try:
        await deployments.set_domains(project, domains)
        conversation = await agent_service.get_current_conversation(project_id, project["user_id"])
        return await deployments.deploy(project, conversation["id"], enforce_cooldown=False)
    except deployments.InvalidDomain as error:
        raise HTTPException(status_code=400, detail="INVALID_DOMAIN") from error
    except deployments.DomainTaken as error:
        raise HTTPException(status_code=409, detail="DOMAIN_TAKEN") from error
    except deployments.NothingToDeploy as error:
        raise HTTPException(status_code=409, detail="NOTHING_TO_DEPLOY") from error
    except deployments.DeploymentInProgress as error:
        raise HTTPException(status_code=409, detail="DEPLOYMENT_IN_PROGRESS") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


_PLAN_FIELDS = ["id", "provider", "product", "plan", "status", "created_at", "ends_at", "renews_at"]


@router.get("/admin/projects/{project_id}/plan")
async def get_project_plan(project_id: int, request: Request) -> dict:
    await _get_project(project_id)
    try:
        plan = await payments.get_project_plan(project_id)
        return {"plan": pydash.pick(plan, *_PLAN_FIELDS) if plan else None}
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/projects/{project_id}/plan", status_code=201)
async def create_project_plan(
    project_id: int,
    body: ProjectPlanRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_admin),
) -> dict:
    project = await _get_project(project_id)
    try:
        plan = await payments.create_admin_plan(
            project, payments.Plan(body.plan), body.starts_at, body.ends_at, user["id"]
        )
        background_tasks.add_task(fulfilment.fulfil, project_id)
        return {"plan": pydash.pick(plan, *_PLAN_FIELDS)}
    except payments.PlanExists as error:
        raise HTTPException(status_code=409, detail="PLAN_EXISTS") from error
    except payments.InvalidPlanPeriod as error:
        raise HTTPException(status_code=400, detail="INVALID_PERIOD") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.put("/admin/projects/{project_id}/plan")
async def update_project_plan(
    project_id: int, body: ProjectPlanRequest, request: Request, background_tasks: BackgroundTasks
) -> dict:
    await _get_project(project_id)
    try:
        plan = await payments.update_admin_plan(project_id, payments.Plan(body.plan), body.starts_at, body.ends_at)
        background_tasks.add_task(fulfilment.fulfil, project_id)
        return {"plan": pydash.pick(plan, *_PLAN_FIELDS)}
    except payments.NoPlan as error:
        raise HTTPException(status_code=404, detail="NO_PLAN") from error
    except payments.PlanNotEditable as error:
        raise HTTPException(status_code=409, detail="PLAN_NOT_EDITABLE") from error
    except payments.InvalidPlanPeriod as error:
        raise HTTPException(status_code=400, detail="INVALID_PERIOD") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.delete("/admin/projects/{project_id}/plan")
async def delete_project_plan(project_id: int, request: Request, background_tasks: BackgroundTasks) -> dict:
    await _get_project(project_id)
    try:
        await payments.delete_project_plan(project_id)
        background_tasks.add_task(fulfilment.fulfil, project_id)
        return {"plan": None}
    except payments.NoPlan as error:
        raise HTTPException(status_code=404, detail="NO_PLAN") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.get("/admin/conversations/{conversation_id}/messages")
async def list_conversation_messages(conversation_id: int, request: Request) -> list[AiMessage]:
    """All of it at once: it's for reading through, and an admin page can take a long conversation."""
    if await ai_conversations_repo.get(conversation_id) is None:
        raise HTTPException(status_code=404, detail="CONVERSATION_NOT_FOUND")
    try:
        return await ai_messages_repo.find(conversation_id)
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.get("/admin/conversations/{conversation_id}/files")
async def download_conversation_file(conversation_id: int, request: Request, path: str = Query(...)) -> Response:
    conversation = await ai_conversations_repo.get(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="FILE_NOT_FOUND")
    try:
        file_fd, file_info = await agent_service.get_conversation_file(conversation, path)
    except agent_service.FileNotAvailable as error:
        raise HTTPException(status_code=404, detail="FILE_NOT_FOUND") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error
    return to_file_response(request, file_fd, file_info)


@router.get("/admin/users")
async def list_users(request: Request) -> list[dict]:
    try:
        return await user_service.get_user_overviews()
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/users/{user_id}/impersonate")
async def impersonate_user(
    user_id: int, request: Request, response: Response, admin: User = Depends(require_admin)
) -> User:
    try:
        session = await user_service.start_impersonation(admin, user_id)
    except user_service.UserNotFound as error:
        raise HTTPException(status_code=404, detail="USER_NOT_FOUND") from error
    except user_service.CannotImpersonate as error:
        raise HTTPException(status_code=409, detail="CANNOT_IMPERSONATE") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error
    set_access_cookie(response, session["token"], is_guest=session["user"]["user_type"] == UserType.GUEST)
    return session["user"]


@router.get("/admin/sandbox-mode")
async def get_sandbox_mode(request: Request, user: User = Depends(require_admin)) -> dict:
    """The calling admin's own sandbox mode: {sandbox (their own choice: true / false, null = the server's default),
    effective (whether their purchases are in sandbox mode now: test payments, sandbox domains), server_sandbox (the
    server's default, which everyone without a choice of their own gets)}."""
    try:
        return _to_sandbox_mode(user)
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.put("/admin/sandbox-mode")
async def set_sandbox_mode(body: SetSandboxModeRequest, request: Request, user: User = Depends(require_admin)) -> dict:
    """Set the calling admin's own mode (users.meta.sandbox_mode) -- sandbox, live, or null to follow the server's
    default again -- payments and domains together. Only their purchases from now on: ones already made stay where
    they were made. Returns GET's shape."""
    try:
        updated = await users_repo.update(user["id"], {"meta": {"sandbox_mode": body.sandbox}})
        return _to_sandbox_mode(updated or user)
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


def _to_sandbox_mode(user: User) -> dict:
    own_choice = pydash.get(user, "meta.sandbox_mode")
    return {
        "sandbox": own_choice if isinstance(own_choice, bool) else None,
        "effective": payments.is_sandbox(user),
        "server_sandbox": settings.sandbox_mode,
    }


async def _get_features() -> dict:
    return {"features": await features.list_features(), "purchases_open": await checkouts.get_open_currencies()}


@router.get("/admin/features")
async def list_features(request: Request) -> dict:
    try:
        return await _get_features()
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.put("/admin/features/{key}")
async def set_feature(
    key: str, body: SetFeatureRequest, request: Request, admin: User = Depends(require_admin)
) -> dict:
    try:
        await features.set_enabled(key, body.enabled, admin["id"])
        return await _get_features()
    except features.UnknownFeature as error:
        raise HTTPException(status_code=404, detail="UNKNOWN_FEATURE") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


async def _get_bank_accounts() -> dict:
    fields = ["id", "bank", "account_number", "holder", "is_active"]
    return {
        "accounts": [pydash.pick(account, *fields) for account in await payments.get_bank_accounts()],
        "banks": payments.BANKS,
    }


@router.get("/admin/bank-accounts")
async def list_bank_accounts(request: Request) -> dict:
    try:
        return await _get_bank_accounts()
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/bank-accounts")
async def add_bank_account(body: AddBankAccountRequest, request: Request, admin: User = Depends(require_admin)) -> dict:
    try:
        await payments.add_bank_account(body.bank, body.account_number, body.holder, admin["id"])
        return await _get_bank_accounts()
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/bank-accounts/{account_id}/activate")
async def activate_bank_account(account_id: int, request: Request, admin: User = Depends(require_admin)) -> dict:
    try:
        await payments.activate_bank_account(account_id, admin["id"])
        return await _get_bank_accounts()
    except payments.UnknownBankAccount as error:
        raise HTTPException(status_code=404, detail="UNKNOWN_BANK_ACCOUNT") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


_TRANSFER_FIELDS = ["id", "provider", "provider_ref", "amount", "content", "transferred_at"]


@router.get("/admin/bank-transactions/unmatched")
async def list_unmatched_transfers(request: Request) -> list[dict]:
    try:
        return [pydash.pick(row, *_TRANSFER_FIELDS) for row in await payments.find_unmatched_transfers()]
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/bank-transactions/{transaction_id}/assign")
async def assign_transfer(
    transaction_id: int,
    body: AssignBankTransactionRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    admin: User = Depends(require_admin),
) -> dict:
    try:
        purchase = await payments.assign_transfer(transaction_id, body.code, admin["id"])
        if purchase:
            background_tasks.add_task(fulfilment.fulfil, purchase["target_id"])
        return {"is_paid": bool(purchase)}
    except payments.UnknownPaymentRequest as error:
        raise HTTPException(status_code=404, detail="PAYMENT_REQUEST_NOT_FOUND") from error
    except payments.TransferNotUnmatched as error:
        raise HTTPException(status_code=409, detail="TRANSFER_NOT_UNMATCHED") from error
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


def _check_range(since: datetime, until: datetime) -> None:
    if not since < until <= since + timedelta(days=366):
        raise HTTPException(status_code=400, detail="INVALID_RANGE")


@router.get("/admin/ai-usage")
async def get_ai_usage(request: Request, since: datetime = Query(), until: datetime = Query()) -> dict:
    _check_range(since, until)
    try:
        return await agent_service.get_cost_report(since, until)
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.get("/admin/ai-usage/projects/{project_id}")
async def get_project_ai_usage(
    project_id: int, request: Request, since: datetime = Query(), until: datetime = Query()
) -> dict:
    _check_range(since, until)
    try:
        return await agent_service.get_project_cost_series(project_id, since, until)
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.get("/admin/support-requests")
async def list_support_requests(request: Request, answered: bool = Query(False)) -> list[dict]:
    try:
        return await support_requests_repo.find(answered, ADMIN_SUPPORT_REQUESTS_LIST_LIMIT)
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error


@router.post("/admin/support-requests/{request_id}/answered")
async def mark_support_request_answered(
    request_id: int, request: Request, admin: User = Depends(require_admin)
) -> dict:
    try:
        answered = await support_requests_repo.mark_answered(request_id, admin["id"], utc_now())
    except Exception as error:
        log_http_error(error, request)
        raise HTTPException(status_code=500, detail="INTERNAL_SERVER_ERROR") from error
    if answered is None:
        raise HTTPException(status_code=409, detail="SUPPORT_REQUEST_NOT_OPEN")
    return answered
