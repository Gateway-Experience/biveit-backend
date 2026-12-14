# Intentions: a project's site on its domains -- the host's nginx in front of the site's container. The terms
# (docs/launchflow.txt, "Domains"):
#   attached  a project's rows in site_domains, in any state (a domain is only ever one project's)
#   servable  we can make it point at us on command: one we bought (we own it), an admin set or a subdomain of ours,
#             always; the user's
#             own only while its records check out right now (check_external_domain) -- we can't change those
#   active    the one domain we've fully set up for the site (certificate, container env, nginx) and serve. Set
#             only after that setup succeeds (deployments.activate_domain), and never undone by itself: it stays
#             active, and served, even if it stops being servable
# One nginx file per project (utils/nginx), so setting up another domain simply overwrites the last one's.
#
# Proving ownership of a user's own domain takes two DNS records: an A record pointing at the server (traffic,
# and the certificate -- or, behind a proxy like Cloudflare, traffic that reaches us anyway: reaches_server) and a
# TXT record at _biveit-verify.<domain> holding a token derived from the project and the domain -- so nothing is
# stored, and nobody can attach a domain that points at us but isn't theirs. And no AAAA record (unless it's a
# proxy's): Let's Encrypt tries IPv6 first, so one pointing at the domain's old host fails the certificate.
#
# WWW: a domain with a certificate of its own (not one of our subdomains, and not a www. one itself) also gets its
# www. twin served, as a redirect to it -- but only while www's traffic reaches us (reaches_server: the user's
# CNAME, the record we set on one we bought, or a proxy in front of us), and only if its certificate can be had. It's a best effort that never fails the domain's
# own setup: no www record just means no www. It isn't a site_domains row either -- it rides along with whatever
# domain is being served, and what's served of it is the nginx file (is_www_served). A www record added after the
# site went live is picked up by the launch sweep (deployments.ensure_www).
#
# A domain right under settings.prod_domain uses our wildcard certificate, which already exists. Every other
# one gets its own Let's Encrypt certificate from certbot's webroot challenge: the first one is answered by the
# catch-all server set up once on the host (docs/plans/deployments.md), renewals by the site's own port-80
# block. Needs passwordless sudo for certbot, on top of what utils/nginx needs.

import asyncio
import os
import re
from urllib.parse import urlsplit

import aiohttp
import dns.asyncresolver
import dns.exception
import pydash

from src.config import settings
from src.dto.projects import Project
from src.modules.deployments.constants import (
    DOMAIN_CHECK_NAMESERVERS,
    DOMAIN_CHECK_TIMEOUT_SECONDS,
    DOMAIN_PROOF_PREFIX,
    SITE_NGINX_TEMPLATE,
    SITE_PROBE_FILE,
    SITE_PROBE_TIMEOUT_SECONDS,
    SITE_WWW_REDIRECT_NGINX_TEMPLATE,
    SiteDomainKind,
)
from src.modules.deployments.repositories import site_domains as site_domains_repo
from src.modules.deployments.services import containers
from src.services import devenv
from src.utils import http, nginx, templates
from src.utils.logging import log_error
from src.utils.processes import run_command

# A plain host name, lower case: labels of letters, digits and inner hyphens, and a letters-only TLD. Strict
# on purpose -- a domain ends up in nginx's config and on certbot's command line.
_DOMAIN_PATTERN = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class InvalidDomain(ValueError):
    """Not a host name we'd serve a site on."""


class DomainNotReady(Exception):
    """A user's own domain whose records don't check out: setting it up would only fail (and cost a certificate
    attempt), so it isn't tried."""


class SiteSetupFailed(Exception):
    """A domain's certificate or nginx step failed -- the domain's side of a release, as opposed to the site's own
    (the build, the container)."""


async def get_site_domains(project: Project) -> list[dict]:
    """The domains attached to the project, oldest first: [{domain, kind, activated_at (None = not active),
    created_at}]."""
    return await site_domains_repo.find({"project_id": project["id"]})


