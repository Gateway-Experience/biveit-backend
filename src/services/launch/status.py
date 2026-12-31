# Intentions: where a project's launch stands, as the FE's launch dialog and Launch tab show it -- all read live
# from payments (what's bought), deployments (the site, its domains) and the domain events, folded into one
# `stage` the UI can switch on (to_stage). Reading it also nudges fulfilment along when something's still pending
# (a domain's DNS appearing, say), so polling the status is what moves a waiting launch forward.
# Also: the user adding their own domain, removing one, switching the site to another of its domains, and the list of
# all their deployed sites.
# The domain terms (attached, servable, active) are docs/launchflow.txt's "Domains".

import asyncio
from uuid import UUID

import pydash

from src.config import settings
from src.dto.projects import Project
from src.dto.users import User
from src.modules import deployments, payments
from src.repositories import projects as projects_repo
from src.services import agent as agent_service
from src.services.devenv import previews as site_previews
from src.services.launch import access as launch_access
from src.services.launch import checkouts, fulfilment
from src.services.launch.checkouts import LaunchRefused
from src.utils.common import spawn

# How the domain discount works, in words -- for the agent explaining it (checkouts.has_domain_discount is the check).
_DOMAIN_DISCOUNT_RULE = (
    "With a yearly plan running, one domain bought through us at a discountable price gets its first year free "
    "(then the normal yearly price). Once per project: a domain that failed to register with the registrar doesn't use it up. "
    "Only for a user who pays in usd: we don't sell domains in vnd, so never offer this to a user in Vietnam."
)

# What the agent is told about domains while only plans can be bought (in vnd).
_DOMAINS_CLOSED_NOTE = (
    "We don't sell domains right now, so don't quote a price for one: the user can take a free subdomain of ours, or "
    "use a domain they own. Plans can be bought."
)

# What the agent is told instead of the plans while purchases are closed.
_PURCHASES_CLOSED_NOTE = (
    "Nothing can be bought right now: launching is coming soon. Don't quote any price, for plans or domains -- if "
    "asked, say pricing is on the Pricing page once it's announced. Building and changing the site carries on as usual."
)

# How the agent should read the prices it gets.
_PRICES_NOTE = (
    "Prices are before tax: vnd for a user in Vietnam, usd for everyone else -- quote only theirs. The design (ai_design "
    "or specialist) is paid once, when the user is happy with the site, and includes the code. A monthly or yearly plan "
    "is paid on top of it, only to have us host the site. In usd it's paid by card and renews by itself. In vnd it's paid "
    "by bank transfer (a QR code) and doesn't: we email them before it runs out, and they renew it in the Deploy tab. "
    "Domains are only sold in usd: with vnd, it's a free subdomain of ours or a domain they own, and the yearly plan has "
    "no free domain. Can be bought right now in: {currencies}."
)

# The stages where fulfilment still has something to do -- reading the status then runs it.
_PENDING_STAGES = {"registering_domain", "waiting_dns"}


