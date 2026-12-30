"""Plugin management delegation grants, shared validation and in-memory operations."""

from __future__ import annotations

import inspect
import uuid
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any
from typing import Concatenate, Literal, ParamSpec, Protocol, TypedDict, TypeVar

from fastapi import HTTPException

from .github_app_recheck import uses_installation

Record = dict[str, Any]
GrantScope = Literal["selected", "all_future"]
GrantStatus = Literal["pending", "active", "expired", "declined", "revoked", "left"]
GrantActorField = Literal["owner_user_id", "grantee_user_id"]


class _StoredGrant(TypedDict):
    id: str
    owner_user_id: str
    grantee_user_id: str
    scope: GrantScope
    status: GrantStatus
    note: str
    invited_at: str
    expires_at: str | None
    accepted_at: str | None
    ended_at: str | None
    updated_at: str


class _PluginRecord(TypedDict):
    id: str
    owner_user_id: str


class _GrantState(TypedDict):
    pluginManagementGrants: dict[str, _StoredGrant]
    pluginManagementGrantPlugins: dict[str, list[str]]
    plugins: list[_PluginRecord]


class _MemoryGrantStoreProtocol(Protocol):
    state: _GrantState
    _lock: AbstractContextManager[object]

    def get_plugin(self, plugin_id: str) -> Mapping[str, object] | None:
        raise NotImplementedError

    def get_user_by_id(self, user_id: str) -> Mapping[str, object] | None:
        raise NotImplementedError

    def _mem_grant_expire_locked(self, grant: _StoredGrant, now: str) -> bool:
        raise NotImplementedError

    def _mem_grant_require_plugins_locked(self, owner_user_id: str, plugin_ids: list[str]) -> None:
        raise NotImplementedError

    def _mem_grant_record_locked(self, grant: Mapping[str, object]) -> Record:
        raise NotImplementedError

    def _mem_grant_transition(
        self,
        grant_id: str,
        actor_user_id: str,
        *,
        actor_field: GrantActorField,
        allowed_statuses: set[GrantStatus],
        target_status: GrantStatus,
        expired_code: bool = False,
        not_found_message: str = "协作授权不存在",
    ) -> Record:
        raise NotImplementedError


class _GrantLookup(Protocol):
    def __call__(
        self,
        grantee_user_id: str,
        *,
        owner_user_id: str | None = None,
        plugin_id: str | None = None,
        grant_id: str | None = None,
    ) -> Record | None | Awaitable[Record | None]:
        raise NotImplementedError


P = ParamSpec("P")
R = TypeVar("R")


def _mapping_text(source: Mapping[str, object], key: str) -> str:
    return str(source.get(key) or "")


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


GRANT_SCOPES: frozenset[GrantScope] = frozenset({"selected", "all_future"})
LIVE_GRANT_STATUSES: frozenset[GrantStatus] = frozenset({"pending", "active"})
DEFAULT_GRANT_TTL = timedelta(days=7)
MAX_GRANT_NOTE_LENGTH = 300


def grant_error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "error": message})


def grant_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def parse_grant_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def new_grant_id() -> str:
    return f"grant_{uuid.uuid4().hex}"