async def get_active_domain(project: Project) -> str | None:
    """The domain the site is set up for and served on (see the top of this file), None before it has one."""
    active = pydash.find(await get_site_domains(project), lambda row: row["activated_at"] is not None)
    return active["domain"] if active else None


async def find_projects_with_active_domain(project_ids: list[int]) -> set[int]:
    """Which of these projects have an active domain (see the top of this file): the ones that have gone live."""
    return {row["project_id"] for row in await site_domains_repo.find_active(project_ids)}


async def is_servable(project: Project, site_domain: dict) -> bool:
    """Whether an attached domain (a site_domains row) is servable (see the top of this file). Only the user's own
    takes a look: a DNS lookup. [I/O: reads]"""
    # TODO: check if we need to check plan expiration here as well.
    if site_domain["kind"] != SiteDomainKind.EXTERNAL:
        return True
    return (await check_external_domain(project, site_domain["domain"]))["verified"]


async def check_domain_ready(project: Project, domain: str) -> None:
    """Before setting a domain up: a user's own one must have its records in place. Raises DomainNotReady."""
    site_domain = pydash.find(await get_site_domains(project), {"domain": domain})
    if site_domain and not await is_servable(project, site_domain):
        raise DomainNotReady(f"{domain}'s DNS records aren't found")


async def attach_domain(project: Project, domain: str, kind: SiteDomainKind) -> None:
    """Attach a domain to the project (kept if it's already there). Attaching never makes it active: that's setting
    it up (deployments.activate_domain). Raises InvalidDomain, DomainTaken."""
    await site_domains_repo.attach(project["id"], normalize_domain(domain), kind)


async def detach_domain(project: Project, domain: str) -> None:
    """Take a domain off the project, freeing the name. Only for one that isn't active: the site is served on that
    one, so it's switched away from first."""
    await site_domains_repo.detach(project["id"], domain)


async def find_taken_domains(project: Project, domains: list[str]) -> set[str]:
    """Which of `domains` are attached to some OTHER project. [I/O: reads]"""
    rows = await site_domains_repo.find_by_domains(domains)
    return {row["domain"] for row in rows if row["project_id"] != project["id"]}


async def check_external_domain(project: Project, domain: str) -> dict:
    """Whether a user's own domain can be attached to the project, and whether its DNS records are in place:
    {domain (normalized), blocked: None | "invalid" | "ours" | "taken", records: [{type, name, value, action,
    found}], verified}. action "add": a record the user must have (the A -- found too when a proxy in front of us gets
    the traffic here, see reaches_server -- and the TXT); "remove": one they must take off (any AAAA, listed only when
    there is one, and not behind a proxy: then it's the proxy's); "optional": the www CNAME, only for www.<domain> to work too.
    verified = every "add" found and no "remove" left. The lookups
    ask public resolvers, not the server's cache, so a record the user
    just added shows up as soon as it's out there. Without settings.public_hosting (a dev box), every record counts
    as found. [I/O: reads]"""
    try:
        normalized = normalize_domain(domain)
    except InvalidDomain:
        return {"domain": domain, "blocked": "invalid", "records": [], "verified": False}
    owners = await site_domains_repo.find({"domain": normalized})
    if _is_ours(normalized):
        blocked = "ours"
    elif owners and owners[0]["project_id"] != project["id"]:
        blocked = "taken"
    else:
        blocked = None
    proof_name = f"{DOMAIN_PROOF_PREFIX}.{normalized}"
    proof_value = f"biveit-verify={get_domain_proof_token(project, normalized)}"
    a_values, txt_values, aaaa_values = (
        await asyncio.gather(_resolve(normalized, "A"), _resolve(proof_name, "TXT"), _resolve(normalized, "AAAA"))
        if settings.public_hosting
        else ({settings.server_public_ip}, {proof_value}, set())
    )
    www_domain = to_www_domain(normalized)
    is_pointed_directly = settings.server_public_ip in a_values
    # Intentions: a proxy in front of us (Cloudflare and the like) answers DNS with its own addresses, so the A record
    # can't be ours -- the probe asks whether the traffic gets here anyway. Only asked when the A record isn't ours.
    # (asyncio.sleep(0, False): an awaitable False, for a check that needn't run.)
    is_proxied, www_reaches_us = await asyncio.gather(
        asyncio.sleep(0, False) if is_pointed_directly else reaches_server(normalized),
        reaches_server(www_domain) if www_domain else asyncio.sleep(0, False),
    )
    records = [
        {"type": "A", "name": normalized, "value": settings.server_public_ip, "action": "add", "found": is_pointed_directly or is_proxied},
        {"type": "TXT", "name": proof_name, "value": proof_value, "action": "add", "found": proof_value in txt_values},
        # Behind a proxy the AAAA is the proxy's, forwarding to us like its IPv4 one: nothing to take off then.
        *[{"type": "AAAA", "name": normalized, "value": value, "action": "remove", "found": True} for value in ([] if is_proxied else sorted(aaaa_values))],
        # Not needed for the domain itself: only so www.<domain> works too (see the top of this file).
        *([{"type": "CNAME", "name": www_domain, "value": normalized, "action": "optional", "found": www_reaches_us}] if www_domain else []),
    ]  # fmt: skip
    required_records = [record for record in records if record["action"] != "optional"]
    return {
        "domain": normalized,
        "blocked": blocked,
        "records": records,
        "verified": blocked is None
        and all(record["found"] == (record["action"] == "add") for record in required_records),
    }