async def get_launch_status(project: Project, user: User) -> dict:
    """The project's launch, everything the FE needs:
    stage            to_stage's
    plans            what can be bought (payments.get_plans)
    purchases_open   whether any of it can be bought in USD right now (checkouts.are_purchases_open)
    purchases_open_by_currency  {usd, vnd}: the same, for each
    access           {can_download, can_edit, can_host, has_had_plan, edit_until}
    plan             the running plan {plan, status, currency, renews_at, ends_at} | None (none in a grace period: the
                     plan's over, hosting just hasn't stopped yet)
    plan_renewal     {plan, ends_at, grace_ends_at} when a plan paid by bank transfer can be paid for its next period now
                     (checkout with currency vnd), in its grace period too | None
    one_time         the design, once paid for {plan (ai_design | specialist), paid_at} | None
    domain_subscription  the running domain {domain, status, renews_at, trial_ends_at} | None
    domain           the active domain {domain, kind, activated_at, servable, check (a user's own:
                     check_external_domain)} | None
    site_domains     every domain attached [{domain, kind, active, servable}]
    setting_up       the domain being set up right now | None
    setup_failure    the last domain whose first release failed {domain, cause: dns | certificate | release, error,
                     at} | None (deployments.get_activation; a switch's failure is told by its own operation)
    has_domain_discount  whether a domain bought now gets the domain discount (checkouts.has_domain_discount)
    registration_failure  the last bought domain that couldn't be registered {domain, reason, at}, while no domain
                     bought since replaces it (and since the plan started) | None
    deployment       deployments.get_deployment_status
    server_ip        where a user's own domain must point
    subdomain_parent our domain a free subdomain goes under (<slug>.<subdomain_parent>) | None (none on this server)
    payment_provider where this user's checkouts would go: polar | polar_sandbox (test cards -- the FE flags it)"""
    access = await launch_access.get_launch_access(project["id"])
    conversation = await agent_service.get_current_conversation(project["id"], user["id"])
    deployment = await deployments.get_deployment_status(project, conversation["id"])
    active_domain = pydash.find(deployment["site_domains"], lambda row: row["activated_at"] is not None)
    dns_check = (
        await deployments.check_external_domain(project, active_domain["domain"])
        if active_domain and active_domain["kind"] == deployments.SiteDomainKind.EXTERNAL
        else None
    )
    plan_started_at = pydash.get(access, "plan_subscription.created_at")
    registration_failure = (
        pydash.find_last(access["domain_failures"], lambda failure: failure["at"] >= plan_started_at)
        if plan_started_at and not access["domain_subscription"]
        else None
    )
    status = {
        "plans": payments.get_plans(),
        "purchases_open": await checkouts.are_purchases_open(),
        "purchases_open_by_currency": await checkouts.get_open_currencies(),
        "plan_renewal": await _get_plan_renewal(project, user, access),
        **_to_purchases(access),
        "domain": {**pydash.pick(active_domain, "domain", "kind", "activated_at", "servable"), "check": dns_check}
        if active_domain
        else None,
        "site_domains": [
            {**pydash.pick(row, "domain", "kind", "servable"), "active": row["activated_at"] is not None}
            for row in deployment["site_domains"]
        ],
        "setting_up": deployment["activation"]["domain"],
        "setup_failure": deployment["activation"]["failure"],
        "has_domain_discount": await checkouts.has_domain_discount(project, access),
        "registration_failure": pydash.pick(registration_failure, "domain", "reason", "at")
        if registration_failure
        else None,
        "deployment": deployment,
        "server_ip": settings.server_public_ip,
        "subdomain_parent": settings.prod_domain or None,
        "payment_provider": payments.get_payment_provider(user),
    }
    stage = to_stage(status)
    if access["can_host"] and stage in _PENDING_STAGES:
        spawn(fulfilment.fulfil(project["id"]))
    return {**status, "stage": stage}


async def _get_plan_renewal(project: Project, user: User, access: dict) -> dict | None:
    """get_launch_status' plan_renewal. [I/O: reads]"""
    renewable = await checkouts.find_renewable_plan(project, user, access)
    if not renewable:
        return None
    return {**pydash.pick(renewable, "plan", "ends_at"), "grace_ends_at": payments.get_grace_end(renewable)}


def _to_purchases(access: dict) -> dict:
    """[Pure] What the project has bought, from its launch access: {access, plan, one_time, domain_subscription}
    (get_launch_status' fields of the same names)."""
    return {
        "access": pydash.pick(access, "can_download", "can_edit", "can_host", "has_had_plan", "edit_until"),
        "plan": {
            **pydash.pick(access["plan_subscription"], "plan", "status", "renews_at", "ends_at"),
            "currency": _get_currency(access["plan_subscription"]),
        }
        if access["plan_subscription"]
        else None,
        "one_time": {
            "plan": access["one_time_subscription"]["plan"],
            "paid_at": access["one_time_subscription"]["created_at"],
        }
        if access["one_time_subscription"]
        else None,
        "domain_subscription": {
            "domain": access["domain_subscription"]["product_data"]["domain"],
            **pydash.pick(access["domain_subscription"], "status", "renews_at", "trial_ends_at"),
        }
        if access["domain_subscription"]
        else None,
    }


