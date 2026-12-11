"""Choose an installation credential for public repository data, never for authorization."""

import logging
from typing import Any

import httpx
from fastapi import HTTPException

from .config import Settings
from .git_sources.models import normalize_git_repo_key
from .github_app import get_installation_token
from .github_app_recheck import store_call


async def optional_installation_token(
    store: Any, settings: Settings, repo: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> str:
    if not store or not settings.github_app_enabled or not settings.github_app_configured:
        return ""

    installation = await store_call(
        store, "find_active_github_app_installation_for_repo", normalize_git_repo_key(repo)
    )
    if not installation:
        return ""
    try:
        return await get_installation_token(
            settings, installation["installation_id"], transport=transport
        )
    except HTTPException as exc:
        logging.getLogger(__name__).warning(
            "Installation token unavailable for %s (HTTP %s); using site credentials",
            repo,
            exc.status_code,
        )
        return ""