async def is_pointed_at_server(domain: str) -> bool:
    """Whether public DNS answers `domain`'s A record with the server's address -- what Let's Encrypt needs before
    it can issue a certificate. Always yes without settings.public_hosting (a dev box). [I/O: reads]"""
    if not settings.public_hosting:
        return True
    return settings.server_public_ip in await _resolve(domain, "A")


async def reaches_server(domain: str) -> bool:
    """Whether plain-http traffic for `domain` lands on this server -- pointed straight at us, or through a proxy in
    front of us (Cloudflare and the like: their DNS answers with the proxy's address, so an A-record check says no).
    The question Let's Encrypt's webroot challenge asks too: fetch the probe file through the domain (redirects
    followed, like Let's Encrypt does) and see whether it's ours. Without the probe file (a server not set up for it)
    it falls back to is_pointed_at_server. Always yes without settings.public_hosting (a dev box).
    Fetching a URL a user's DNS decides where it goes: only a fixed path, a short timeout, and the answer is a yes/no
    -- nothing of the response goes anywhere. [I/O: reads]"""
    if not settings.public_hosting:
        return True
    token = await asyncio.to_thread(_read_probe_token)
    if not token:
        return await is_pointed_at_server(domain)
    try:
        async with http.session().get(
            f"http://{domain}/{SITE_PROBE_FILE}",
            max_redirects=3,
            timeout=aiohttp.ClientTimeout(total=SITE_PROBE_TIMEOUT_SECONDS),
        ) as response:
            body = await response.content.read(len(token) + 64)
    except (aiohttp.ClientError, TimeoutError):
        return False
    return response.status == 200 and body.decode(errors="replace").strip() == token


def _read_probe_token() -> str | None:
    """[I/O] The probe file's token, None when the server has none."""
    try:
        with open(os.path.join(settings.certbot_webroot, SITE_PROBE_FILE), encoding="utf-8") as probe_file:
            return probe_file.read().strip() or None
    except FileNotFoundError:
        return None


def get_domain_proof_token(project: Project, domain: str) -> str:
    """[Pure-ish] The token a user's TXT record must hold to prove `domain` is theirs for this project."""
    return devenv.derive_secret(f"project:{project['id']}:site-domain:{domain}", 32).lower()