def _get_currency(subscription: dict) -> str:
    """[Pure] What a purchase is charged in, as its checkout recorded it (one without was made before VND: USD)."""
    return pydash.get(subscription, "custom_data.currency") or payments.Currency.USD


async def get_plans_overview(project: Project) -> dict:
    """The plans on sale, kept apart from what this project has bought, so neither is mistaken for the other:
      plans_on_sale   the catalog, the same for every site (payments.get_plans); empty while purchases are closed
      note            how to read the prices, or, while purchases are closed, what to say instead
      this_site       the project's own: {access, plan, one_time, domain_subscription} (get_launch_status' fields)
    Original purpose: the agent's get_plans tool, so it can answer plan questions from the real catalog. [I/O: reads]"""
    access = await launch_access.get_launch_access(project["id"])
    open_currencies = [currency for currency, is_open in (await checkouts.get_open_currencies()).items() if is_open]
    if not open_currencies:
        return {"plans_on_sale": [], "note": _PURCHASES_CLOSED_NOTE, "this_site": _to_purchases(access)}
    note = _PRICES_NOTE.format(currencies=", ".join(open_currencies))
    return {"plans_on_sale": payments.get_plans(), "note": note, "this_site": _to_purchases(access)}


async def get_domain_discount(project: Project) -> dict:
    """The domain discount, kept apart from whether this project would get it:
      discount    how it works, the same for every site: {terms (payments.DOMAIN_DISCOUNT_TERMS),
                  discountable_prices_per_year (the domain prices it applies to), rule}
      this_site   {eligible}: whether a domain bought now gets it
    While purchases are closed, just the `note` saying so. Original purpose: the agent's get_domain_discount tool.
    [I/O: reads]"""
    if not await checkouts.are_purchases_open():
        return {"note": await _get_domains_closed_note()}
    access = await launch_access.get_launch_access(project["id"])
    return {
        "discount": {
            "terms": payments.DOMAIN_DISCOUNT_TERMS,
            "discountable_prices_per_year": payments.get_domain_prices(only_discountable=True),
            "rule": _DOMAIN_DISCOUNT_RULE,
        },
        "this_site": {"eligible": await checkouts.has_domain_discount(project, access)},
    }


async def to_agent_domains(domain_offers: list[dict]) -> dict:
    """Domains as the agent gets to see them: {domains}, and while purchases are closed, without their prices and
    with the `note` saying why. Original purpose: the agent's find_domains tool. [I/O: cached read]"""
    if await checkouts.are_purchases_open():
        return {"domains": domain_offers}
    return {
        "domains": [pydash.omit(offer, "price_per_year", "prices") for offer in domain_offers],
        "note": await _get_domains_closed_note(),
    }


async def _get_domains_closed_note() -> str:
    """Why a domain can't be bought (they're only sold in USD): nothing can, or just domains. [I/O: cached read]"""
    return _DOMAINS_CLOSED_NOTE if any((await checkouts.get_open_currencies()).values()) else _PURCHASES_CLOSED_NOTE


