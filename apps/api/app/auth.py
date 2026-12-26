from __future__ import annotations

import hashlib
import inspect
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from .config import ApiKey

PluginManagementRole = Literal["admin", "owner", "collaborator", "none"]


@dataclass(frozen=True, slots=True)
class PluginManagementAccess:
    role: PluginManagementRole
    grant: dict[str, Any] | None = None


async def _call_store(store: Any, method: str, *args: Any, **kwargs: Any) -> Any:
    fn = getattr(store, method, None)
    if fn is None:
        return None
    result = fn(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result


class Role(StrEnum):
    CORE_ADMIN = "core_admin"
    ADMIN = "admin"
    USER = "user"


def normalize_role(role: str | None) -> Role:
    if role == Role.CORE_ADMIN:
        return Role.CORE_ADMIN
    if role == Role.ADMIN:
        return Role.ADMIN
    return Role.USER


def is_core_admin(user: Mapping | None) -> bool:
    return normalize_role(user.get("role") if user else None) == Role.CORE_ADMIN


def is_admin(user: Mapping | None) -> bool:
    return normalize_role(user.get("role") if user else None) in {Role.CORE_ADMIN, Role.ADMIN}


def can_manage_admins(user: Mapping | None) -> bool:
    return is_core_admin(user)


def can_publish_announcement(user: Mapping | None) -> bool:
    return is_core_admin(user)


def can_moderate_plugins(user: Mapping | None) -> bool:
    return is_admin(user)


def can_moderate_community(user: Mapping | None) -> bool:
    return is_admin(user)


def can_edit_plugin(user: Mapping | None, plugin: Mapping | None) -> bool:
    if not user or not plugin:
        return False
    if is_admin(user):
        return True
    return plugin.get("owner_user_id") == user.get("id")


def can_configure_plugin_cdn(user: Mapping | None, plugin: Mapping | None) -> bool:
    if not user or not plugin or not user.get("id"):
        return False
    return is_core_admin(user) or plugin.get("owner_user_id") == user["id"]


def can_manage_plugin_submission(user: Mapping | None, plugin: Mapping | None) -> bool:
    if not user or not plugin:
        return False
    return is_admin(user) or plugin.get("owner_user_id") == user.get("id")


async def resolve_plugin_management_access(
    store: Any,
    user: Mapping[str, Any] | None,
    plugin: Mapping[str, Any] | None,
    *,
    allow_admin: bool = True,
) -> PluginManagementAccess:
    if not user or not plugin or not user.get("id"):
        return PluginManagementAccess("none")
    if allow_admin and is_admin(user):
        owner_id = str(plugin.get("owner_user_id") or "")
        plugin_id = str(plugin.get("id") or "")
        grant = None
        if owner_id and plugin_id:
            grant = await _call_store(
                store,
                "find_active_plugin_management_grant",
                str(user["id"]),
                owner_user_id=owner_id,
                plugin_id=plugin_id,
            )
        return PluginManagementAccess("admin", grant)
    if plugin.get("owner_user_id") == user.get("id"):
        return PluginManagementAccess("owner")
    owner_id = str(plugin.get("owner_user_id") or "")
    plugin_id = str(plugin.get("id") or "")
    if not owner_id or not plugin_id:
        return PluginManagementAccess("none")
    grant = await _call_store(
        store,
        "find_active_plugin_management_grant",
        str(user["id"]),
        owner_user_id=owner_id,
        plugin_id=plugin_id,
    )
    if grant:
        return PluginManagementAccess("collaborator", grant)
    return PluginManagementAccess("none")


async def has_active_plugin_management_grant(
    store: Any,
    user: Mapping[str, Any] | None,
    plugin: Mapping[str, Any] | None,
) -> bool:
    if not user or not plugin or not user.get("id"):
        return False
    owner_id = str(plugin.get("owner_user_id") or "")
    plugin_id = str(plugin.get("id") or "")
    if not owner_id or not plugin_id:
        return False
    grant = await _call_store(
        store,
        "find_active_plugin_management_grant",
        str(user["id"]),
        owner_user_id=owner_id,
        plugin_id=plugin_id,
    )
    return grant is not None


async def can_edit_plugin_async(
    store: Any,
    user: Mapping[str, Any] | None,
    plugin: Mapping[str, Any] | None,
) -> bool:
    access = await resolve_plugin_management_access(store, user, plugin)
    return access.role != "none"


async def can_configure_plugin_cdn_async(
    store: Any,
    user: Mapping[str, Any] | None,
    plugin: Mapping[str, Any] | None,
) -> bool:
    if not user or not plugin or not user.get("id"):
        return False
    if is_core_admin(user) or plugin.get("owner_user_id") == user.get("id"):
        return True
    return await has_active_plugin_management_grant(store, user, plugin)


async def can_manage_plugin_submission_async(
    store: Any,
    user: Mapping[str, Any] | None,
    plugin: Mapping[str, Any] | None,
) -> bool:
    return await can_edit_plugin_async(store, user, plugin)


def can_issue_write_api_key(account_tier: str | None, has_oauth_binding: bool = False) -> bool:
    tier = str(account_tier or "")
    if tier in {"admin", "core_admin"}:
        return True
    return tier == "developer" and has_oauth_binding


def authenticate_api_key(
    auth_header: str | None, api_keys: list[ApiKey | Mapping]
) -> ApiKey | Mapping | None:
    token = _bearer_token(auth_header)
    if not token:
        return None
    return next((key for key in api_keys if _key_value(key) == token), None)


def require_api_key(
    auth_header: str | None,
    api_keys: list[ApiKey | Mapping],
    scope: str,
) -> tuple[bool, int, str]:
    key = authenticate_api_key(auth_header, api_keys)
    if not key:
        return (False, 401, "Missing or invalid API key")
    if scope and scope not in _key_scopes(key):
        return (False, 403, f"API key lacks scope: {scope}")
    return (True, 200, "")


def _bearer_token(auth_header: str | None) -> str:
    if not auth_header or not auth_header.startswith("Bearer "):
        return ""
    return auth_header.removeprefix("Bearer ").strip()


def _key_value(key: ApiKey | Mapping) -> str:
    return key.key if isinstance(key, ApiKey) else str(key.get("key", ""))


def _key_scopes(key: ApiKey | Mapping) -> tuple[str, ...]:
    return key.scopes if isinstance(key, ApiKey) else tuple(key.get("scopes", ()))


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    iterations = 260_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${digest.hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    try:
        algorithm, iterations, salt, expected = password_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode(),
            salt.encode(),
            int(iterations),
        ).hex()
        return secrets.compare_digest(digest, expected)
    except (ValueError, TypeError):
        return False