def normalize_domain(domain: str) -> str:
    """[Pure] A domain the way we keep it: trimmed, lower case, no scheme / path / trailing dot. Raises
    InvalidDomain if what's left isn't a plain host name."""
    host = urlsplit(domain.strip().lower() if "://" in domain else f"//{domain.strip().lower()}").hostname or ""
    normalized = host.rstrip(".")
    if not _DOMAIN_PATTERN.match(normalized):
        raise InvalidDomain(f"not a domain: {domain}")
    return normalized


def get_default_domain(project: Project) -> str | None:
    """[Pure-ish] The subdomain of ours a project's site can always have, <project hash>.<prod_domain> (under our
    wildcard certificate, so nothing to set up for it). None without a prod_domain. Only a suggestion: a site is
    served on whatever's in its domains, this one included only once it's put there."""
    return f"{project['hash']}.{settings.prod_domain}" if settings.prod_domain else None


def to_site_urls(domains: list[str]) -> list[str]:
    """[Pure]"""
    return [f"https://{domain}" for domain in domains]


async def set_domains(project: Project, domains: list[str]) -> list[str]:
    """Admin only: make `domains` (normalized, deduped) exactly the project's, trusted as they are, the first one
    active, and return them. They take effect at the next deployment. Raises InvalidDomain, or DomainTaken when one
    is another project's (then nothing changes)."""
    normalized = pydash.uniq([normalize_domain(domain) for domain in domains])
    await site_domains_repo.replace(project["id"], normalized)
    if normalized:
        await site_domains_repo.activate(project["id"], normalized[0])
    return normalized


async def ensure_site(project: Project, domains: list[str]) -> None:
    """Make sure every one of `domains` (the active one, if any) has its certificate and routes to its container --
    or, with none, that there's no nginx site at all. Idempotent: certbot keeps a certificate that isn't due for
    renewal, and nginx is only reloaded when the file changes. Nothing at all without settings.public_hosting (a dev
    box): the site stays on its localhost port. Raises SiteSetupFailed."""
    if not settings.public_hosting:
        return
    site_path = _get_site_path(project)
    if not domains:
        await nginx.remove_site(site_path)
        return
    try:
        await _ensure_site_files(project, domains, site_path)
    except Exception as error:
        raise SiteSetupFailed(f"{', '.join(domains)}: {type(error).__name__}: {error}") from error


async def _ensure_site_files(project: Project, domains: list[str], site_path: str) -> None:
    """ensure_site's work: the certificates (the domains', then their www. twins' -- see the top of this file), then
    the nginx file."""
    # One at a time: certbot holds a lock while it runs.
    for domain in domains:
        if not _is_under_wildcard(domain):
            await _ensure_certificate(domain)
    www_hosts = [domain for domain in domains if await _ensure_www_certificate(project, domain)]
    site_blocks = [
        templates.render_template_file(
            SITE_NGINX_TEMPLATE,
            {
                "host": domain,
                "cert_name": settings.prod_domain if _is_under_wildcard(domain) else domain,
                "project_id": project["id"],
                "site_port": containers.get_site_port(project["id"]),
                "settings": settings,
            },
        )
        for domain in domains
    ]
    www_blocks = [
        templates.render_template_file(
            SITE_WWW_REDIRECT_NGINX_TEMPLATE,
            {"host": domain, "www_host": to_www_domain(domain), "project_id": project["id"], "settings": settings},
        )
        for domain in www_hosts
    ]
    await nginx.ensure_site(site_path, "\n".join([*site_blocks, *www_blocks]))


async def _ensure_www_certificate(project: Project, domain: str) -> bool:
    """Whether `domain`'s www. twin can be served: it has one, public DNS points it at us, and it has its
    certificate (got here if it hadn't). Never raises -- a failure is logged and just means no www this time, as
    it must never take the domain's own setup down with it."""
    www_domain = to_www_domain(domain)
    if www_domain is None or not await reaches_server(www_domain):
        return False
    try:
        await _ensure_certificate(www_domain)
    except Exception as error:
        log_error(error, f"no certificate for {www_domain}", {"project_id": project["id"], "domain": www_domain})
        return False
    return True