def to_stage(status: dict) -> str:
    """[Pure] One word for where the launch is (the order of the checks matters):
    not_paid              nothing bought yet
    code_only             the one-time purchase, never a plan
    ended                 no plan running anymore (a grace period counts: the plan's over) -- code download stays
    registering_domain    a bought domain is paid for, not registered and attached yet
    deploying             no active domain yet, and one's being set up (the site's first release); or, with one,
                          a code deployment running
    failed                no active domain yet, and the attempt to set one up failed (setup_failure says why); the
                          user retries
    waiting_dns           no active domain yet, and the newest one isn't attempted yet: one just bought that public
                          DNS doesn't have yet (or, for a moment, a user's own before its attempt starts)
    choose_domain         a plan, but no domain attached at all (none added or bought yet, or the bought one couldn't
                          be registered)
    not_servable          the active domain stopped being servable (a user's own whose records broke): it stays
                          active, the user fixes it or switches
    live                  the site is served on its active domain (a switch to another one may be under way:
                          setting_up)"""
    access, deployment, active = status["access"], status["deployment"], status["domain"]
    if not status["plan"]:
        if status["one_time"] and not access["has_had_plan"]:
            return "code_only"
        return "ended" if access["can_download"] else "not_paid"
    if status["domain_subscription"] and not pydash.find(
        status["site_domains"], {"domain": status["domain_subscription"]["domain"]}
    ):
        return "registering_domain"
    if active:
        if deployment["deploying"] and not status["setting_up"]:
            return "deploying"
        return "live" if active["servable"] else "not_servable"
    if status["setting_up"]:
        return "deploying"
    if status["setup_failure"]:
        return "failed"
    return "waiting_dns" if status["site_domains"] else "choose_domain"


async def get_deployed_sites(user: User) -> list[dict]:
    """The user's sites that have gone live (to_deployed_site), in their project list's order. Trashed projects are
    left out, like everywhere else. Original purpose: the Sites tab of the profile page. [I/O: reads]"""
    projects = await projects_repo.find({"user_id": user["id"]})
    sites = await asyncio.gather(*[_get_deployed_site(project) for project in projects])
    return pydash.compact(sites)


async def _get_deployed_site(project: Project) -> dict | None:
    """to_deployed_site for one project, None if it has no active domain. That's what "deployed" means here: a domain
    only becomes active once its setup succeeded, and it stays so even if the plan ends later. [I/O: reads]"""
    site_domains = await deployments.get_site_domains(project)
    active_domain = pydash.find(site_domains, lambda row: row["activated_at"] is not None)
    if not active_domain:
        return None
    access, is_servable, runs = await asyncio.gather(
        launch_access.get_launch_access(project["id"]),
        deployments.is_servable(project, active_domain),
        deployments.list_deployments(project),
    )
    return {
        **to_deployed_site(project, active_domain, is_servable, access, runs),
        "site_preview_at": site_previews.get_taken_at(project),  # when its snapshot was taken, None without one
    }


def to_deployed_site(project: Project, active_domain: dict, is_servable: bool, access: dict, runs: list[dict]) -> dict:
    """[Pure] What the profile page shows about one deployed site:
    project_id, name  the project
    url, domain       where it's served: domain is {domain, kind, status, renews_at, trial_ends_at}, the last three
                      None unless it's a domain they bought from us and are still paying for
    state             live | not_servable (the active domain stopped being servable, a user's own whose records broke)
                      | plan_ended (no plan running, a grace period included: the plan's over)
    plan              the running plan {plan, status, price, currency, interval, started_at, renews_at, ends_at} | None
    live_since        when the site first came up: its first successful deployment, or, for a site without any on
                      record (an admin-set domain), when its domain went active
    last_deployed_at  its latest successful deployment | None
    `runs`: deployments.list_deployments' (newest first)."""
    plan = access["plan_subscription"]
    domain_subscription = access["domain_subscription"]
    is_domain_paid = pydash.get(domain_subscription, "product_data.domain") == active_domain["domain"]
    succeeded_at = [run["finished_at"] for run in runs if run["outcome"] == "succeeded"]
    return {
        "project_id": project["id"],
        "name": project["name"],
        "url": deployments.to_site_urls([active_domain["domain"]])[0],
        "domain": {
            **pydash.pick(active_domain, "domain", "kind"),
            "status": domain_subscription["status"] if is_domain_paid else None,
            "renews_at": domain_subscription["renews_at"] if is_domain_paid else None,
            "trial_ends_at": domain_subscription["trial_ends_at"] if is_domain_paid else None,
        },
        "state": "plan_ended" if not plan else "live" if is_servable else "not_servable",
        "plan": {
            **pydash.pick(plan, "plan", "status", "renews_at", "ends_at"),
            "price": payments.PLANS[plan["plan"]]["prices"][_get_currency(plan)],
            "currency": _get_currency(plan),
            "interval": payments.PLANS[plan["plan"]]["interval"],
            "started_at": plan["created_at"],
        }
        if plan
        else None,
        "live_since": pydash.last(succeeded_at) or active_domain["activated_at"],
        "last_deployed_at": pydash.head(succeeded_at),
    }


