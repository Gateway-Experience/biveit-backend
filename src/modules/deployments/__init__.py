# The deployments module -- putting a project's site in production: whatever's in its workspace, built into an
# image and running in its own container on the platform's machine, on the user's domains, with its own prod
# database and Redis. Also: where that stands (what's live, whether there's anything new to deploy) and the
# history of it, and downloading the project's code (the same workspace repo, zipped).
#
# Each deployment is a git commit of the workspace; retries pick up where the last attempt got to, and a
# deployment that never comes up rolls back to what was live. services/deployments.py has the full story,
# services/__init__.py what each file owns (repositories/ holds its own table, site_domains). Server setup it needs (sudo for certbot, the ACME catch-all):
# docs/plans/deployments.md.
# Callers import THIS package (`from src.modules import deployments`), not the files.

from src.modules.deployments.constants import SiteDomainKind
from src.modules.deployments.repositories.site_domains import DomainTaken
from src.modules.deployments.services.deployments import (
    DeploymentCooldown,
    DeploymentInProgress,
    NothingToDeploy,
    activate_domain,
    deploy,
    ensure_www,
    get_activation,
    get_deployment_status,
    get_domain_switch,
    list_deployments,
)
from src.modules.deployments.services.sites import (
    DomainNotReady,
    InvalidDomain,
    attach_domain,
    check_external_domain,
    detach_domain,
    find_projects_with_active_domain,
    find_taken_domains,
    get_active_domain,
    get_default_domain,
    get_site_domains,
    is_pointed_at_server,
    is_servable,
    normalize_domain,
    set_domains,
    to_site_urls,
    to_www_domain,
)
from src.modules.deployments.services.sources import NothingToDownload, archive_workspace

__all__ = [
    "DeploymentCooldown",
    "DeploymentInProgress",
    "DomainNotReady",
    "DomainTaken",
    "InvalidDomain",
    "NothingToDeploy",
    "NothingToDownload",
    "SiteDomainKind",
    "activate_domain",
    "archive_workspace",
    "attach_domain",
    "check_external_domain",
    "deploy",
    "detach_domain",
    "ensure_www",
    "find_projects_with_active_domain",
    "find_taken_domains",
    "get_activation",
    "get_active_domain",
    "get_default_domain",
    "get_deployment_status",
    "get_domain_switch",
    "get_site_domains",
    "is_pointed_at_server",
    "is_servable",
    "list_deployments",
    "normalize_domain",
    "set_domains",
    "to_site_urls",
    "to_www_domain",
]