def to_www_domain(domain: str) -> str | None:
    """[Pure-ish] The www. twin served alongside `domain` (see the top of this file), or None when it has none: a
    subdomain of ours (under the wildcard certificate, and not ours to hand out), or one that's www. already."""
    return None if _is_under_wildcard(domain) or domain.startswith("www.") else f"www.{domain}"


async def is_www_served(project: Project, domain: str) -> bool:
    """Whether the site's nginx file already serves `domain`'s www. twin -- the file is the record of it. [I/O:
    reads]"""
    www_domain = to_www_domain(domain)
    site_text = await nginx.read_site(_get_site_path(project))
    return bool(www_domain and site_text and f"server_name {www_domain};" in site_text)


def _get_site_path(project: Project) -> str:
    """[Pure-ish]"""
    return os.path.join(settings.nginx_sites_dir, f"biveit-site-{project['id']}.conf")


def _is_under_wildcard(domain: str) -> bool:
    """[Pure-ish] Whether our *.<prod_domain> certificate covers `domain` -- exactly one label under it, since a
    wildcard doesn't reach deeper."""
    prefix = domain.removesuffix(f".{settings.prod_domain}")
    return bool(settings.prod_domain) and prefix != domain and "." not in prefix


async def _ensure_certificate(domain: str) -> None:
    """A certificate for `domain`, named after it (so its files are /etc/letsencrypt/live/<domain>/). A quick
    no-op when there's one that isn't due for renewal.

    Let's Encrypt checks we own the domain by fetching http://<domain>/.well-known/acme-challenge/<token>, a file
    certbot drops in the webroot. So before this can work:
    - Once per server (docs/plans/deployments.md, "Server setup"): certbot installed, the webroot folder, port 80
      open, a catch-all port-80 nginx server answering the challenge path for ANY domain (a new domain has no site
      file of its own yet), sudoers for `certbot certonly *`, and the renewal hook that reloads nginx.
    - Once per domain: an A record pointing at this server, and no AAAA pointing elsewhere (Let's Encrypt tries
      IPv6 first). `www.` is a domain of its own. Nothing else -- the site doesn't have to be up.
    Not called for subdomains of prod_domain: the wildcard certificate covers them (_is_under_wildcard).
    """
    await run_command(
        [
            "sudo",
            "-n",
            "certbot",
            "certonly",
            "--webroot",
            f"--webroot-path={settings.certbot_webroot}",
            f"--cert-name={domain}",
            f"--domains={domain}",
            "--non-interactive",
            "--agree-tos",
            "--keep-until-expiring",
            *(
                [f"--email={settings.certbot_email}"]
                if settings.certbot_email
                else ["--register-unsafely-without-email"]
            ),
        ]
    )


def _is_ours(domain: str) -> bool:
    """[Pure-ish] Whether a domain is one of the platform's own (the app's, the dev / prod sites' -- by their
    registered domain, e.g. anything under biveitapp.com): never a user's to bring."""
    ours = pydash.compact([settings.dev_domain, settings.prod_domain, urlsplit(settings.frontend_url).hostname or ""])
    registered = {".".join(host.split(".")[-2:]) for host in ours if "." in host}
    return any(domain == parent or domain.endswith(f".{parent}") for parent in registered)


async def _resolve(name: str, record_type: str) -> set[str]:
    """[I/O] The values of a DNS name's records of one type (TXT strings unquoted), from public resolvers; empty
    when there are none (or the lookup fails -- to the caller that's "not found yet")."""
    resolver = dns.asyncresolver.Resolver(configure=False)
    resolver.nameservers = DOMAIN_CHECK_NAMESERVERS
    try:
        answer = await resolver.resolve(name, record_type, lifetime=DOMAIN_CHECK_TIMEOUT_SECONDS)
    except dns.exception.DNSException:
        return set()
    if record_type == "TXT":
        return {b"".join(record.strings).decode(errors="replace") for record in answer}
    return {record.to_text() for record in answer}