def normalize_plugin_ids(plugin_ids: list[str] | None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in plugin_ids or []:
        item = str(value or "").strip()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def grant_is_expired(grant: Mapping[str, object], now: datetime | None = None) -> bool:
    if grant.get("status") != "pending":
        return False
    expires_at = parse_grant_time(grant.get("expires_at"))
    return expires_at is None or expires_at <= (now or datetime.now(UTC))


def grant_covers_plugin(
    grant: Mapping[str, object],
    plugin: Mapping[str, object] | None,
    plugin_ids: list[str] | None = None,
    *,
    require_all_future: bool = False,
) -> bool:
    if not plugin or grant.get("status") != "active":
        return False
    owner_id = str(grant.get("owner_user_id") or "")
    if not owner_id or str(plugin.get("owner_user_id") or "") != owner_id:
        return False
    if grant.get("scope") == "all_future":
        return True
    if require_all_future or grant.get("scope") != "selected":
        return False
    selected = plugin_ids if plugin_ids is not None else _string_list(grant.get("plugin_ids"))
    return str(plugin.get("id") or "") in selected


def user_summary(user: Mapping[str, object] | None) -> dict[str, str]:
    source = user or {}
    username = str(
        source.get("public_username")
        or source.get("github_login")
        or source.get("internal_username")
        or ""
    ).strip()
    display_name = str(
        source.get("github_name") or source.get("name") or source.get("nickname") or username
    ).strip()
    avatar_url = str(source.get("uploaded_avatar_url") or source.get("avatar_url") or "").strip()
    return {"username": username, "display_name": display_name, "avatar_url": avatar_url}


def plugin_grant_summary(plugin: Mapping[str, object]) -> dict[str, object]:
    return {
        "id": str(plugin.get("id") or ""),
        "name": str(plugin.get("name") or ""),
        "display_name": str(plugin.get("display_name") or ""),
        "status": str(plugin.get("status") or ""),
        "cdn_enabled": plugin.get("cdn_enabled", True) is True,
    }


def validate_grant_scope(
    scope: str,
    plugin_ids: list[str] | None,
    note: str = "",
) -> tuple[GrantScope, list[str]]:
    if scope != "selected" and scope != "all_future":
        raise grant_error(400, "plugin_grant_invalid_scope", "无效的协作授权范围")
    if len(note) > MAX_GRANT_NOTE_LENGTH:
        raise grant_error(400, "plugin_grant_note_too_long", "邀请备注不能超过 300 字")
    if scope == "selected":
        selected = normalize_plugin_ids(plugin_ids)
        if not selected:
            raise grant_error(
                400,
                "plugin_grant_plugins_required",
                "指定插件授权至少需要保留一个插件，如需移除全部权限请直接撤销授权",
            )
        return scope, selected
    return scope, []


async def require_active_delegated_grant(
    store: object, plugin: Mapping[str, object], proof: Mapping[str, object]
) -> Record | None:
    grant_id = str(proof.get("management_grant_id") or "")
    owner_id = str(plugin.get("owner_user_id") or "")
    proof_user_id = str(proof.get("user_id") or "")
    delegated = bool(grant_id) or (
        not uses_installation(proof)
        and proof.get("mode") != "site_admin"
        and bool(proof_user_id)
        and proof_user_id != owner_id
    )
    if not delegated:
        return None
    fn: _GrantLookup | None = getattr(store, "find_active_plugin_management_grant", None)
    grant: Record | None | Awaitable[Record | None] = (
        fn(
            proof_user_id,
            owner_user_id=owner_id,
            plugin_id=str(plugin.get("id") or ""),
            grant_id=grant_id or None,
        )
        if fn is not None
        else None
    )
    if inspect.isawaitable(grant):
        grant = await grant
    if not grant:
        raise grant_error(
            403,
            "plugin_management_grant_revoked",
            "协作者管理授权已撤销、退出或不再覆盖该插件",
        )
    return grant


def grant_locked(
    method: Callable[Concatenate[_MemoryGrantStoreProtocol, P], R],
) -> Callable[Concatenate[_MemoryGrantStoreProtocol, P], R]:
    @wraps(method)
    def wrapped(self: _MemoryGrantStoreProtocol, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapped


class MemoryPluginGrantStore:
    """In-memory plugin management grants with expiry normalization and live-pair uniqueness."""

    def _mem_grant_expire_locked(
        self: _MemoryGrantStoreProtocol, grant: _StoredGrant, now: str
    ) -> bool:
        if not grant_is_expired(grant):
            return False
        grant.update(status="expired", ended_at=now, updated_at=now)
        return True

    def _mem_grant_require_plugins_locked(
        self: _MemoryGrantStoreProtocol, owner_user_id: str, plugin_ids: list[str]
    ) -> None:
        for plugin_id in plugin_ids:
            plugin = self.get_plugin(plugin_id)
            if not plugin or plugin.get("owner_user_id") != owner_user_id:
                raise grant_error(
                    400,
                    "plugin_grant_invalid_plugins",
                    "指定插件不存在或不属于当前主号",
                )

    def _mem_grant_record_locked(
        self: _MemoryGrantStoreProtocol, grant: Mapping[str, object]
    ) -> Record:
        grant_id = str(grant["id"])
        plugin_ids = list(self.state["pluginManagementGrantPlugins"].get(grant_id, []))
        owner = user_summary(self.get_user_by_id(str(grant["owner_user_id"])))
        grantee = user_summary(self.get_user_by_id(str(grant["grantee_user_id"])))
        plugins = []
        for plugin_id in plugin_ids:
            plugin = self.get_plugin(plugin_id)
            if plugin:
                plugins.append(plugin_grant_summary(plugin))
        return {
            **deepcopy(dict(grant)),
            "owner_username": owner["username"],
            "owner_display_name": owner["display_name"],
            "owner_avatar_url": owner["avatar_url"],
            "grantee_username": grantee["username"],
            "grantee_display_name": grantee["display_name"],
            "grantee_avatar_url": grantee["avatar_url"],
            "plugin_ids": plugin_ids,
            "plugins": plugins,
        }

    @grant_locked
    def create_plugin_management_grant(
        self: _MemoryGrantStoreProtocol,
        owner_user_id: str,
        grantee_user_id: str,
        scope: str,
        plugin_ids: list[str] | None,
        note: str = "",
        expires_at: str | None = None,
    ) -> Record:
        owner_id = str(owner_user_id or "").strip()
        grantee_id = str(grantee_user_id or "").strip()
        if not owner_id or not grantee_id:
            raise grant_error(400, "plugin_grant_invalid_user", "主号与协作者不能为空")
        if owner_id == grantee_id:
            raise grant_error(400, "plugin_grant_self_invite", "不能邀请自己作为协作者")
        if not self.get_user_by_id(owner_id) or not self.get_user_by_id(grantee_id):
            raise grant_error(404, "user_not_found", "主号或协作者不存在")
        scope, selected = validate_grant_scope(scope, plugin_ids, note)
        self._mem_grant_require_plugins_locked(owner_id, selected)
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat().replace("+00:00", "Z")
        for grant in self.state["pluginManagementGrants"].values():
            if grant["owner_user_id"] == owner_id and grant["grantee_user_id"] == grantee_id:
                self._mem_grant_expire_locked(grant, now)
                if grant["status"] in LIVE_GRANT_STATUSES:
                    raise grant_error(
                        409,
                        "plugin_grant_conflict",
                        "该协作者已存在待接受或生效中的授权，请先撤销或等待处理",
                    )
        expiry = parse_grant_time(expires_at) or (now_dt + DEFAULT_GRANT_TTL)
        grant_id = new_grant_id()
        grant: _StoredGrant = {
            "id": grant_id,
            "owner_user_id": owner_id,
            "grantee_user_id": grantee_id,
            "scope": scope,
            "status": "pending",
            "note": str(note or "").strip(),
            "invited_at": now,
            "expires_at": expiry.isoformat().replace("+00:00", "Z"),
            "accepted_at": None,
            "ended_at": None,
            "updated_at": now,
        }
        self.state["pluginManagementGrants"][grant_id] = grant
        self.state["pluginManagementGrantPlugins"][grant_id] = selected
        return self._mem_grant_record_locked(grant)

    @grant_locked
    def get_plugin_management_grant(
        self: _MemoryGrantStoreProtocol, grant_id: str
    ) -> Record | None:
        grant = self.state["pluginManagementGrants"].get(str(grant_id))
        if not grant:
            return None
        self._mem_grant_expire_locked(grant, grant_now())
        return self._mem_grant_record_locked(grant)

    @grant_locked
    def list_plugin_management_grants(
        self: _MemoryGrantStoreProtocol, user_id: str
    ) -> dict[str, list[Record]]:
        uid = str(user_id)
        now = grant_now()
        outgoing: list[Record] = []
        incoming: list[Record] = []
        for grant in self.state["pluginManagementGrants"].values():
            is_owner = grant["owner_user_id"] == uid
            is_grantee = grant["grantee_user_id"] == uid
            if not is_owner and not is_grantee:
                continue
            self._mem_grant_expire_locked(grant, now)
            record = self._mem_grant_record_locked(grant)
            if is_owner:
                outgoing.append(record)
            if is_grantee:
                incoming.append(record)

        def sort_key(record: Mapping[str, object]) -> tuple[str, str]:
            return _mapping_text(record, "updated_at"), _mapping_text(record, "id")

        outgoing.sort(key=sort_key, reverse=True)
        incoming.sort(key=sort_key, reverse=True)
        return {"outgoing": outgoing, "incoming": incoming}

    @grant_locked
    def update_plugin_management_grant(
        self: _MemoryGrantStoreProtocol,
        grant_id: str,
        owner_user_id: str,
        *,
        scope: str,
        plugin_ids: list[str] | None,
    ) -> Record:
        grant = self.state["pluginManagementGrants"].get(str(grant_id))
        if not grant:
            raise grant_error(404, "plugin_grant_not_found", "协作授权不存在")
        if grant["owner_user_id"] != str(owner_user_id):
            raise grant_error(403, "plugin_grant_forbidden", "只有主号可以修改该授权")
        now = grant_now()
        if grant["status"] == "expired" or self._mem_grant_expire_locked(grant, now):
            raise grant_error(409, "plugin_grant_expired", "授权邀请已过期，请重新发起邀请")
        if grant["status"] not in LIVE_GRANT_STATUSES:
            raise grant_error(409, "plugin_grant_not_editable", "当前状态的授权不可修改")
        scope, selected = validate_grant_scope(scope, plugin_ids)
        self._mem_grant_require_plugins_locked(grant["owner_user_id"], selected)
        grant.update(scope=scope, updated_at=now)
        self.state["pluginManagementGrantPlugins"][str(grant_id)] = selected
        return self._mem_grant_record_locked(grant)

    def _mem_grant_transition(
        self: _MemoryGrantStoreProtocol,
        grant_id: str,
        actor_user_id: str,
        *,
        actor_field: GrantActorField,
        allowed_statuses: set[GrantStatus],
        target_status: GrantStatus,
        expired_code: bool = False,
        not_found_message: str = "协作授权不存在",
    ) -> Record:
        grant = self.state["pluginManagementGrants"].get(str(grant_id))
        if not grant:
            raise grant_error(404, "plugin_grant_not_found", not_found_message)
        if grant[actor_field] != str(actor_user_id):
            raise grant_error(403, "plugin_grant_forbidden", "无权操作该协作授权")
        now = grant_now()
        if expired_code and (
            grant["status"] == "expired" or self._mem_grant_expire_locked(grant, now)
        ):
            raise grant_error(409, "plugin_grant_expired", "授权邀请已过期，请重新发起邀请")
        self._mem_grant_expire_locked(grant, now)
        if grant["status"] not in allowed_statuses:
            raise grant_error(409, "plugin_grant_invalid_state", "当前授权状态不允许该操作")
        if target_status == "active":
            grant.update(status=target_status, accepted_at=now, updated_at=now)
        else:
            grant.update(status=target_status, ended_at=now, updated_at=now)
        return self._mem_grant_record_locked(grant)

    @grant_locked
    def accept_plugin_management_grant(
        self: _MemoryGrantStoreProtocol, grant_id: str, grantee_user_id: str
    ) -> Record:
        return self._mem_grant_transition(
            grant_id,
            grantee_user_id,
            actor_field="grantee_user_id",
            allowed_statuses={"pending"},
            target_status="active",
            expired_code=True,
        )

    @grant_locked
    def decline_plugin_management_grant(
        self: _MemoryGrantStoreProtocol, grant_id: str, grantee_user_id: str
    ) -> Record:
        return self._mem_grant_transition(
            grant_id,
            grantee_user_id,
            actor_field="grantee_user_id",
            allowed_statuses={"pending"},
            target_status="declined",
            expired_code=True,
        )

    @grant_locked
    def revoke_plugin_management_grant(
        self: _MemoryGrantStoreProtocol,
        grant_id: str,
        actor_user_id: str,
        *,
        allow_admin: bool = False,
    ) -> Record:
        grant = self.state["pluginManagementGrants"].get(str(grant_id))
        if not grant:
            raise grant_error(404, "plugin_grant_not_found", "协作授权不存在")
        if grant["owner_user_id"] != str(actor_user_id) and not allow_admin:
            raise grant_error(403, "plugin_grant_forbidden", "只有主号或管理员可以撤销该授权")
        now = grant_now()
        if self._mem_grant_expire_locked(grant, now):
            raise grant_error(409, "plugin_grant_expired", "授权邀请已过期，无需撤销")
        if grant["status"] not in LIVE_GRANT_STATUSES:
            raise grant_error(409, "plugin_grant_invalid_state", "当前授权状态不可撤销")
        grant.update(status="revoked", ended_at=now, updated_at=now)
        return self._mem_grant_record_locked(grant)

    @grant_locked
    def leave_plugin_management_grant(
        self: _MemoryGrantStoreProtocol, grant_id: str, grantee_user_id: str
    ) -> Record:
        return self._mem_grant_transition(
            grant_id,
            grantee_user_id,
            actor_field="grantee_user_id",
            allowed_statuses={"active"},
            target_status="left",
        )

    @grant_locked
    def find_active_plugin_management_grant(
        self: _MemoryGrantStoreProtocol,
        grantee_user_id: str,
        *,
        owner_user_id: str | None = None,
        plugin_id: str | None = None,
        grant_id: str | None = None,
        require_all_future: bool = False,
    ) -> Record | None:
        uid = str(grantee_user_id or "")
        if not uid:
            return None
        plugin = self.get_plugin(str(plugin_id)) if plugin_id else None
        if plugin_id and not plugin:
            return None
        matches: list[_StoredGrant] = []
        for grant in self.state["pluginManagementGrants"].values():
            if grant["grantee_user_id"] != uid or grant["status"] != "active":
                continue
            if grant_id is not None and grant["id"] != str(grant_id):
                continue
            if owner_user_id is not None and grant["owner_user_id"] != str(owner_user_id):
                continue
            if plugin_id:
                selected = list(self.state["pluginManagementGrantPlugins"].get(grant["id"], []))
                if not grant_covers_plugin(
                    grant, plugin, selected, require_all_future=require_all_future
                ):
                    continue
            elif require_all_future and grant["scope"] != "all_future":
                continue
            matches.append(grant)
        if not matches:
            return None
        matches.sort(key=lambda item: (item["updated_at"], item["id"]), reverse=True)
        return self._mem_grant_record_locked(matches[0])

    @grant_locked
    def list_delegated_plugins_for_user(
        self: _MemoryGrantStoreProtocol, grantee_user_id: str
    ) -> list[Record]:
        uid = str(grantee_user_id or "")
        if not uid:
            return []
        by_plugin: dict[str, tuple[_StoredGrant, Mapping[str, object]]] = {}
        for grant in self.state["pluginManagementGrants"].values():
            if grant["grantee_user_id"] != uid or grant["status"] != "active":
                continue
            owner_id = grant["owner_user_id"]
            if owner_id == uid:
                continue
            owner = self.get_user_by_id(owner_id)
            if not owner:
                continue
            selected = set(self.state["pluginManagementGrantPlugins"].get(grant["id"], []))
            for plugin in self.state["plugins"]:
                if plugin.get("owner_user_id") != owner_id:
                    continue
                if grant["scope"] == "selected" and plugin["id"] not in selected:
                    continue
                previous = by_plugin.get(plugin["id"])
                if previous is None or (grant["updated_at"], grant["id"]) > (
                    previous[0]["updated_at"],
                    previous[0]["id"],
                ):
                    by_plugin[plugin["id"]] = (grant, owner)
        owner_cache: dict[str, dict[str, str]] = {}
        result: list[Record] = []
        for plugin in self.state["plugins"]:
            entry = by_plugin.get(plugin["id"])
            if entry is None:
                continue
            grant, owner = entry
            owner_info = owner_cache.setdefault(str(owner["id"]), user_summary(owner))
            result.append(
                {
                    **deepcopy(plugin),
                    "delegated_grant_id": grant["id"],
                    "delegated_scope": grant["scope"],
                    "delegated_owner_user_id": grant["owner_user_id"],
                    "delegated_owner_username": owner_info["username"],
                    "delegated_owner_display_name": owner_info["display_name"],
                    "management_role": "collaborator",
                }
            )
        return result

    @grant_locked
    def has_any_active_incoming_plugin_grant(
        self: _MemoryGrantStoreProtocol, grantee_user_id: str
    ) -> bool:
        uid = str(grantee_user_id or "")
        return any(
            grant["grantee_user_id"] == uid and grant["status"] == "active"
            for grant in self.state["pluginManagementGrants"].values()
        )