async def add_own_domain(project: Project, domain: str) -> dict:
    """Attach the user's own domain to the project. Needs no plan, and doesn't make it active: fulfilment does that
    once a plan hosts the site and its records check out, if the site has no active domain yet -- otherwise the
    user switches to it. Returns check_external_domain's answer, to show the records. Raises LaunchRefused
    (NOT_APPROVED, DOMAIN_INVALID / _OURS / _TAKEN)."""
    if not project.get("build_approved_at"):
        raise LaunchRefused("NOT_APPROVED")
    own_domain_check = await deployments.check_external_domain(project, domain)
    if own_domain_check["blocked"]:
        blocked = own_domain_check["blocked"]
        raise LaunchRefused(f"DOMAIN_{blocked.upper()}", 400 if blocked == "invalid" else 409)
    try:
        await deployments.attach_domain(project, own_domain_check["domain"], deployments.SiteDomainKind.EXTERNAL)
    except deployments.DomainTaken as error:  # another project got it since the check
        raise LaunchRefused("DOMAIN_TAKEN") from error
    spawn(fulfilment.fulfil(project["id"]))
    return own_domain_check


async def remove_domain(project: Project, domain: str) -> None:
    """Take a domain off the project -- mostly for undoing a typo, since adding one's own domain is instant and a
    domain belongs to one project platform-wide (left there, a mistyped name blocks whoever really owns it). Removing
    one that isn't there is a no-op. Raises LaunchRefused: DOMAIN_ACTIVE (the site's served on it: switch away
    first), DOMAIN_PURCHASED (bought through us: still billed, so it stays until cancelling one is a thing), BUSY
    (it's being set up right now)."""
    row = pydash.find(await deployments.get_site_domains(project), {"domain": deployments.normalize_domain(domain)})
    if row is None:
        return
    if row["activated_at"]:
        raise LaunchRefused("DOMAIN_ACTIVE")
    if row["kind"] == deployments.SiteDomainKind.PURCHASED:
        raise LaunchRefused("DOMAIN_PURCHASED")
    if (await deployments.get_activation(project))["domain"] == row["domain"]:
        raise LaunchRefused("BUSY")
    await deployments.detach_domain(project, row["domain"])


async def activate_domain(project: Project, domain: str) -> UUID | None:
    """Switch the site to another of its attached domains (the user's choice): it's set up in the background while
    the current one keeps serving, and only becomes active once that's worked (deployments.activate_domain). Returns
    the switch's operation id, to poll how it went (deployments.get_domain_switch) -- None when there's no site yet
    and it's the first deployment instead (the status follows that), or when it's the active one already. Only a
    servable one: a user's own once its records check out. Raises LaunchRefused (PLAN_REQUIRED, UNKNOWN_DOMAIN,
    DOMAIN_NOT_VERIFIED, BUSY -- a deployment or another switch is running)."""
    access = await launch_access.get_launch_access(project["id"])
    if not access["plan_subscription"]:
        raise LaunchRefused("PLAN_REQUIRED")
    attached = await deployments.get_site_domains(project)
    row = pydash.find(attached, {"domain": deployments.normalize_domain(domain)})
    if row is None:
        raise LaunchRefused("UNKNOWN_DOMAIN", 404)
    if row["activated_at"]:
        return None
    if not await deployments.is_servable(project, row):
        raise LaunchRefused("DOMAIN_NOT_VERIFIED", 409)
    conversation = await agent_service.get_current_conversation(project["id"], project["user_id"])
    try:
        return await deployments.activate_domain(project, conversation["id"], row["domain"])
    except deployments.DeploymentInProgress as error:
        raise LaunchRefused("BUSY") from error
