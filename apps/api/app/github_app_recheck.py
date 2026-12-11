"""Match GitHub installation grants and repository bindings to their saved evidence."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx
from fastapi import HTTPException

from .artifacts.archive import resolved_github_repo_url


async def store_call(store: Any, method: str, *args: Any, **kwargs: Any) -> Any:
    value = getattr(store, method)(*args, **kwargs)
    return await value if inspect.isawaitable(value) else value


RUNTIME_GITHUB_APP_OPTION_KEYS = (
    "GITHUB_APP_ENABLED",
    "GITHUB_APP_ID",
    "GITHUB_APP_SLUG",
    "GITHUB_APP_CLIENT_ID",
    "GITHUB_APP_CALLBACK_URL",
)


async def runtime_github_app_settings(app: Any) -> Any:
    """Merge persisted GITHUB_APP_* options so every worker sees admin updates."""
    settings = app.state.settings
    list_options = getattr(app.state.store, "list_options", None)
    with_updates = getattr(settings, "with_updates", None)
    if not callable(list_options) or not callable(with_updates):
        return settings
    options = list_options()
    if inspect.isawaitable(options):
        options = await options
    if not isinstance(options, Mapping):
        return settings
    updates = {
        key.lower(): (
            str(options[key]).strip().lower() in {"1", "true", "yes", "on"}
            if key == "GITHUB_APP_ENABLED"
            else str(options[key])
        )
        for key in RUNTIME_GITHUB_APP_OPTION_KEYS
        if key in options
    }
    return with_updates(**updates) if updates else settings


def app_available(settings: Any) -> bool:
    return bool(settings and settings.github_app_enabled and settings.github_app_configured)


def uses_installation(proof: Mapping[str, Any]) -> bool:
    return bool(proof.get("installation_id")) or "github_app" in (
        proof.get("verification_method"),
        proof.get("auth_source"),
        proof.get("mode"),
    )


def grant_changed() -> HTTPException:
    return HTTPException(
        403,
        {
            "code": "github_app_authorization_changed",
            "error": "GitHub App 安装授权已撤销或仓库归属已变化",
        },
    )


def installation_owner_id(proof: Mapping[str, Any]) -> str:
    user_id = proof.get("user_id")
    if not isinstance(user_id, str) or not user_id or user_id != proof.get("plugin_owner_user_id"):
        raise HTTPException(
            403, {"code": "github_app_owner_mismatch", "error": "安装授权必须属于插件维护者的主号"}
        )
    return user_id


async def require_linked_installation(store: Any, proof: Mapping[str, Any], repo: str) -> None:
    user_id = installation_owner_id(proof)
    row = await store_call(store, "find_active_github_app_repo_for_user", user_id, repo)
    if not same_grant(row, proof):
        raise grant_changed()


def same_grant(row: Mapping[str, Any] | None, proof: Mapping[str, Any]) -> bool:
    return bool(
        row
        and all(
            proof.get(key) and str(row.get(column) or "") == str(proof[key])
            for key, column in (
                ("installation_id", "installation_id"),
                ("id", "repo_external_id"),
                ("owner_id", "owner_id"),
            )
        )
    )


def matches_binding(proof: Mapping[str, Any], binding: Mapping[str, Any] | None) -> bool:
    generation = proof.get("binding_generation")
    legacy = (
        generation is None
        and (proof.get("provider") or "github") == "github"
        and not uses_installation(proof)
    )
    if not legacy and (type(generation) is not int or generation < 1):
        return False
    if binding is None:
        return legacy
    return (
        binding["revoked_at"] is None
        and binding["user_id"] == proof.get("user_id")
        and binding["binding_generation"] == (1 if legacy else generation)
        and str(binding["repo_external_id"]) == str(proof.get("id") or "")
        and str(binding["owner_id"]) == str(proof.get("owner_id") or "")
        and (binding.get("verification_method") or "oauth")
        == ("github_app" if uses_installation(proof) else "oauth")
        and (binding.get("installation_id") or "") == (proof.get("installation_id") or "")
        and binding["provider"] == (proof.get("provider") or "github")
    )


async def lock_installation_grant(db: Any, proof: Mapping[str, Any], repo: str) -> None:
    present = await db.fetchval(
        """SELECT true FROM market_github_app_installations i
             JOIN market_github_app_installation_repos r USING (installation_id)
            WHERE i.installation_id=$1 AND i.status='active' AND i.linked_user_id=$2
              AND r.normalized_repo=$3 AND r.repo_external_id=$4 AND r.owner_id=$5
              AND i.account_id=r.owner_id AND r.active AND NOT (r.is_private OR r.is_archived OR r.disabled)
            FOR SHARE OF i,r""",
        str(proof.get("installation_id") or ""),
        installation_owner_id(proof),
        repo,
        str(proof.get("id") or ""),
        str(proof.get("owner_id") or ""),
    )
    if not present:
        raise grant_changed()


async def require_current_binding(store: Any, proof: Mapping[str, Any], repo: str) -> None:
    binding = await store_call(store, "get_active_git_repository_binding", repo)
    if not matches_binding(proof, binding):
        raise HTTPException(
            403, {"code": "git_binding_changed", "error": "仓库绑定已撤销或变更，请重新授权"}
        )


async def recheck_installation(
    store: Any,
    settings: Any,
    proof: Mapping[str, Any],
    repo: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    installation_repository_loader: Callable[[str], Awaitable[Mapping[str, Any]]] | None = None,
) -> Mapping[str, Any]:
    from .github_app import fetch_installation_repository_data, github_id

    if not app_available(settings) or resolved_github_repo_url(proof.get("repo")) != repo:
        raise grant_changed()
    await require_linked_installation(store, proof, repo)
    if installation_repository_loader is None:
        current = await fetch_installation_repository_data(
            settings,
            proof["installation_id"],
            repo,
            str(proof["id"]),
            transport=transport,
        )
    else:
        current = await installation_repository_loader(repo)
    if (
        not isinstance(current, Mapping)
        or current.get("private") is not False
        or current.get("archived") is not False
        or current.get("disabled", False) is not False
        or resolved_github_repo_url(f"https://github.com/{current.get('full_name') or ''}") != repo
        or github_id(current.get("id")) != str(proof["id"])
        or not isinstance(current.get("owner"), Mapping)
        or github_id(current["owner"].get("id")) != str(proof["owner_id"])
    ):
        raise grant_changed()
    await require_current_binding(store, proof, repo)
    return current
