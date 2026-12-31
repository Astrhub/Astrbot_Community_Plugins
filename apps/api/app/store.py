from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

import asyncpg
from asyncpg.pool import PoolConnectionProxy
import redis.asyncio as redis_asyncio
from redis.exceptions import RedisError

from .auth import Role, normalize_role
from .cdn import CdnObservation, CdnSubscriptions
from . import github_app_store as app_grants
from . import plugin_grant_store as plugin_grants
from .github_app_pg_store import ACTIVE_REPOS, PostgresGithubAppStore
from .plugin_grant_pg_store import PostgresPluginGrantStore
from .git_sources.models import GitSourceError, parse_repository_ref
from .metadata_version_history import normalize_commit_timestamp
from .schema_migrations import apply_schema_migrations
from .plugin_identity import PluginIdentityConflict
from .plugin_ranking import (
    RANKING_WINDOW_DAYS,
    VIEW_VISITOR_RETENTION_DAYS,
    PluginRankingSignals,
)
from .plugin_reports import (
    PluginReportAlreadyResolved,
    PluginReportResolution,
    PluginReportSubmission,
    ReportStatus,
    check_report_quota,
    report_day_bounds,
)
from .sessions import (
    MAX_IP_ADDRESS_LENGTH,
    MAX_USER_AGENT_LENGTH,
    hash_session_token,
    parse_device_label,
)

LOGGER = logging.getLogger(__name__)
SESSION_LAST_SEEN_SYNC_SECONDS = 900
ConnectionLike = asyncpg.Connection | PoolConnectionProxy


def _unique_violation_constraint_name(exc: asyncpg.UniqueViolationError) -> str:
    return str(getattr(exc, "constraint_name", ""))


_RedisResultT = TypeVar("_RedisResultT")
_PluginIdentityP = ParamSpec("_PluginIdentityP")
_PluginIdentityT = TypeVar("_PluginIdentityT")


def _in_memory_locked(method: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(method)
    def wrapped(self: InMemoryMarketStore, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapped


def _in_memory_app_write(method: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(method)
    def wrapped(self: InMemoryMarketStore, *args: Any, **kwargs: Any) -> Any:
        with self._github_app_write():
            return method(self, *args, **kwargs)

    return wrapped


async def _await_redis_result(result: _RedisResultT | Awaitable[_RedisResultT]) -> _RedisResultT:
    if isinstance(result, Awaitable):
        return await result
    return result


async def _redis_call(
    method: Callable[..., _RedisResultT | Awaitable[_RedisResultT]],
    *args: object,
    **kwargs: object,
) -> _RedisResultT:
    return await _await_redis_result(method(*args, **kwargs))


class AnnouncementConflict(ValueError):
    pass


class GithubIdentityConflict(ValueError):
    pass


class UserIdentityConflict(ValueError):
    def __init__(self, message: str, code: str = "user_identity_conflict") -> None:
        super().__init__(message)
        self.code = code


class ZipSubmissionConflict(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ZipSubmissionReservation:
    id: str
    reservation_token: str


def _zip_cleanup_entry(key: str, purpose: str = "quarantine") -> dict[str, Any]:
    return {
        "quarantine_key": key,
        "purpose": purpose,
        "claimed_at": None,
        "claim_expires_at": None,
        "grace_until": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
    }


def _reservation_lost() -> ZipSubmissionConflict:
    return ZipSubmissionConflict("zip_submission_reservation_lost", "提交预留已失效，请重试")


def _zip_replay(digest: str, existing: str, result: Any) -> dict[str, Any]:
    if existing != digest:
        raise ZipSubmissionConflict("idempotency_key_conflict", "幂等键已经用于其他提交")
    if not isinstance(result, dict) or not all(
        isinstance(result.get(key), dict) for key in ("plugin", "artifact", "precheck")
    ):
        raise ZipSubmissionConflict("idempotency_key_in_progress", "该提交仍在处理中")
    return deepcopy(result)


def _check_zip_limit(count: int, limit: int) -> None:
    if count >= limit:
        raise ZipSubmissionConflict("zip_pending_limit_reached", "待审纯 ZIP 插件数量已达到上限")


def _hosting_payload(payload: dict[str, Any]) -> dict[str, Any]:
    mode = str(payload.get("hosting_mode") or "git").strip().lower()
    if mode == "zip":
        return {
            **payload,
            "hosting_mode": mode,
            "repo": "",
            "repo_provider": "zip",
            "normalized_repo": "",
            "repo_external_id": "",
        }
    if mode != "git":
        raise ValueError("invalid hosting_mode")
    return payload


def _canonical_repo_fields(
    repo: str,
    provider: str = "",
    external_id: str = "",
) -> tuple[str, str, str]:
    raw_repo = str(repo or "").strip()
    if raw_repo:
        try:
            ref = parse_repository_ref(raw_repo)
            return (ref.provider, str(external_id or "").strip(), ref.normalized_repo)
        except GitSourceError:
            pass
    fallback_key = raw_repo.lower().removesuffix(".git").rstrip("/")
    return (str(provider or "").strip().lower(), str(external_id or "").strip(), fallback_key)


def plugin_identity_write(
    method: Callable[_PluginIdentityP, Awaitable[_PluginIdentityT]],
) -> Callable[_PluginIdentityP, Awaitable[_PluginIdentityT]]:
    @wraps(method)
    async def wrapped(
        *args: _PluginIdentityP.args, **kwargs: _PluginIdentityP.kwargs
    ) -> _PluginIdentityT:
        try:
            return await method(*args, **kwargs)
        except asyncpg.UniqueViolationError as exc:
            if _unique_violation_constraint_name(exc) == "market_plugins_author_name_key":
                raise PluginIdentityConflict("已存在相同作者与插件名组合的插件") from exc
            if _unique_violation_constraint_name(exc) in {
                "market_plugins_owner_name_key",
                "market_plugins_namespace_key",
                "market_plugins_owner_username_name_key",
                "market_plugins_repo_key",
                "market_plugins_git_repo_key",
                "market_plugins_normalized_repo_key",
                "market_git_repository_bindings_active_repo_idx",
            }:
                raise PluginIdentityConflict("该用户名下已存在同名插件，或仓库已被登记") from exc
            raise

    return wrapped


def _format_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def utc_now() -> str:
    return _format_utc(datetime.now(UTC))


def is_stale_observation(current: dict[str, Any], patch: dict[str, Any], field: str) -> bool:
    incoming = _parse_utc_timestamp(patch.get(field))
    if incoming is None:
        return False
    existing = _parse_utc_timestamp(current.get(field))
    if existing is None:
        return False
    return existing > incoming


def generate_access_key() -> str:
    return f"sk-ah-{secrets.token_hex(24)}"


def serialize_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, list):
        return [serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {key: serialize_value(item) for key, item in value.items()}
    if isinstance(value, Decimal):
        return float(value)
    return value


def coerce_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(value)


USER_PROFILE_FIELDS = (
    "github_id",
    "github_login",
    "github_name",
    "bio",
    "github_email",
    "email",
    "email_verified_at",
    "public_username",
    "session_version",
    "avatar_url",
    "auth_source",
    "github_token",
    "github_refresh_interval_seconds",
    "notification_email",
    "notify_plugin_review",
    "notify_comments",
    "notify_replies",
    "notify_likes",
    "notify_unlist",
    "email_notify_plugin_review",
    "email_notify_pending_review",
    "email_notify_comments",
    "email_notify_replies",
    "email_notify_likes",
    "email_notify_unlist",
)


class _StoreRecordNormalizer:
    session_ttl_seconds: int

    def _normalize_user(self, user: dict[str, Any]) -> dict[str, Any]:
        github_login = user.get("github_login") or user.get("login") or ""
        internal_username = user.get("internal_username") or ""
        public_username = user.get("public_username") or github_login or internal_username or ""
        return {
            **user,
            "role": normalize_role(user.get("role")).value,
            "github_login": github_login,
            "internal_username": internal_username,
            "public_username": public_username,
            "email": user.get("email") or "",
            "email_verified_at": user.get("email_verified_at") or None,
            "session_version": int(user.get("session_version") or 1),
            "uploaded_avatar_url": user.get("uploaded_avatar_url") or "",
            "uploaded_avatar_profile_id": user.get("uploaded_avatar_profile_id") or "",
            "uploaded_avatar_object_id": user.get("uploaded_avatar_object_id") or "",
            "uploaded_avatar_sha256": user.get("uploaded_avatar_sha256") or "",
            "uploaded_avatar_updated_at": user.get("uploaded_avatar_updated_at") or None,
            "password_hash": user.get("password_hash") or "",
            "auth_source": user.get("auth_source") or "github",
            "github_token": user.get("github_token") or "",
            "github_email": user.get("github_email") or "",
            "github_refresh_interval_seconds": int(
                user.get("github_refresh_interval_seconds") or 3600
            ),
            "notification_email": user.get("notification_email") or "",
            "notify_plugin_review": coerce_bool(user.get("notify_plugin_review"), True),
            "notify_comments": coerce_bool(user.get("notify_comments"), True),
            "notify_replies": coerce_bool(user.get("notify_replies"), True),
            "notify_likes": coerce_bool(user.get("notify_likes"), True),
            "notify_unlist": coerce_bool(user.get("notify_unlist"), True),
            "email_notify_plugin_review": coerce_bool(user.get("email_notify_plugin_review"), True),
            "email_notify_pending_review": coerce_bool(
                user.get("email_notify_pending_review"), True
            ),
            "email_notify_comments": coerce_bool(user.get("email_notify_comments"), False),
            "email_notify_replies": coerce_bool(user.get("email_notify_replies"), False),
            "email_notify_likes": coerce_bool(user.get("email_notify_likes"), False),
            "email_notify_unlist": coerce_bool(user.get("email_notify_unlist"), True),
            "github_name": user.get("github_name")
            or user.get("name")
            or github_login
            or public_username
            or internal_username
            or user.get("login")
            or "",
            "bio": str(user.get("bio") or ""),
            "muted_until": user.get("muted_until") or None,
            "muted_reason": user.get("muted_reason") or "",
        }

    def _normalize_plugin(self, plugin: dict[str, Any]) -> dict[str, Any]:
        hosting_mode = str(plugin.get("hosting_mode") or "git").strip().lower()
        if hosting_mode not in {"git", "zip"}:
            hosting_mode = "git"
        raw_repo = "" if hosting_mode == "zip" else str(plugin.get("repo") or "")
        raw_provider = "zip" if hosting_mode == "zip" else str(plugin.get("repo_provider") or "")
        raw_external_id = "" if hosting_mode == "zip" else str(plugin.get("repo_external_id") or "")
        repo_provider, repo_external_id, normalized_repo = _canonical_repo_fields(
            raw_repo, raw_provider, raw_external_id
        )
        return {
            **plugin,
            "hosting_mode": hosting_mode,
            "repo": raw_repo,
            "download_count": int(plugin.get("download_count") or 0),
            "repo_provider": "zip"
            if hosting_mode == "zip"
            else str(plugin.get("repo_provider") or repo_provider),
            "repo_external_id": ""
            if hosting_mode == "zip"
            else str(plugin.get("repo_external_id") or repo_external_id),
            "normalized_repo": ""
            if hosting_mode == "zip"
            else str(plugin.get("normalized_repo") or normalized_repo).lower(),
            "owner_username": str(plugin.get("owner_username") or ""),
            "tags": plugin.get("tags") if isinstance(plugin.get("tags"), list) else [],
            "stars": int(plugin.get("stars") or 0),
            "likes": int(plugin.get("likes") or 0),
            "comments_count": int(plugin.get("comments_count") or 0),
            "status": plugin.get("status") or "pending",
            "suggested_category": str(plugin.get("suggested_category") or ""),
            "category_confidence": (
                float(plugin["category_confidence"])
                if plugin.get("category_confidence") is not None
                else None
            ),
            "category_reason": str(plugin.get("category_reason") or ""),
        }

    @staticmethod
    def _session_token_hash(session: dict[str, Any]) -> str:
        token_hash = str(session.get("token_hash") or "").strip()
        if token_hash:
            return token_hash
        raw_token = str(session.get("token") or "").strip()
        return hash_session_token(raw_token) if raw_token else ""

    def _normalize_session_record(self, session: dict[str, Any]) -> dict[str, Any]:
        record = deepcopy(session)
        token_hash = self._session_token_hash(record)
        record.pop("token", None)
        user_agent = str(record.get("user_agent") or "").strip()[:MAX_USER_AGENT_LENGTH]
        created_at = str(record.get("created_at") or utc_now())
        last_seen_at = str(record.get("last_seen_at") or created_at)
        expires_at = record.get("expires_at")
        if not expires_at:
            created_dt = _parse_utc_timestamp(created_at)
            if created_dt is not None:
                expires_at = _format_utc(created_dt + timedelta(seconds=self.session_ttl_seconds))
        normalized = {
            "id": str(record.get("id") or new_id("sess")),
            "token_hash": token_hash,
            "user_id": str(record.get("user_id") or ""),
            "trusted": bool(record.get("trusted", False)),
            "session_version": int(record.get("session_version") or 1),
            "device_label": str(record.get("device_label") or "").strip()
            or parse_device_label(user_agent),
            "user_agent": user_agent,
            "ip_address": str(record.get("ip_address") or "").strip()[:MAX_IP_ADDRESS_LENGTH],
            "created_at": created_at,
            "last_seen_at": last_seen_at,
            "expires_at": expires_at,
            "revoked_at": record.get("revoked_at"),
        }
        return normalized

    def _session_expires_at_dt(self, session: dict[str, Any]) -> datetime | None:
        explicit = _parse_utc_timestamp(session.get("expires_at"))
        if explicit is not None:
            return explicit
        created = _parse_utc_timestamp(session.get("created_at"))
        if created is None:
            return None
        return created + timedelta(seconds=self.session_ttl_seconds)

    def _is_session_expired(self, session: dict[str, Any], now: datetime | None = None) -> bool:
        if session.get("revoked_at") is not None:
            return True
        expires_at = self._session_expires_at_dt(session)
        return expires_at is None or expires_at <= (now or datetime.now(UTC))


def _initial_in_memory_state(seed: dict[str, Any]) -> dict[str, Any]:
    return {
        "users": seed.get("users", []),
        "plugins": seed.get("plugins", []),
        "pluginReports": seed.get("pluginReports", []),
        "submissions": seed.get("submissions", []),
        "zipQuarantineCleanup": list(seed.get("zipQuarantineCleanup", [])),
        "comments": seed.get("comments", []),
        "pluginLikes": seed.get("pluginLikes", []),
        "pluginDailyViews": deepcopy(seed.get("pluginDailyViews", {})),
        "pluginViewVisitors": deepcopy(seed.get("pluginViewVisitors", {})),
        "commentLikes": seed.get("commentLikes", []),
        "announcements": seed.get("announcements", []),
        "notifications": seed.get("notifications", []),
        "apiKeys": seed.get("apiKeys", []),
        "oauthIdentities": seed.get("oauthIdentities", []),
        "oauthCredentials": dict(seed.get("oauthCredentials", {})),
        "gitBindings": [{"installation_id": "", **row} for row in seed.get("gitBindings", [])],
        "githubAppInstallations": dict(seed.get("githubAppInstallations", {})),
        "githubAppRepos": dict(seed.get("githubAppRepos", {})),
        "githubAppDeliveries": dict(seed.get("githubAppDeliveries", {})),
        "pluginManagementGrants": dict(seed.get("pluginManagementGrants", {})),
        "pluginManagementGrantPlugins": {
            str(key): list(value)
            for key, value in seed.get("pluginManagementGrantPlugins", {}).items()
        },
        "emailChallenges": seed.get("emailChallenges", {}),
        "rateLimits": seed.get("rateLimits", {}),
        "cooldowns": seed.get("cooldowns", {}),
        "options": seed.get("options", {}),
        "objectStorage": deepcopy(seed.get("objectStorage", {})),
        "sessions": seed.get("sessions", []),
        "nextNumericId": seed.get("nextNumericId", 1),
    }


class InMemoryMarketStore(
    _StoreRecordNormalizer, app_grants.MemoryGithubAppStore, plugin_grants.MemoryPluginGrantStore
):
    """Development store. Production will persist data in PostgreSQL and Redis."""

    def __init__(
        self,
        seed: dict[str, Any] | None = None,
        session_ttl_seconds: int = 60 * 60 * 24 * 7,
    ) -> None:
        self.session_ttl_seconds = max(1, int(session_ttl_seconds))
        self._lock = threading.RLock()
        self._zip_reservations: dict[tuple[str, str], str] = {}
        self.state = _initial_in_memory_state(deepcopy(seed or {}))
        self.state["users"] = [self._normalize_user(user) for user in self.state["users"]]
        self.state["plugins"] = [self._normalize_plugin(plugin) for plugin in self.state["plugins"]]
        self.state["sessions"] = [
            self._normalize_session_record(session) for session in self.state["sessions"]
        ]
        self._backfill_seeded_identities()

    def persist_object_storage(self) -> None:
        return None

    def _backfill_seeded_identities(self) -> None:
        seen_public: set[str] = set()
        for user in self.state["users"]:
            base = (
                str(user.get("public_username") or "").strip()
                or str(user.get("github_login") or "").strip()
                or str(user.get("internal_username") or "").strip()
                or str(user.get("id") or "")
            )
            candidate = base
            reserved = {
                str(other.get(field) or "").strip().lower()
                for other in self.state["users"]
                if other["id"] != user["id"]
                for field in ("public_username", "internal_username", "github_login")
                if str(other.get(field) or "").strip()
            }
            suffix = 0
            while candidate.lower() in seen_public or candidate.lower() in reserved:
                suffix += 1
                digest = hashlib.md5(str(user["id"]).encode("utf-8")).hexdigest()[:6]
                candidate = f"{base}_{digest}"
                if suffix > 1:
                    candidate = f"{candidate}_{suffix}"
            user["public_username"] = candidate
            seen_public.add(candidate.lower())

            if user.get("github_id") or user.get("github_login"):
                provider_uid = str(user.get("github_id") or user["id"])
                existing = next(
                    (
                        item
                        for item in self.state["oauthIdentities"]
                        if item.get("provider") == "github"
                        and item.get("revoked_at") is None
                        and (
                            item.get("user_id") == user["id"]
                            or str(item.get("provider_user_id")) == provider_uid
                        )
                    ),
                    None,
                )
                if not existing:
                    self.state["oauthIdentities"].append(
                        {
                            "id": f"oauth_github_{user['id']}",
                            "user_id": user["id"],
                            "provider": "github",
                            "instance_url": "https://github.com",
                            "provider_user_id": provider_uid,
                            "provider_login": str(user.get("github_login") or ""),
                            "provider_email": str(user.get("github_email") or ""),
                            "avatar_url": str(user.get("avatar_url") or ""),
                            "scopes": "",
                            "credential_ref": "",
                            "expires_at": None,
                            "revoked_at": None,
                            "created_at": user.get("created_at") or utc_now(),
                            "updated_at": user.get("updated_at") or utc_now(),
                        }
                    )

        for plugin in self.state["plugins"]:
            if not str(plugin.get("owner_username") or "").strip():
                owner = self.get_user_by_id(str(plugin.get("owner_user_id") or "")) or {}
                plugin["owner_username"] = (
                    str(owner.get("public_username") or "").strip()
                    or str(plugin.get("owner_github_login") or "").strip()
                )

    def _allocate_public_username(
        self,
        preferred: str,
        *,
        exclude_user_id: str = "",
        suffix_tag: str = "gh",
    ) -> str:
        base = str(preferred or "").strip() or f"user_{secrets.token_hex(4)}"
        taken = {
            str(u.get(field) or "").strip().lower()
            for u in self.state["users"]
            if u["id"] != exclude_user_id
            for field in ("public_username", "internal_username", "github_login")
            if str(u.get(field) or "").strip()
        }
        if base.lower() not in taken:
            return base
        candidate = f"{base}_{suffix_tag}"
        if candidate.lower() not in taken:
            return candidate
        for index in range(1, 1000):
            candidate = f"{base}_{index}"
            if candidate.lower() not in taken:
                return candidate
        return f"{base}_{secrets.token_hex(3)}"

    def create_oauth_user(
        self,
        *,
        provider: str,
        provider_login: str,
        display_name: str = "",
        avatar_url: str = "",
    ) -> dict[str, Any]:
        norm_provider = str(provider or "oauth").strip().lower()
        clean_login = str(provider_login or "").strip() or f"{norm_provider}_{secrets.token_hex(3)}"
        public_username = self._allocate_public_username(clean_login, suffix_tag=norm_provider)
        user = self._normalize_user(
            {
                "id": self._next_id("user"),
                "github_id": None,
                "github_login": "",
                "internal_username": "",
                "public_username": public_username,
                "email": "",
                "email_verified_at": None,
                "session_version": 1,
                "password_hash": "",
                "auth_source": "oauth",
                "github_name": str(display_name or clean_login).strip(),
                "github_email": "",
                "avatar_url": str(avatar_url or "").strip(),
                "role": Role.USER,
                "muted_until": None,
                "muted_reason": "",
                "created_at": utc_now(),
                "updated_at": utc_now(),
            }
        )
        self.state["users"].append(user)
        return deepcopy(user)

    def upsert_github_user(self, profile: dict[str, Any]) -> dict[str, Any]:
        login = profile.get("login") or profile.get("github_login")
        if not login:
            raise ValueError("GitHub profile login is required")

        github_id = str(profile.get("id") or "")
        existing = self.get_user_by_github_id(github_id) if github_id else None
        login_owner = self.get_user_by_github_login(login)
        if (
            github_id
            and login_owner
            and str(login_owner.get("github_id") or login_owner["id"]) != github_id
        ):
            raise GithubIdentityConflict("GitHub 用户名已关联其他身份，请联系管理员核对")
        existing = existing or login_owner
        github_email = str(profile.get("github_email") or profile.get("email") or "")
        avatar_url = str(profile.get("avatar_url") or "")
        if existing:
            is_github_origin = existing.get("auth_source") == "github"
            next_name = (
                profile.get("name") or login
                if is_github_origin or not existing.get("github_name")
                else existing["github_name"]
            )
            next_avatar = (
                avatar_url or existing.get("avatar_url", "")
                if is_github_origin or not existing.get("avatar_url")
                else existing["avatar_url"]
            )
            existing.update(
                self._normalize_user(
                    {
                        **existing,
                        "github_id": github_id or existing.get("github_id"),
                        "github_login": login,
                        "public_username": existing.get("public_username")
                        or self._allocate_public_username(login, exclude_user_id=existing["id"]),
                        "github_name": next_name,
                        "avatar_url": next_avatar,
                        "github_email": github_email or existing.get("github_email", ""),
                    }
                )
            )
            existing["updated_at"] = utc_now()
            self.upsert_oauth_identity(
                existing["id"],
                provider="github",
                instance_url="https://github.com",
                provider_user_id=str(existing.get("github_id") or existing["id"]),
                provider_login=str(login),
                provider_email=github_email,
                avatar_url=avatar_url,
            )
            return deepcopy(existing)

        user_id = str(profile.get("id") or self._next_id("user"))
        public_username = self._allocate_public_username(str(login))
        user = self._normalize_user(
            {
                "id": user_id,
                "github_id": str(profile.get("id")) if profile.get("id") else None,
                "github_login": login,
                "internal_username": "",
                "public_username": public_username,
                "email": "",
                "email_verified_at": None,
                "session_version": 1,
                "password_hash": "",
                "auth_source": "github",
                "github_name": profile.get("name") or login,
                "github_email": github_email,
                "avatar_url": avatar_url,
                "role": Role.USER,
                "muted_until": None,
                "muted_reason": "",
                "created_at": utc_now(),
                "updated_at": utc_now(),
            }
        )
        self.state["users"].append(user)
        self.upsert_oauth_identity(
            user["id"],
            provider="github",
            instance_url="https://github.com",
            provider_user_id=str(user.get("github_id") or user["id"]),
            provider_login=str(login),
            provider_email=github_email,
            avatar_url=avatar_url,
        )
        return deepcopy(user)

    def create_internal_admin(self, username: str, password_hash: str) -> dict[str, Any]:
        existing = self.get_user_by_internal_username(username)
        if existing:
            existing["password_hash"] = password_hash
            existing["role"] = Role.CORE_ADMIN.value
            if not existing.get("public_username"):
                existing["public_username"] = self._allocate_public_username(
                    username, exclude_user_id=existing["id"]
                )
            existing["updated_at"] = utc_now()
            return deepcopy(existing)

        user = self._normalize_user(
            {
                "id": self._next_id("user"),
                "github_id": None,
                "github_login": "",
                "internal_username": username,
                "public_username": self._allocate_public_username(username),
                "email": "",
                "email_verified_at": None,
                "session_version": 1,
                "password_hash": password_hash,
                "auth_source": "internal",
                "github_name": username,
                "avatar_url": "",
                "role": Role.CORE_ADMIN,
                "muted_until": None,
                "muted_reason": "",
                "created_at": utc_now(),
                "updated_at": utc_now(),
            }
        )
        self.state["users"].append(user)
        return deepcopy(user)

    def create_internal_user(
        self,
        username: str,
        password_hash: str,
        role: str = Role.USER.value,
        email: str = "",
    ) -> dict[str, Any]:
        clean_username = str(username or "").strip()
        clean_email = str(email or "").strip()
        if self.get_user_by_internal_username(clean_username) or self.get_user_by_public_username(
            clean_username
        ):
            raise UserIdentityConflict("用户名已被占用", "username_already_exists")
        if clean_email and self.get_user_by_email(clean_email):
            raise UserIdentityConflict("邮箱已被注册", "email_already_exists")
        user = self._normalize_user(
            {
                "id": self._next_id("user"),
                "github_id": None,
                "github_login": "",
                "internal_username": clean_username,
                "public_username": clean_username,
                "email": clean_email,
                "email_verified_at": None,
                "session_version": 1,
                "password_hash": password_hash,
                "auth_source": "internal",
                "github_name": clean_username,
                "avatar_url": "",
                "role": normalize_role(role),
                "muted_until": None,
                "muted_reason": "",
                "created_at": utc_now(),
                "updated_at": utc_now(),
            }
        )
        self.state["users"].append(user)
        return deepcopy(user)

    def create_email_user(
        self,
        *,
        username: str,
        email: str,
        password_hash: str,
        email_verified_at: str | None = None,
        role: str = Role.USER.value,
    ) -> dict[str, Any]:
        clean_username = str(username or "").strip()
        clean_email = str(email or "").strip()
        if self.get_user_by_internal_username(clean_username) or self.get_user_by_public_username(
            clean_username
        ):
            raise UserIdentityConflict("用户名已被占用", "username_already_exists")
        if clean_email and self.get_user_by_email(clean_email):
            raise UserIdentityConflict("邮箱已被注册", "email_already_exists")
        user = self._normalize_user(
            {
                "id": self._next_id("user"),
                "github_id": None,
                "github_login": "",
                "internal_username": clean_username,
                "public_username": clean_username,
                "email": clean_email,
                "email_verified_at": email_verified_at,
                "session_version": 1,
                "password_hash": password_hash,
                "auth_source": "email",
                "github_name": clean_username,
                "avatar_url": "",
                "role": normalize_role(role),
                "muted_until": None,
                "muted_reason": "",
                "created_at": utc_now(),
                "updated_at": utc_now(),
            }
        )
        self.state["users"].append(user)
        return deepcopy(user)

    def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        return self._find("users", "id", user_id)

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        target = str(email or "").strip().lower()
        if not target:
            return None
        return next(
            (
                deepcopy(user)
                for user in self.state["users"]
                if str(user.get("email") or "").strip().lower() == target
            ),
            None,
        )

    def get_user_by_public_username(self, username: str) -> dict[str, Any] | None:
        target = str(username or "").strip().lower()
        if not target:
            return None
        return next(
            (
                deepcopy(user)
                for user in self.state["users"]
                if str(user.get("public_username") or "").strip().lower() == target
            ),
            None,
        )

    def get_user_by_login_identifier(self, identifier: str) -> dict[str, Any] | None:
        clean = str(identifier or "").strip()
        if not clean:
            return None
        if "@" in clean:
            return self.get_user_by_email(clean)
        internal = self.get_user_by_internal_username(clean)
        public = self.get_user_by_public_username(clean)
        if internal and public and internal["id"] != public["id"]:
            raise UserIdentityConflict(
                "登录标识符存在歧义，请联系管理员处理", "login_identifier_ambiguous"
            )
        return internal or public

    def get_user_by_github_id(self, github_id: str) -> dict[str, Any] | None:
        target = str(github_id or "").strip()
        if not target:
            return None
        identity = self.get_oauth_identity_by_provider_user("github", "https://github.com", target)
        if identity:
            user = self.get_user_by_id(identity["user_id"])
            if user:
                return deepcopy(user)
        return next(
            (
                deepcopy(user)
                for user in self.state["users"]
                if str(user.get("github_id") or "") == target
                or (
                    not user.get("github_id")
                    and user.get("auth_source") == "github"
                    and str(user["id"]) == target
                )
            ),
            None,
        )

    def get_user_by_github_login(self, login: str) -> dict[str, Any] | None:
        target = str(login or "").strip().lower()
        if not target:
            return None
        return next(
            (
                deepcopy(user)
                for user in self.state["users"]
                if str(user.get("github_login") or "").lower() == target
            ),
            None,
        )

    def get_user_by_internal_username(self, username: str) -> dict[str, Any] | None:
        target = str(username or "").strip().lower()
        if not target:
            return None
        return next(
            (
                deepcopy(user)
                for user in self.state["users"]
                if str(user.get("internal_username") or "").lower() == target
            ),
            None,
        )

    def set_user_password(
        self,
        user_id: str,
        password_hash: str,
        *,
        bump_session_version: bool = True,
        verify_email_at: str | None = None,
        email: str | None = None,
        expected_email: str | None = None,
    ) -> dict[str, Any] | None:
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        if (
            expected_email is not None
            and str(user.get("email") or "").strip().lower() != str(expected_email).strip().lower()
        ):
            return None
        if email is not None:
            clean_email = str(email).strip()
            if clean_email:
                owner = self.get_user_by_email(clean_email)
                if owner and owner["id"] != user_id:
                    raise UserIdentityConflict("该邮箱已被其他账号使用", "email_already_exists")
                user["email"] = clean_email
        user["password_hash"] = password_hash
        if verify_email_at:
            user["email_verified_at"] = verify_email_at
        if bump_session_version:
            user["session_version"] = int(user.get("session_version") or 1) + 1
            self._revoke_sessions_for_user_locked(user_id)
        user["updated_at"] = utc_now()
        return deepcopy(user)

    def update_user_email(
        self,
        user_id: str,
        new_email: str,
        *,
        email_verified_at: str | None,
    ) -> dict[str, Any] | None:
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        clean_email = str(new_email or "").strip()
        owner = self.get_user_by_email(clean_email)
        if owner and owner["id"] != user_id:
            raise UserIdentityConflict("该邮箱已被其他账号使用", "email_already_exists")
        user["email"] = clean_email
        user["email_verified_at"] = email_verified_at
        user["updated_at"] = utc_now()
        return deepcopy(user)

    def list_oauth_identities(
        self,
        user_id: str,
        include_revoked: bool = False,
    ) -> list[dict[str, Any]]:
        return [
            deepcopy(item)
            for item in self.state["oauthIdentities"]
            if item.get("user_id") == user_id
            and (include_revoked or item.get("revoked_at") is None)
        ]

    def get_oauth_identity_by_provider_user(
        self,
        provider: str,
        instance_url: str,
        provider_user_id: str,
    ) -> dict[str, Any] | None:
        norm_provider = str(provider or "").strip().lower()
        norm_instance = str(instance_url or "").strip().lower()
        uid = str(provider_user_id or "").strip()
        return next(
            (
                deepcopy(item)
                for item in self.state["oauthIdentities"]
                if item.get("revoked_at") is None
                and str(item.get("provider") or "").lower() == norm_provider
                and str(item.get("instance_url") or "").lower() == norm_instance
                and str(item.get("provider_user_id") or "") == uid
            ),
            None,
        )

    def upsert_oauth_identity(
        self,
        user_id: str,
        *,
        provider: str,
        instance_url: str,
        provider_user_id: str,
        provider_login: str,
        provider_email: str = "",
        avatar_url: str = "",
        scopes: str = "",
        credential_ref: str = "",
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        norm_provider = str(provider or "").strip().lower()
        norm_instance = str(instance_url or "").strip()
        uid = str(provider_user_id or "").strip()
        active_conflict = next(
            (
                item
                for item in self.state["oauthIdentities"]
                if item.get("revoked_at") is None
                and str(item.get("provider") or "").lower() == norm_provider
                and str(item.get("instance_url") or "").lower() == norm_instance.lower()
                and str(item.get("provider_user_id") or "") == uid
            ),
            None,
        )
        if active_conflict:
            if active_conflict["user_id"] != user_id:
                raise GithubIdentityConflict("该 OAuth 账号已绑定到其他市场账号")
            active_conflict.update(
                {
                    "provider_login": str(provider_login or ""),
                    "provider_email": str(provider_email or "")
                    or active_conflict.get("provider_email", ""),
                    "avatar_url": str(avatar_url or "") or active_conflict.get("avatar_url", ""),
                    "scopes": str(scopes or "") or active_conflict.get("scopes", ""),
                    "credential_ref": str(credential_ref or "")
                    or active_conflict.get("credential_ref", ""),
                    "expires_at": expires_at
                    if expires_at is not None
                    else active_conflict.get("expires_at"),
                    "updated_at": utc_now(),
                }
            )
            return deepcopy(active_conflict)

        record = {
            "id": self._next_id("oauth"),
            "user_id": user_id,
            "provider": norm_provider,
            "instance_url": norm_instance,
            "provider_user_id": uid,
            "provider_login": str(provider_login or ""),
            "provider_email": str(provider_email or ""),
            "avatar_url": str(avatar_url or ""),
            "scopes": str(scopes or ""),
            "credential_ref": str(credential_ref or ""),
            "expires_at": expires_at,
            "revoked_at": None,
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
        self.state["oauthIdentities"].append(record)
        return deepcopy(record)

    def revoke_oauth_identity(self, user_id: str, identity_id: str) -> dict[str, Any] | None:
        target = next(
            (
                item
                for item in self.state["oauthIdentities"]
                if item.get("id") == identity_id
                and item.get("user_id") == user_id
                and item.get("revoked_at") is None
            ),
            None,
        )
        if not target:
            return None
        now = utc_now()
        target["revoked_at"] = now
        target["updated_at"] = now
        cred_ref = str(target.get("credential_ref") or "").strip()
        if cred_ref:
            self.state.setdefault("oauthCredentials", {}).pop(cred_ref, None)
        if target.get("provider") == "github":
            user = self.get_user_by_id(user_id)
            remaining = [
                item
                for item in self.list_oauth_identities(user_id)
                if item.get("provider") == "github"
            ]
            latest = max(
                remaining,
                key=lambda item: (
                    str(item.get("updated_at") or ""),
                    str(item.get("created_at") or ""),
                    str(item.get("id") or ""),
                ),
                default=None,
            )
            if user:
                user["github_id"] = str(latest["provider_user_id"]) if latest else None
                user["github_login"] = str(latest.get("provider_login") or "") if latest else ""
                user["github_email"] = str(latest.get("provider_email") or "") if latest else ""
                user["updated_at"] = now
        return deepcopy(target)

    def update_oauth_identity_rotation(
        self,
        identity_id: str,
        *,
        credential_ref: str = "",
        expires_at: str | None = None,
        rotation_status: str = "",
        token_refreshed_at: str | None = None,
    ) -> dict[str, Any] | None:
        target = next(
            (
                item
                for item in self.state["oauthIdentities"]
                if item.get("id") == identity_id and item.get("revoked_at") is None
            ),
            None,
        )
        if not target:
            return None
        if credential_ref:
            target["credential_ref"] = str(credential_ref)
        if expires_at is not None:
            target["expires_at"] = expires_at
        if rotation_status:
            target["rotation_status"] = str(rotation_status)
        if token_refreshed_at is not None:
            target["token_refreshed_at"] = token_refreshed_at
        target["updated_at"] = utc_now()
        return deepcopy(target)

    def upsert_oauth_credential(
        self,
        credential_ref: str,
        *,
        user_id: str,
        provider: str,
        ciphertext: str,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        creds = self.state.setdefault("oauthCredentials", {})
        existing = creds.get(credential_ref) or {}
        now = utc_now()
        record = {
            "credential_ref": str(credential_ref),
            "user_id": str(user_id),
            "provider": str(provider or "").strip().lower(),
            "ciphertext": str(ciphertext),
            "expires_at": expires_at,
            "created_at": existing.get("created_at") or now,
            "updated_at": now,
        }
        creds[str(credential_ref)] = record
        return deepcopy(record)

    def get_oauth_credential(self, credential_ref: str) -> dict[str, Any] | None:
        record = self.state.setdefault("oauthCredentials", {}).get(str(credential_ref))
        return deepcopy(record) if record else None

    def list_oauth_credentials_by_user(self, user_id: str) -> list[dict[str, Any]]:
        uid = str(user_id)
        return [
            deepcopy(record)
            for record in self.state.setdefault("oauthCredentials", {}).values()
            if str(record.get("user_id") or "") == uid
        ]

    def delete_oauth_credential(self, credential_ref: str) -> bool:
        return (
            self.state.setdefault("oauthCredentials", {}).pop(str(credential_ref), None) is not None
        )

    def invalidate_oauth_credential(
        self,
        identity_id: str,
        credential_ref: str,
        *,
        expected_ciphertext: str,
        rotation_status: str = "reauth_required",
    ) -> bool:
        ref = str(credential_ref or "").strip()
        if not ref or not expected_ciphertext:
            return False
        creds = self.state.setdefault("oauthCredentials", {})
        record = creds.get(ref)
        if not record or str(record.get("ciphertext") or "") != expected_ciphertext:
            return False
        creds.pop(ref, None)
        target = next(
            (
                item
                for item in self.state["oauthIdentities"]
                if item.get("id") == identity_id
                and str(item.get("credential_ref") or "").strip() == ref
                and item.get("revoked_at") is None
            ),
            None,
        )
        if target is not None:
            target["rotation_status"] = str(rotation_status or "reauth_required")
            target["updated_at"] = utc_now()
        return True

    @_in_memory_app_write
    def upsert_git_repository_binding(
        self,
        user_id: str,
        *,
        normalized_repo: str,
        repo_url: str,
        provider: str,
        instance_url: str = "",
        repo_external_id: str = "",
        owner_id: str = "",
        permission_level: str = "",
        verification_method: str = "oauth",
        installation_id: str = "",
        credential_ref: str = "",
        verified_at: str | None = None,
    ) -> dict[str, Any]:
        bindings = self.state.setdefault("gitBindings", [])
        installation_id = str(installation_id or "")
        norm_key = app_grants.binding_key(
            verification_method, installation_id, provider, repo_url, normalized_repo
        )
        if installation_id:
            installation = self.state["githubAppInstallations"].get(installation_id)
            repo = self.state["githubAppRepos"].get(installation_id, {}).get(str(repo_external_id))
            granted = (
                installation
                and installation["linked_user_id"] == user_id
                and repo
                and repo["normalized_repo"] == norm_key
                and app_grants.usable(installation, repo)
            )
            app_grants.check_binding(repo if granted else None, repo_external_id, owner_id)
            credential_ref = ""
        now = utc_now()
        active = next(
            (
                item
                for item in bindings
                if item.get("revoked_at") is None
                and str(item.get("normalized_repo") or "").lower() == norm_key
            ),
            None,
        )
        if active:
            if str(active.get("user_id")) != str(user_id):
                raise PluginIdentityConflict("该仓库已绑定到其他市场账号，请联系管理员核对")
            gen = int(active.get("binding_generation") or 1)
            identity_changed = (
                bool(active.get("repo_external_id"))
                and bool(repo_external_id)
                and str(active.get("repo_external_id")) != str(repo_external_id)
            ) or (
                bool(active.get("owner_id"))
                and bool(owner_id)
                and str(active.get("owner_id")) != str(owner_id)
            )
            if (
                identity_changed
                or active.get("verification_method", "oauth") != verification_method
                or active.get("installation_id", "") != installation_id
            ):
                gen += 1
            active.update(
                {
                    "repo_url": str(repo_url),
                    "provider": str(provider or "").strip().lower(),
                    "instance_url": str(instance_url or active.get("instance_url") or ""),
                    "repo_external_id": str(
                        repo_external_id or active.get("repo_external_id") or ""
                    ),
                    "owner_id": str(owner_id or active.get("owner_id") or ""),
                    "permission_level": str(
                        permission_level or active.get("permission_level") or ""
                    ),
                    "verification_method": str(verification_method or "oauth"),
                    "installation_id": installation_id,
                    "credential_ref": ""
                    if installation_id
                    else str(credential_ref or active.get("credential_ref") or ""),
                    "binding_generation": gen,
                    "verified_at": verified_at or now,
                    "updated_at": now,
                }
            )
            return deepcopy(active)

        prior_max = max(
            (
                int(item.get("binding_generation") or 0)
                for item in bindings
                if str(item.get("normalized_repo") or "").lower() == norm_key
            ),
            default=0,
        )
        record = {
            "id": self._next_id("gitbind"),
            "user_id": str(user_id),
            "normalized_repo": norm_key,
            "repo_url": str(repo_url),
            "provider": str(provider or "").strip().lower(),
            "instance_url": str(instance_url or ""),
            "repo_external_id": str(repo_external_id or ""),
            "owner_id": str(owner_id or ""),
            "permission_level": str(permission_level or ""),
            "verification_method": str(verification_method or "oauth"),
            "installation_id": installation_id,
            "credential_ref": str(credential_ref or ""),
            "binding_generation": prior_max + 1,
            "verified_at": verified_at or now,
            "revoked_at": None,
            "revoked_by": None,
            "revoke_reason": "",
            "created_at": now,
            "updated_at": now,
        }
        bindings.append(record)
        return deepcopy(record)

    @_in_memory_locked
    def get_active_git_repository_binding(self, normalized_repo: str) -> dict[str, Any] | None:
        norm_key = str(normalized_repo or "").strip().lower()
        return next(
            (
                deepcopy(item)
                for item in self.state.setdefault("gitBindings", [])
                if item.get("revoked_at") is None
                and str(item.get("normalized_repo") or "").lower() == norm_key
            ),
            None,
        )

    @_in_memory_locked
    def list_git_repository_bindings(self, include_revoked: bool = False) -> list[dict[str, Any]]:
        return [
            deepcopy(item)
            for item in reversed(self.state.setdefault("gitBindings", []))
            if include_revoked or item.get("revoked_at") is None
        ]

    @_in_memory_locked
    def revoke_git_repository_binding(
        self,
        binding_id: str,
        *,
        revoked_by: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        target = next(
            (
                item
                for item in self.state.setdefault("gitBindings", [])
                if item.get("id") == binding_id and item.get("revoked_at") is None
            ),
            None,
        )
        if not target:
            return None
        now = utc_now()
        target["revoked_at"] = now
        target["revoked_by"] = str(revoked_by)
        target["revoke_reason"] = str(reason or "")
        target["updated_at"] = now
        return deepcopy(target)

    @_in_memory_locked
    def transfer_git_repository_binding(
        self,
        binding_id: str,
        *,
        target_user_id: str,
        actor_user_id: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        bindings = self.state.setdefault("gitBindings", [])
        old = next(
            (
                item
                for item in bindings
                if item.get("id") == binding_id and item.get("revoked_at") is None
            ),
            None,
        )
        if not old:
            return None
        if old.get("installation_id"):
            raise app_grants.conflict(
                "github_app_binding_transfer", "请先解除安装关联，再由目标用户重新授权"
            )
        now = utc_now()
        old["revoked_at"] = now
        old["revoked_by"] = str(actor_user_id)
        old["revoke_reason"] = str(reason or "管理员转移绑定")
        old["updated_at"] = now
        new_record = {
            "id": self._next_id("gitbind"),
            "user_id": str(target_user_id),
            "normalized_repo": old["normalized_repo"],
            "repo_url": old["repo_url"],
            "provider": old["provider"],
            "instance_url": old.get("instance_url") or "",
            "repo_external_id": old.get("repo_external_id") or "",
            "owner_id": old.get("owner_id") or "",
            "permission_level": old.get("permission_level") or "",
            "verification_method": old.get("verification_method") or "oauth",
            "installation_id": "",
            "credential_ref": "",
            "binding_generation": int(old.get("binding_generation") or 1) + 1,
            "verified_at": now,
            "revoked_at": None,
            "revoked_by": None,
            "revoke_reason": "",
            "created_at": now,
            "updated_at": now,
        }
        bindings.append(new_record)
        return deepcopy(new_record)

    def list_github_authorization_references(self, user_id: str) -> list[str]:
        references: list[str] = []
        for session in self.state["sessions"]:
            if session.get("user_id") != user_id or session.get("revoked_at"):
                continue
            token_hash = self._session_token_hash(session)
            if token_hash:
                references.append(token_hash)
        latest = self.get_latest_github_authorization(user_id)
        if latest:
            references.append(latest)
        return list(dict.fromkeys(references))

    def clear_latest_github_authorization(self, user_id: str) -> None:
        getattr(self, "_github_authorization_references", {}).pop(user_id, None)

    def list_public_plugins(self) -> list[dict[str, Any]]:
        return [
            deepcopy(plugin) for plugin in self.state["plugins"] if plugin["status"] == "listed"
        ]

    def list_due_github_sync_plugins(
        self, limit: int, *, include_cdn: bool = True
    ) -> list[dict[str, Any]]:
        now = utc_now()
        due = [
            plugin
            for plugin in self.state["plugins"]
            if (
                plugin["status"] == "listed"
                or (
                    plugin["status"] == "pending"
                    and plugin.get("cdn_enabled") is True
                    and getattr(self, "_cdn_subscriptions", {}).get(plugin["id"], {}).get("state")
                    in {"queued", "submitted"}
                )
            )
            and plugin.get("hosting_mode", "git") == "git"
            and str(plugin.get("github_next_sync_at") or "") <= now
            and (include_cdn or plugin.get("cdn_enabled") is not True)
        ]
        due.sort(key=lambda plugin: str(plugin.get("github_next_sync_at") or ""))
        return deepcopy(due[:limit])

    def list_users(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["users"])

    def list_plugins(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["plugins"])

    def list_author_plugins(self, username: str) -> list[dict[str, Any]]:
        target = str(username or "").strip().lower()
        return [
            deepcopy(plugin)
            for plugin in self.state["plugins"]
            if str(plugin.get("owner_username") or plugin.get("owner_github_login") or "").lower()
            == target
            and plugin.get("status") == "listed"
        ]

    def has_active_plugins(self, user_id: str) -> bool:
        return any(
            plugin.get("owner_user_id") == user_id and plugin.get("status") in {"listed", "pending"}
            for plugin in self.state["plugins"]
        )

    def list_user_plugins(self, user_id: str, github_login: str = "") -> list[dict[str, Any]]:
        return [
            deepcopy(plugin)
            for plugin in self.state["plugins"]
            if plugin.get("owner_user_id") == user_id
        ]

    def list_submissions(self) -> list[dict[str, Any]]:
        return [
            deepcopy(submission)
            for submission in self.state["submissions"]
            if submission.get("status") == "pending"
        ]

    def list_api_keys(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["apiKeys"])

    def list_api_keys_for_user(self, user_id: str) -> list[dict[str, Any]]:
        return [
            deepcopy(api_key)
            for api_key in reversed(self.state["apiKeys"])
            if api_key.get("user_id") == user_id
        ]

    def list_options(self) -> dict[str, str]:
        return deepcopy(self.state["options"])

    def upsert_options(self, values: dict[str, str]) -> dict[str, str]:
        self.state["options"].update({key: str(value) for key, value in values.items()})
        return self.list_options()

    def summary(self) -> dict[str, int]:
        return {
            "users": len(self.state["users"]),
            "plugins": len(self.state["plugins"]),
            "submissions": len(self.state["submissions"]),
            "announcements": len(self.state["announcements"]),
        }

    def apply_artifact_publication(
        self, plugin_id: str, artifact_id: str, now: str, zip_patch: dict[str, Any] | None
    ) -> None:
        with self._lock:
            plugin = self.get_plugin(plugin_id)
            if not plugin:
                raise ValueError("repository_authorization_changed")
            original = plugin.copy()
            pending: list[dict[str, Any]] = []
            try:
                with self._plugin_write():
                    plugin.update(current_artifact_id=artifact_id, updated_at=now)
                    if zip_patch is None:
                        plugin["status"] = "listed"
                    else:
                        plugin.update(zip_patch, version_updated_at=now)
                        if plugin["status"] == "pending":
                            plugin.update(status="listed", listed_at=now)
                            pending.extend(self._complete_pending_submissions(plugin_id, "listed"))
            except BaseException:
                plugin.clear()
                plugin.update(original)
                for row in pending:
                    row["status"] = "pending"
                raise

    def get_plugin(self, plugin_id: str) -> dict[str, Any] | None:
        return self._find("plugins", "id", plugin_id)

    def reserve_zip_submission(
        self,
        user_id: str,
        key: str,
        digest: str,
        *,
        quarantine_key: str = "",
        lease_seconds: int = 300,
    ) -> dict[str, Any] | ZipSubmissionReservation:
        with self._plugin_write():
            now = datetime.now(UTC)
            for row in self.state["submissions"]:
                if row.get("user_id") != user_id or row.get("idempotency_key") != key:
                    continue
                expires = _parse_utc_timestamp(row.get("lease_expires_at"))
                if (
                    row["request_digest"] != digest
                    or row["status"] != "processing"
                    or row.get("plugin_id") is not None
                    or expires is None
                    or expires > now
                ):
                    return _zip_replay(digest, row["request_digest"], row.get("result_json"))
                old_key = row["payload"].get("quarantine_key")
                if old_key and old_key != quarantine_key:
                    self._queue_zip_cleanup(old_key)
                break
            else:
                row = {
                    "id": self._next_id("submission"),
                    "plugin_id": None,
                    "user_id": user_id,
                    "idempotency_key": key,
                    "created_at": utc_now(),
                }
                self.state["submissions"].append(row)
            token = uuid.uuid4().hex
            row.update(
                request_digest=digest,
                reservation_token=token,
                payload={"quarantine_key": quarantine_key},
                result_json=None,
                status="processing",
                lease_expires_at=_format_utc(now + timedelta(seconds=max(1, lease_seconds))),
                updated_at=utc_now(),
            )
            return ZipSubmissionReservation(row["id"], token)

    def _zip_reservation(self, reservation: ZipSubmissionReservation) -> dict[str, Any] | None:
        return next(
            (
                row
                for row in self.state["submissions"]
                if row["id"] == reservation.id
                and row["status"] == "processing"
                and row.get("reservation_token") == reservation.reservation_token
            ),
            None,
        )

    def record_zip_submission_quarantine(
        self, reservation: ZipSubmissionReservation, quarantine_key: str
    ) -> None:
        with self._plugin_write():
            row = self._zip_reservation(reservation)
            if row is None:
                raise _reservation_lost()
            row["payload"]["quarantine_key"] = quarantine_key

    def release_zip_submission(self, reservation: ZipSubmissionReservation) -> None:
        with self._plugin_write():
            row = self._zip_reservation(reservation)
            if row is not None:
                self.state["submissions"].remove(row)
                if key := row["payload"].get("quarantine_key"):
                    self._queue_zip_cleanup(key)

    def _queue_zip_cleanup(self, key: str, purpose: str = "quarantine") -> None:
        queue = self.state["zipQuarantineCleanup"]
        if key not in self.pending_zip_cleanup():
            queue.append(_zip_cleanup_entry(key, purpose))

    def enqueue_zip_cleanup(self, key: str, purpose: str = "quarantine") -> None:
        with self._plugin_write():
            self._queue_zip_cleanup(key, purpose)

    def pending_zip_cleanup(self) -> list[str]:
        with self._lock:
            return [
                row if isinstance(row, str) else row["quarantine_key"]
                for row in self.state["zipQuarantineCleanup"]
            ]

    def claim_zip_cleanup(self, key: str = "") -> dict[str, Any] | None:
        with self._plugin_write():
            now = datetime.now(UTC)
            queue = self.state["zipQuarantineCleanup"]
            for index, row in enumerate(queue):
                if isinstance(row, str):
                    row = queue[index] = _zip_cleanup_entry(row)
                if key and row["quarantine_key"] != key:
                    continue
                expires = _parse_utc_timestamp(row["claim_expires_at"])
                if expires and expires > now:
                    continue
                row.update(
                    claimed_at=now.isoformat(),
                    claim_expires_at=(now + timedelta(minutes=5)).isoformat(),
                )
                queue.append(queue.pop(index))
                return {**row, "in_grace": now < datetime.fromisoformat(row["grace_until"])}
            return None

    def finish_zip_cleanup(self, key: str, claimed_at: str, *, missing: bool = False) -> None:
        with self._plugin_write():
            queue = self.state["zipQuarantineCleanup"]
            for row in queue:
                if isinstance(row, str) or row["quarantine_key"] != key:
                    continue
                if row["claimed_at"] == claimed_at:
                    if missing:
                        row.update(claimed_at=None, claim_expires_at=None)
                    else:
                        queue.remove(row)
                return

    @contextmanager
    def _plugin_write(self) -> Iterator[None]:
        with self._lock:
            yield

    @asynccontextmanager
    async def zip_submission(
        self,
        user: dict[str, Any],
        payload: dict[str, Any],
        limit: int,
        reservation: ZipSubmissionReservation | None,
    ) -> AsyncIterator[tuple[dict[str, Any], None]]:
        with self._lock:
            plugins = self.state["plugins"]
            submissions = self.state["submissions"]
            reserved = None
            if reservation is not None:
                reserved = self._zip_reservation(reservation)
                if reserved is None or reserved["user_id"] != user["id"]:
                    raise _reservation_lost()
            plugin = None
            created = None
            try:
                with self._plugin_write():
                    _check_zip_limit(
                        sum(
                            p["owner_user_id"] == user["id"]
                            and p.get("hosting_mode") == "zip"
                            and p["status"] == "pending"
                            for p in plugins
                        ),
                        limit,
                    )
                    if self.get_owned_plugin_by_name(user["id"], payload["name"]):
                        raise PluginIdentityConflict("该用户名下已存在同名插件")
                    plugin = self.submit_plugin(user, payload)
                    created = submissions[-1]
                    if reserved is not None:
                        submissions.pop()
                    yield plugin, None
                    if reserved is not None and not reserved.get("result_json"):
                        raise RuntimeError("zip_submission_result_missing")
            except BaseException:
                if plugin is not None:
                    plugins[:] = [p for p in plugins if p["id"] != plugin["id"]]
                    if created in submissions:
                        submissions.remove(created)
                    if (
                        reserved is not None
                        and reservation is not None
                        and reserved.get("plugin_id") == plugin["id"]
                        and reserved["reservation_token"] == reservation.reservation_token
                    ):
                        reserved.update(plugin_id=None, result_json=None, status="processing")
                raise

    def set_submission_result(
        self,
        connection: None,
        reservation: ZipSubmissionReservation,
        payload: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        with self._lock:
            row = self._zip_reservation(reservation)
            if row is None:
                raise _reservation_lost()
            row.update(
                plugin_id=result["plugin"]["id"],
                payload={**payload, **row["payload"]},
                result_json=deepcopy(result),
                status="pending",
                lease_expires_at=None,
                updated_at=utc_now(),
            )

    def delete_plugin(self, plugin_id: str) -> bool:
        before = len(self.state["plugins"])
        self.state["plugins"] = [
            item for item in self.state["plugins"] if item.get("id") != plugin_id
        ]
        self.state["submissions"] = [
            item for item in self.state["submissions"] if item.get("plugin_id") != plugin_id
        ]
        return len(self.state["plugins"]) != before

    def _set_plugin_reports(self, reports: list[dict[str, Any]]) -> None:
        self.state["pluginReports"] = reports

    def create_plugin_report(
        self, plugin_id: str, reporter_id: str, payload: PluginReportSubmission
    ) -> dict[str, Any] | None:
        with self._lock:
            plugin = self.get_plugin(plugin_id)
            if not plugin or plugin["status"] != "listed":
                return None
            reports = self.state["pluginReports"]
            now = datetime.now(UTC)
            start, end = report_day_bounds(now)
            count = sum(
                start <= datetime.fromisoformat(r["created_at"]) < end
                for r in reports
                if r["reporter_id"] == reporter_id
            )
            check_report_quota(count, now, end)
            receipt = {"id": uuid.uuid4().hex, "status": "pending", "created_at": _format_utc(now)}
            report = {
                **receipt,
                "plugin_id": plugin_id,
                "plugin_name": plugin["name"],
                "reporter_id": reporter_id,
                "category": payload.category,
                "reason": payload.reason,
                "resolution_note": None,
                "resolved_at": None,
                "resolved_by": None,
            }
            self._set_plugin_reports([*reports, report])
            return receipt

    def list_plugin_reports(self, status: ReportStatus, limit: int, offset: int) -> dict[str, Any]:
        with self._lock:
            reports = sorted(
                (r for r in self.state["pluginReports"] if r["status"] == status),
                key=lambda r: (datetime.fromisoformat(r["created_at"]), r["id"]),
                reverse=True,
            )
            return {
                "items": deepcopy(reports[offset : offset + limit]),
                "total": len(reports),
                "limit": limit,
                "offset": offset,
            }

    def resolve_plugin_report(
        self, report_id: str, resolved_by: str, payload: PluginReportResolution
    ) -> dict[str, Any] | None:
        with self._lock:
            reports = self.state["pluginReports"]
            for index, report in enumerate(reports):
                if report["id"] != report_id:
                    continue
                if report["status"] != "pending":
                    raise PluginReportAlreadyResolved
                updated = {
                    **report,
                    "status": payload.status,
                    "resolution_note": payload.resolution_note,
                    "resolved_at": utc_now(),
                    "resolved_by": resolved_by,
                }
                self._set_plugin_reports([*reports[:index], updated, *reports[index + 1 :]])
                return updated.copy()
            return None

    def get_plugin_by_author(self, username: str, name: str) -> dict[str, Any] | None:
        target = str(username or "").strip().lower()
        return next(
            (
                p
                for p in self.state["plugins"]
                if str(p.get("owner_username") or p.get("owner_github_login") or "").lower()
                == target
                and p["name"].lower() == name.lower()
            ),
            None,
        )

    def get_owned_plugin_by_name(self, user_id: str, name: str) -> dict[str, Any] | None:
        return next(
            (
                p
                for p in self.state["plugins"]
                if p.get("owner_user_id") == user_id and p["name"].lower() == name.lower()
            ),
            None,
        )

    def _plugin_registration_identity(
        self, user: dict[str, Any], payload: dict[str, Any]
    ) -> tuple[str, dict[str, Any] | None]:
        existing = (
            self.get_plugin(str(payload["id"]))
            if payload.get("id")
            else self.get_owned_plugin_by_name(user["id"], payload["name"])
        )
        if existing and existing.get("owner_user_id") != user["id"]:
            raise PermissionError("plugin_owner_mismatch")
        if existing:
            if existing.get("hosting_mode", "git") != (payload.get("hosting_mode") or "git"):
                raise PluginIdentityConflict("插件托管方式不一致")
            _, _, existing_repo_key = _canonical_repo_fields(
                str(existing.get("normalized_repo") or existing.get("repo") or "")
            )
            _, _, payload_repo_key = _canonical_repo_fields(
                str(payload.get("normalized_repo") or payload.get("repo") or "")
            )
            if existing_repo_key != payload_repo_key:
                raise PluginIdentityConflict("该用户名下的插件名已关联其他仓库")
        plugin_id = existing["id"] if existing else (payload.get("id") or payload["name"])
        if not existing and self.get_plugin(plugin_id):
            plugin_id = new_id("astrbot_plugin")
        owner_username = (
            (existing or {}).get("owner_username")
            or (existing or {}).get("owner_github_login")
            or user.get("public_username")
            or user.get("github_login")
            or user.get("internal_username")
            or ""
        )
        self._check_plugin_identity(
            {
                **payload,
                "id": plugin_id,
                "owner_user_id": user["id"],
                "owner_github_login": (existing or {}).get(
                    "owner_github_login", user.get("github_login", "")
                ),
                "owner_username": owner_username,
            }
        )
        return plugin_id, existing

    def _check_plugin_identity(self, candidate: dict[str, Any]) -> None:
        candidate_name = str(candidate.get("name") or "").strip().lower()
        candidate_author = str(candidate.get("author") or "").strip().lower()
        login = str(candidate.get("owner_github_login") or "").lower()
        owner_username = str(candidate.get("owner_username") or login).lower()
        for other in self.state["plugins"]:
            if other["id"] == candidate["id"]:
                continue
            same_name = str(other.get("name") or "").strip().lower() == candidate_name
            same_owner = other.get("owner_user_id") == candidate.get("owner_user_id")
            other_login = str(other.get("owner_github_login") or "").lower()
            other_username = str(other.get("owner_username") or other_login).lower()
            same_login = bool(login) and other_login == login
            same_username = bool(owner_username) and other_username == owner_username
            if same_name and (same_owner or same_login or same_username):
                raise PluginIdentityConflict("该用户名下已存在同名插件")
            other_author = str(other.get("author") or "").strip().lower()
            if same_name and candidate_author and other_author == candidate_author:
                raise PluginIdentityConflict("已存在相同作者与插件名组合的插件")
            _, _, other_repo_key = _canonical_repo_fields(
                str(other.get("normalized_repo") or other.get("repo") or "")
            )
            _, _, candidate_repo_key = _canonical_repo_fields(
                str(candidate.get("normalized_repo") or candidate.get("repo") or "")
            )
            if (
                candidate.get("hosting_mode", "git") == "git"
                and other.get("hosting_mode", "git") == "git"
                and candidate_repo_key
                and other_repo_key == candidate_repo_key
            ):
                raise PluginIdentityConflict("该仓库已登记为其他插件")

    def get_comment(self, comment_id: str) -> dict[str, Any] | None:
        return self._find("comments", "id", comment_id)

    def submit_plugin(
        self, user: dict[str, Any], payload: dict[str, Any], *, submitted_by: str = ""
    ) -> dict[str, Any]:
        payload = _hosting_payload(payload)
        plugin_id, existing = self._plugin_registration_identity(user, payload)
        incoming_version = str(payload.get("repo_version") or payload.get("version") or "")
        explicit_version_updated_at = normalize_commit_timestamp(payload.get("version_updated_at"))
        resolved_version_updated_at = explicit_version_updated_at or (
            utc_now()
            if incoming_version
            and incoming_version != str((existing or {}).get("repo_version") or "")
            else (existing or {}).get("version_updated_at") or utc_now()
        )
        plugin = self._normalize_plugin(
            {
                **(existing or {}),
                **plugin_metadata_from_payload(payload),
                **(
                    {
                        key: existing[key]
                        for key in ("cdn_enabled", "cdn_generation", "cdn_whitelist")
                        if key in existing
                    }
                    if existing
                    else {}
                ),
                "id": plugin_id,
                "name": payload["name"],
                "display_name": payload.get("display_name") or "",
                "desc": payload["desc"],
                "author": payload["author"],
                "repo": payload["repo"],
                "hosting_mode": payload.get("hosting_mode") or "git",
                "tags": payload.get("tags", []),
                "social_link": payload.get("social_link", ""),
                "category": (
                    payload["category"]
                    if payload.get("category")
                    else (existing or {}).get("category", payload.get("category", "other"))
                ),
                "category_source": (
                    payload.get("category_source") or "user"
                    if payload.get("category")
                    else (existing or {}).get("category_source", "user")
                ),
                "repo_version": payload.get("repo_version")
                or payload.get("version")
                or (existing or {}).get("repo_version", ""),
                "current_artifact_id": (existing or {}).get("current_artifact_id"),
                "owner_user_id": user["id"],
                "owner_github_login": (existing or {}).get(
                    "owner_github_login", user.get("github_login", "")
                ),
                "owner_username": (existing or {}).get("owner_username")
                or (existing or {}).get("owner_github_login")
                or user.get("public_username")
                or user.get("github_login")
                or user.get("internal_username")
                or "",
                "status": (existing or {}).get("status", "pending"),
                "stars": int((existing or {}).get("stars") or 0),
                "likes": int((existing or {}).get("likes") or 0),
                "comments_count": int((existing or {}).get("comments_count") or 0),
                "created_at": (existing or {}).get("created_at") or utc_now(),
                "version_updated_at": resolved_version_updated_at,
                "updated_at": utc_now(),
            }
        )
        self.state["submissions"].append(
            {
                "id": self._next_id("submission"),
                "plugin_id": plugin["id"],
                "user_id": submitted_by or user["id"],
                "payload": deepcopy(payload),
                "status": "pending",
                "created_at": utc_now(),
            }
        )
        self._upsert_plugin(plugin)
        return deepcopy(plugin)

    def register_plugin(self, user: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        payload = _hosting_payload(payload)
        plugin_id, existing = self._plugin_registration_identity(user, payload)
        if existing:
            if existing.get("owner_user_id") != user.get("id"):
                raise PermissionError("plugin_owner_mismatch")
            return existing
        repo_provider, repo_external_id, normalized_repo = _canonical_repo_fields(
            str(payload.get("repo") or ""),
            str(payload.get("repo_provider") or ""),
            str(payload.get("repo_external_id") or ""),
        )
        plugin = self._normalize_plugin(
            {
                **plugin_metadata_from_payload(payload),
                "id": plugin_id,
                "name": payload["name"],
                "display_name": payload.get("display_name") or "",
                "desc": payload["desc"],
                "author": payload["author"],
                "repo": payload["repo"],
                "hosting_mode": payload.get("hosting_mode") or "git",
                "repo_provider": repo_provider,
                "repo_external_id": repo_external_id,
                "normalized_repo": normalized_repo,
                "tags": payload.get("tags", []),
                "category": payload.get("category") or "other",
                "category_source": payload.get("category_source") or "user",
                "owner_user_id": user["id"],
                "owner_github_login": user.get("github_login", ""),
                "owner_username": user.get("public_username")
                or user.get("github_login")
                or user.get("internal_username")
                or "",
                "status": "pending",
                "stars": 0,
                "likes": 0,
                "comments_count": 0,
                "repo_version": payload.get("version", ""),
                "current_artifact_id": None,
                "created_at": utc_now(),
                "updated_at": utc_now(),
                "version_updated_at": (
                    normalize_commit_timestamp(payload.get("version_updated_at")) or utc_now()
                ),
            }
        )
        self._upsert_plugin(plugin)
        return deepcopy(plugin)

    def update_plugin_status(
        self,
        plugin_id: str,
        status: str,
        by_user_id: str | None,
    ) -> dict[str, Any] | None:
        plugin = self.get_plugin(plugin_id)
        if not plugin:
            return None
        plugin["status"] = status
        plugin["moderated_by"] = by_user_id
        if status == "listed":
            plugin["listed_at"] = utc_now()
            for key in ("unlist_reason", "unlisted_at", "unlisted_by"):
                plugin.pop(key, None)
        self._complete_pending_submissions(plugin_id, status)
        plugin["updated_at"] = utc_now()
        return deepcopy(plugin)

    def unlist_plugin(
        self,
        plugin_id: str,
        by_user_id: str,
        reason: str,
    ) -> dict[str, Any] | None:
        plugin = self.get_plugin(plugin_id)
        if not plugin:
            return None
        plugin["status"] = "unlisted"
        plugin["moderated_by"] = by_user_id
        plugin["unlist_reason"] = reason
        plugin["unlisted_at"] = utc_now()
        plugin["unlisted_by"] = by_user_id
        plugin["updated_at"] = utc_now()
        self._complete_pending_submissions(plugin_id, "unlisted")
        return deepcopy(plugin)

    def request_plugin_listing(
        self,
        plugin_id: str,
        user_id: str,
    ) -> dict[str, Any] | None:
        plugin = self.get_plugin(plugin_id)
        if not plugin:
            return None
        plugin["status"] = "pending"
        plugin["moderated_by"] = None
        plugin["updated_at"] = utc_now()
        payload = submission_payload_from_plugin(plugin)
        existing = next(
            (
                submission
                for submission in self.state["submissions"]
                if submission.get("plugin_id") == plugin_id
                and submission.get("status") == "pending"
            ),
            None,
        )
        if existing:
            existing["payload"] = deepcopy(payload)
            existing["user_id"] = user_id
        else:
            self.state["submissions"].append(
                {
                    "id": self._next_id("submission"),
                    "plugin_id": plugin_id,
                    "user_id": user_id,
                    "payload": deepcopy(payload),
                    "status": "pending",
                    "created_at": utc_now(),
                }
            )
        return deepcopy(plugin)

    def update_plugin_metadata(
        self,
        plugin_id: str,
        patch: dict[str, Any],
        *,
        cdn_observation: CdnObservation | None = None,
    ) -> dict[str, Any] | None:
        plugin = self.get_plugin(plugin_id)
        if not plugin:
            return None
        if cdn_observation and not cdn_observation.matches(plugin):
            return deepcopy(plugin)
        changes = {key: value for key, value in patch.items() if value is not None}
        if plugin.get("hosting_mode") == "zip":
            for field in ("name", "author"):
                value = changes.get(field)
                if value and str(value) != str(plugin.get(field) or ""):
                    raise PluginIdentityConflict("纯 ZIP 插件的登记身份不能修改")
        if is_stale_observation(plugin, changes, "github_sync_fetched_at"):
            return deepcopy(plugin)
        explicit_version_updated_at = normalize_commit_timestamp(
            changes.pop("version_updated_at", None)
        )
        if "repo" in changes:
            new_repo = str(changes["repo"])
            prev_norm = str(plugin.get("normalized_repo") or "")
            repo_provider, repo_external_id, normalized_repo = _canonical_repo_fields(
                new_repo,
                str(changes.get("repo_provider") or ""),
                str(changes.get("repo_external_id") or ""),
            )
            if normalized_repo == prev_norm:
                if "repo_provider" not in changes and not repo_provider:
                    repo_provider = str(plugin.get("repo_provider") or "")
                if "repo_external_id" not in changes:
                    repo_external_id = str(plugin.get("repo_external_id") or "")
            elif "version_updated_at_calibrated_version" not in changes:
                changes["version_updated_at_calibrated_version"] = ""
            changes["repo_provider"] = repo_provider
            changes["repo_external_id"] = repo_external_id
            changes["normalized_repo"] = normalized_repo
        new_repo_version = str(changes.get("repo_version") or "")
        if explicit_version_updated_at:
            changes["version_updated_at"] = explicit_version_updated_at
        elif new_repo_version and new_repo_version != str(plugin.get("repo_version") or ""):
            changes["version_updated_at"] = utc_now()
        self._check_plugin_identity({**plugin, **changes})
        plugin.update(changes)
        plugin["updated_at"] = utc_now()
        if cdn_observation and cdn_observation.version == plugin.get("repo_version"):
            CdnSubscriptions(self).queue_in_memory(
                plugin, cdn_observation.generation, cdn_observation.source_target
            )
        return deepcopy(plugin)

    def _complete_pending_submissions(self, plugin_id: str, status: str) -> list[dict[str, Any]]:
        changed = []
        if status == "pending":
            return changed
        for submission in self.state["submissions"]:
            if submission.get("plugin_id") == plugin_id and submission.get("status") == "pending":
                submission["status"] = status
                changed.append(submission)
        return changed

    def add_comment(
        self,
        plugin_id: str,
        user_id: str,
        body: str,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        comment = {
            "id": self._next_id("comment"),
            "plugin_id": plugin_id,
            "user_id": user_id,
            "parent_id": parent_id,
            "body": body,
            "muted": False,
            "deleted": False,
            "likes": 0,
            "created_at": utc_now(),
        }
        self.state["comments"].append(comment)
        plugin = self.get_plugin(plugin_id)
        if plugin:
            plugin["comments_count"] = len(self.list_comments(plugin_id))
        return deepcopy(comment)

    def like_plugin(self, plugin_id: str, user_id: str) -> dict[str, Any] | None:
        plugin = self.get_plugin(plugin_id)
        if not plugin:
            return None
        if not self._has_like("pluginLikes", plugin_id, user_id):
            self.state["pluginLikes"].append(
                {"plugin_id": plugin_id, "user_id": user_id, "created_at": utc_now()}
            )
            plugin["likes"] = int(plugin.get("likes") or 0) + 1
            plugin["updated_at"] = utc_now()
        return deepcopy({**plugin, "liked": True})

    def unlike_plugin(self, plugin_id: str, user_id: str) -> dict[str, Any] | None:
        plugin = self.get_plugin(plugin_id)
        if not plugin:
            return None
        before = len(self.state["pluginLikes"])
        self.state["pluginLikes"] = [
            like
            for like in self.state["pluginLikes"]
            if not (like["plugin_id"] == plugin_id and like["user_id"] == user_id)
        ]
        if len(self.state["pluginLikes"]) != before:
            plugin["likes"] = max(0, int(plugin.get("likes") or 0) - 1)
            plugin["updated_at"] = utc_now()
        return deepcopy({**plugin, "liked": False})

    def record_plugin_view(
        self,
        plugin_id: str,
        visitor_hash: str,
        view_date: date | None = None,
    ) -> bool:
        with self._lock:
            plugin = self.get_plugin(plugin_id)
            if not plugin or plugin.get("status") != "listed":
                return False
            day = (view_date or datetime.now(UTC).date()).isoformat()
            visitors_by_bucket = self.state.setdefault("pluginViewVisitors", {})
            bucket_key = f"{day}:{plugin_id}"
            seen = visitors_by_bucket.setdefault(bucket_key, [])
            if visitor_hash in seen:
                return False
            seen.append(visitor_hash)
            daily_views = self.state.setdefault("pluginDailyViews", {}).setdefault(plugin_id, {})
            daily_views[day] = int(daily_views.get(day) or 0) + 1
            return True

    def prune_plugin_view_visitors(self, retain_days: int = VIEW_VISITOR_RETENTION_DAYS) -> int:
        cutoff = (datetime.now(UTC).date() - timedelta(days=max(1, int(retain_days)))).isoformat()
        with self._lock:
            visitors_by_bucket = self.state.setdefault("pluginViewVisitors", {})
            expired_keys = [
                key for key in visitors_by_bucket if ":" in key and key.split(":", 1)[0] < cutoff
            ]
            removed = 0
            for key in expired_keys:
                entries = visitors_by_bucket.pop(key, [])
                removed += len(entries) if isinstance(entries, list) else 1
            return removed

    def list_plugin_ranking_signals(
        self,
        days: int = RANKING_WINDOW_DAYS,
        *,
        now: datetime | None = None,
    ) -> dict[str, PluginRankingSignals]:
        window = max(1, int(days))
        current_time = now or datetime.now(UTC)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=UTC)
        cutoff_dt = current_time - timedelta(days=window)
        cutoff_day = (current_time.date() - timedelta(days=window - 1)).isoformat()

        with self._lock:
            listed_ids = {
                str(plugin["id"])
                for plugin in self.state["plugins"]
                if plugin.get("status") == "listed"
            }
            recent_likes: dict[str, int] = {}
            for like in self.state["pluginLikes"]:
                plugin_id = str(like.get("plugin_id") or "")
                if plugin_id not in listed_ids:
                    continue
                created = _parse_utc_timestamp(like.get("created_at"))
                if created is not None and created >= cutoff_dt:
                    recent_likes[plugin_id] = recent_likes.get(plugin_id, 0) + 1

            recent_comments: dict[str, int] = {}
            for comment in self.state["comments"]:
                if comment.get("deleted"):
                    continue
                plugin_id = str(comment.get("plugin_id") or "")
                if plugin_id not in listed_ids:
                    continue
                created = _parse_utc_timestamp(comment.get("created_at"))
                if created is not None and created >= cutoff_dt:
                    recent_comments[plugin_id] = recent_comments.get(plugin_id, 0) + 1

            recent_views: dict[str, int] = {}
            daily_views_by_plugin = self.state.get("pluginDailyViews") or {}
            for plugin_id in listed_ids:
                per_day = daily_views_by_plugin.get(plugin_id)
                if not isinstance(per_day, dict):
                    continue
                total = sum(
                    max(0, int(count or 0))
                    for day, count in per_day.items()
                    if str(day) >= cutoff_day
                )
                if total > 0:
                    recent_views[plugin_id] = total

            return {
                plugin_id: PluginRankingSignals(
                    recent_likes=recent_likes.get(plugin_id, 0),
                    recent_comments=recent_comments.get(plugin_id, 0),
                    recent_views=recent_views.get(plugin_id, 0),
                )
                for plugin_id in listed_ids
            }

    def like_comment(self, comment_id: str, user_id: str) -> dict[str, Any] | None:
        comment = self.get_comment(comment_id)
        if not comment or comment.get("deleted"):
            return None
        if not self._has_like("commentLikes", comment_id, user_id):
            self.state["commentLikes"].append({"comment_id": comment_id, "user_id": user_id})
            comment["likes"] = int(comment.get("likes") or 0) + 1
        user = self.get_user_by_id(comment["user_id"]) or {}
        return {**self._comment_with_user(comment, user), "liked": True}

    def unlike_comment(self, comment_id: str, user_id: str) -> dict[str, Any] | None:
        comment = self.get_comment(comment_id)
        if not comment or comment.get("deleted"):
            return None
        before = len(self.state["commentLikes"])
        self.state["commentLikes"] = [
            like
            for like in self.state["commentLikes"]
            if not (like["comment_id"] == comment_id and like["user_id"] == user_id)
        ]
        if len(self.state["commentLikes"]) != before:
            comment["likes"] = max(0, int(comment.get("likes") or 0) - 1)
        user = self.get_user_by_id(comment["user_id"]) or {}
        return {**self._comment_with_user(comment, user), "liked": False}

    def delete_comment(self, comment_id: str, by_user_id: str) -> dict[str, Any] | None:
        comment = self._find("comments", "id", comment_id)
        if not comment:
            return None
        comment["deleted"] = True
        comment["deleted_by"] = by_user_id
        comment["deleted_at"] = utc_now()
        for reply in self.state["comments"]:
            if reply.get("parent_id") == comment_id and not reply.get("deleted"):
                reply["deleted"] = True
                reply["deleted_by"] = by_user_id
                reply["deleted_at"] = utc_now()
        plugin = self.get_plugin(comment["plugin_id"])
        if plugin:
            plugin["comments_count"] = len(self.list_comments(comment["plugin_id"]))
        return deepcopy(comment)

    def mute_user(
        self,
        user_id: str,
        muted_until: str,
        by_user_id: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        user["muted_until"] = muted_until
        user["muted_by"] = by_user_id
        user["muted_reason"] = reason
        user["updated_at"] = utc_now()
        return deepcopy(user)

    def unmute_user(self, user_id: str) -> dict[str, Any] | None:
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        user["muted_until"] = None
        user["muted_by"] = None
        user["muted_reason"] = ""
        user["updated_at"] = utc_now()
        return deepcopy(user)

    def update_user_role(self, user_id: str, role: str) -> dict[str, Any] | None:
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        user["role"] = normalize_role(role).value
        user["updated_at"] = utc_now()
        return deepcopy(user)

    @_in_memory_locked
    def delete_user(self, user_id: str, replacement_user_id: str) -> dict[str, Any] | None:
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        self._check_retained_installations(user_id)
        for plugin in self.state["plugins"]:
            if plugin.get("owner_user_id") == user_id:
                self._check_plugin_identity({**plugin, "owner_user_id": replacement_user_id})
        for plugin in self.state["plugins"]:
            if plugin.get("owner_user_id") == user_id:
                plugin["owner_user_id"] = replacement_user_id
                plugin["updated_at"] = utc_now()
            if plugin.get("moderated_by") == user_id:
                plugin["moderated_by"] = None
        removed_comment_ids = {
            comment["id"] for comment in self.state["comments"] if comment.get("user_id") == user_id
        }
        self.state["comments"] = [
            comment for comment in self.state["comments"] if comment.get("user_id") != user_id
        ]
        for comment in self.state["comments"]:
            if comment.get("parent_id") in removed_comment_ids:
                comment["parent_id"] = None
            if comment.get("deleted_by") == user_id:
                comment["deleted_by"] = None
        self.state["submissions"] = [
            submission
            for submission in self.state["submissions"]
            if submission.get("user_id") != user_id
        ]
        self.state["announcements"] = [
            announcement
            for announcement in self.state["announcements"]
            if announcement.get("author_user_id") != user_id
        ]
        self.state["pluginLikes"] = [
            like for like in self.state["pluginLikes"] if like.get("user_id") != user_id
        ]
        self.state["commentLikes"] = [
            like
            for like in self.state["commentLikes"]
            if like.get("user_id") != user_id and like.get("comment_id") not in removed_comment_ids
        ]
        for target in self.state["users"]:
            if target.get("muted_by") == user_id:
                target["muted_by"] = None
        self._revoke_sessions_for_user_locked(user_id)
        for collection in ("notifications", "apiKeys", "oauthIdentities"):
            self.state[collection] = [
                item for item in self.state[collection] if item.get("user_id") != user_id
            ]
        self.state["oauthCredentials"] = {
            ref: cred
            for ref, cred in self.state.setdefault("oauthCredentials", {}).items()
            if cred.get("user_id") != user_id
        }
        for binding in self.state.setdefault("gitBindings", []):
            if binding.get("user_id") == user_id and binding.get("revoked_at") is None:
                binding["user_id"] = replacement_user_id
                binding["credential_ref"] = ""
                binding["binding_generation"] = int(binding.get("binding_generation") or 1) + 1
                binding["updated_at"] = utc_now()
        self._drop_user_plugin_grants_locked(user_id)
        self.state["users"] = [item for item in self.state["users"] if item["id"] != user_id]
        self._refresh_like_counts()
        for plugin in self.state["plugins"]:
            plugin["comments_count"] = len(self.list_comments(plugin["id"]))
        return deepcopy(user)

    def update_user_profile(
        self,
        user_id: str,
        profile: dict[str, Any],
    ) -> dict[str, Any] | None:
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        for key in USER_PROFILE_FIELDS:
            if key in profile:
                user[key] = profile[key]
        user["updated_at"] = utc_now()
        return deepcopy(user)

    def set_user_uploaded_avatar(
        self,
        user_id: str,
        *,
        url: str,
        profile_id: str,
        object_id: str,
        sha256: str,
        expected_object_id: str,
    ) -> dict[str, Any] | None:
        """Point the user at a new uploaded avatar; fails if another upload landed first."""
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        if (user.get("uploaded_avatar_object_id") or "") != expected_object_id:
            return None
        user["uploaded_avatar_url"] = url
        user["uploaded_avatar_profile_id"] = profile_id
        user["uploaded_avatar_object_id"] = object_id
        user["uploaded_avatar_sha256"] = sha256
        user["uploaded_avatar_updated_at"] = utc_now()
        user["updated_at"] = utc_now()
        return deepcopy(user)

    def clear_user_uploaded_avatar(
        self,
        user_id: str,
        *,
        expected_object_id: str,
    ) -> dict[str, Any] | None:
        """Drop the uploaded avatar reference; the remote object is left for storage GC."""
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        if (user.get("uploaded_avatar_object_id") or "") != expected_object_id:
            return None
        user["uploaded_avatar_url"] = ""
        user["uploaded_avatar_profile_id"] = ""
        user["uploaded_avatar_object_id"] = ""
        user["uploaded_avatar_sha256"] = ""
        user["uploaded_avatar_updated_at"] = None
        user["updated_at"] = utc_now()
        return deepcopy(user)

    @_in_memory_locked
    def merge_user_into_user(self, from_user_id: str, to_user_id: str) -> dict[str, Any] | None:
        source = self.get_user_by_id(from_user_id)
        target = self.get_user_by_id(to_user_id)
        if not source or not target:
            return target
        self._check_retained_installations(from_user_id)

        for plugin in self.state["plugins"]:
            if plugin.get("owner_user_id") == from_user_id:
                self._check_plugin_identity({**plugin, "owner_user_id": to_user_id})
        for plugin in self.state["plugins"]:
            if plugin.get("owner_user_id") == from_user_id:
                plugin["owner_user_id"] = to_user_id
            if plugin.get("moderated_by") == from_user_id:
                plugin["moderated_by"] = to_user_id
        target_submission_keys = {
            str(row.get("idempotency_key") or "")
            for row in self.state["submissions"]
            if row.get("user_id") == to_user_id and str(row.get("idempotency_key") or "").strip()
        }
        kept_submissions: list[dict[str, Any]] = []
        for submission in self.state["submissions"]:
            if (
                submission.get("user_id") == from_user_id
                and str(submission.get("idempotency_key") or "") in target_submission_keys
            ):
                if submission.get("status") == "processing" and not submission.get("plugin_id"):
                    # Drop stale colliding processing reservations instead of violating the
                    # processing/idempotency_key invariant, preserving quarantine cleanup.
                    if key := str(
                        (submission.get("payload") or {}).get("quarantine_key") or ""
                    ).strip():
                        self._queue_zip_cleanup(key)
                    continue
                submission["idempotency_key"] = ""
            if submission.get("user_id") == from_user_id:
                submission["user_id"] = to_user_id
            kept_submissions.append(submission)
        self.state["submissions"] = kept_submissions
        for comment in self.state["comments"]:
            if comment.get("user_id") == from_user_id:
                comment["user_id"] = to_user_id
            if comment.get("deleted_by") == from_user_id:
                comment["deleted_by"] = to_user_id
        for announcement in self.state["announcements"]:
            if announcement.get("author_user_id") == from_user_id:
                announcement["author_user_id"] = to_user_id
        for notification in self.state["notifications"]:
            if notification.get("user_id") == from_user_id:
                notification["user_id"] = to_user_id
        for api_key in self.state["apiKeys"]:
            if api_key.get("user_id") == from_user_id:
                api_key["user_id"] = to_user_id
        for identity in self.state["oauthIdentities"]:
            if identity.get("user_id") == from_user_id:
                identity["user_id"] = to_user_id
        for cred in self.state.setdefault("oauthCredentials", {}).values():
            if cred.get("user_id") == from_user_id:
                cred["user_id"] = to_user_id
        for binding in self.state.setdefault("gitBindings", []):
            if binding.get("user_id") == from_user_id:
                binding["user_id"] = to_user_id
        self._merge_likes("pluginLikes", "plugin_id", from_user_id, to_user_id)
        self._merge_likes("commentLikes", "comment_id", from_user_id, to_user_id)
        self._refresh_like_counts()
        for user in self.state["users"]:
            if user.get("muted_by") == from_user_id:
                user["muted_by"] = to_user_id
        self._drop_user_plugin_grants_locked(from_user_id)
        # An uploaded avatar is a first-class profile field: carry it over when the surviving
        # account has none, so a merge never silently degrades the target to the fallback image.
        if not (target.get("uploaded_avatar_object_id") or "") and source.get(
            "uploaded_avatar_object_id"
        ):
            target["uploaded_avatar_url"] = source["uploaded_avatar_url"]
            target["uploaded_avatar_profile_id"] = source["uploaded_avatar_profile_id"]
            target["uploaded_avatar_object_id"] = source["uploaded_avatar_object_id"]
            target["uploaded_avatar_sha256"] = source["uploaded_avatar_sha256"]
            target["uploaded_avatar_updated_at"] = source.get("uploaded_avatar_updated_at")
            target["updated_at"] = utc_now()
        if not str(target.get("bio") or "").strip() and str(source.get("bio") or "").strip():
            target["bio"] = source["bio"]
            target["updated_at"] = utc_now()
        self.state["users"] = [user for user in self.state["users"] if user["id"] != from_user_id]
        return deepcopy(target)

    def publish_announcement(
        self,
        title: str,
        body: str,
        author_user_id: str,
    ) -> dict[str, Any]:
        now = utc_now()
        announcement = {
            "id": self._next_id("announcement"),
            "title": title,
            "body": body,
            "author_user_id": author_user_id,
            "created_at": now,
            "updated_at": now,
        }
        self.state["announcements"].insert(0, announcement)
        return deepcopy(announcement)

    def update_announcement(
        self,
        announcement_id: str | int,
        *,
        title: str | None = None,
        body: str | None = None,
        expected_updated_at: str | None = None,
    ) -> dict[str, Any] | None:
        for announcement in self.state["announcements"]:
            if str(announcement["id"]) == str(announcement_id):
                current_updated_at = announcement.get("updated_at") or announcement.get(
                    "created_at"
                )
                if expected_updated_at is not None and current_updated_at != expected_updated_at:
                    raise AnnouncementConflict("Announcement was updated by another administrator")
                if title is not None:
                    announcement["title"] = title
                if body is not None:
                    announcement["body"] = body
                announcement["updated_at"] = utc_now()
                return deepcopy(announcement)
        return None

    def delete_announcement(self, announcement_id: str | int) -> bool:
        before = len(self.state["announcements"])
        self.state["announcements"] = [
            announcement
            for announcement in self.state["announcements"]
            if str(announcement["id"]) != str(announcement_id)
        ]
        return len(self.state["announcements"]) != before

    def list_announcements(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["announcements"])

    def create_notification(
        self,
        user_id: str,
        title: str,
        body: str,
        notification_type: str = "system",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        notification = {
            "id": self._next_id("notification"),
            "user_id": user_id,
            "type": notification_type,
            "title": title,
            "body": body,
            "metadata": metadata or {},
            "read": False,
            "created_at": utc_now(),
        }
        self.state["notifications"].insert(0, notification)
        return deepcopy(notification)

    def create_notification_once(
        self,
        user_id: str,
        title: str,
        body: str,
        notification_type: str,
        metadata: dict[str, Any],
        dedupe_key: str,
    ) -> dict[str, Any]:
        for notification in self.state["notifications"]:
            if notification.get("dedupe_key") == dedupe_key:
                return deepcopy(notification)
        notification = self.create_notification(
            user_id,
            title,
            body,
            notification_type,
            metadata,
        )
        self.state["notifications"][0]["dedupe_key"] = dedupe_key
        notification["dedupe_key"] = dedupe_key
        return notification

    def list_notifications(
        self,
        user_id: str,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        notifications = [
            deepcopy(notification)
            for notification in self.state["notifications"]
            if notification["user_id"] == user_id
        ]
        return notifications[offset : offset + limit]

    def count_notifications(self, user_id: str) -> int:
        return sum(
            1 for notification in self.state["notifications"] if notification["user_id"] == user_id
        )

    def count_unread_notifications(self, user_id: str) -> int:
        return sum(
            1
            for notification in self.state["notifications"]
            if notification["user_id"] == user_id and not notification.get("read")
        )

    def mark_notifications_read(self, user_id: str) -> int:
        updated = 0
        for notification in self.state["notifications"]:
            if notification["user_id"] == user_id and not notification.get("read"):
                notification["read"] = True
                updated += 1
        return updated

    def delete_notifications(
        self,
        user_id: str,
        notification_ids: list[str] | None = None,
    ) -> int:
        id_set = set(notification_ids or [])
        if notification_ids is not None and not id_set:
            return 0
        before = len(self.state["notifications"])
        self.state["notifications"] = [
            notification
            for notification in self.state["notifications"]
            if not (
                notification["user_id"] == user_id
                and (notification_ids is None or notification["id"] in id_set)
            )
        ]
        return before - len(self.state["notifications"])

    def issue_api_key(
        self,
        name: str,
        user_id: str,
        scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        api_key = {
            "id": self._next_id("apikey"),
            "name": name,
            "user_id": user_id,
            "scopes": scopes or ["market:read"],
            "key": generate_access_key(),
            "created_at": utc_now(),
        }
        self.state["apiKeys"].append(api_key)
        return deepcopy(api_key)

    def delete_api_key(self, user_id: str, key_id: str) -> int:
        before = len(self.state["apiKeys"])
        self.state["apiKeys"] = [
            api_key
            for api_key in self.state["apiKeys"]
            if not (api_key.get("user_id") == user_id and api_key.get("id") == key_id)
        ]
        return before - len(self.state["apiKeys"])

    def _find_session_by_token_hash(self, token_hash: str) -> dict[str, Any] | None:
        for session in self.state["sessions"]:
            if session.get("revoked_at") is not None:
                continue
            if self._session_token_hash(session) == token_hash:
                return session
        return None

    def create_session(
        self,
        user_id: str,
        token: str | None = None,
        *,
        trusted: bool = False,
        ttl_seconds: int | None = None,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict[str, Any]:
        user = self.get_user_by_id(user_id)
        raw_token = token or f"sess_{secrets.token_urlsafe(24)}"
        token_hash = hash_session_token(raw_token)
        effective_ttl = max(
            1,
            int(ttl_seconds if ttl_seconds is not None else self.session_ttl_seconds),
        )
        now_dt = datetime.now(UTC)
        created_at = _format_utc(now_dt)
        expires_at = _format_utc(now_dt + timedelta(seconds=effective_ttl))
        clean_ua = str(user_agent or "").strip()[:MAX_USER_AGENT_LENGTH]
        clean_ip = str(ip_address or "").strip()[:MAX_IP_ADDRESS_LENGTH]
        session = {
            "id": new_id("sess"),
            "token_hash": token_hash,
            "user_id": user_id,
            "trusted": bool(trusted),
            "session_version": int((user or {}).get("session_version") or 1),
            "device_label": parse_device_label(clean_ua),
            "user_agent": clean_ua,
            "ip_address": clean_ip,
            "created_at": created_at,
            "last_seen_at": created_at,
            "expires_at": expires_at,
            "revoked_at": None,
        }
        self.state["sessions"].append(session)
        return {**deepcopy(session), "token": raw_token, "max_age_seconds": effective_ttl}

    def get_session_by_token(self, token: str) -> dict[str, Any] | None:
        token_hash = hash_session_token(token)
        session = self._find_session_by_token_hash(token_hash)
        if not session:
            return None
        if self._is_session_expired(session):
            self.revoke_session(token)
            return None
        user = self.get_user_by_id(session["user_id"])
        if not user:
            return None
        expected_version = int(user.get("session_version") or 1)
        if int(session.get("session_version") or 1) != expected_version:
            self.revoke_session(token)
            return None
        return deepcopy(session)

    def get_user_by_session(self, token: str, *, read_only: bool = False) -> dict[str, Any] | None:
        token_hash = hash_session_token(token)
        session = self._find_session_by_token_hash(token_hash)
        if not session:
            return None
        if self._is_session_expired(session):
            if not read_only:
                self.revoke_session(token)
            return None
        user = self.get_user_by_id(session["user_id"])
        if not user:
            return None
        expected_version = int(user.get("session_version") or 1)
        if int(session.get("session_version") or 1) != expected_version:
            if not read_only:
                self.revoke_session(token)
            return None
        if not read_only:
            session["last_seen_at"] = utc_now()
        return user

    def list_user_sessions(self, user_id: str) -> list[dict[str, Any]]:
        user = self.get_user_by_id(user_id)
        if not user:
            return []
        expected_version = int(user.get("session_version") or 1)
        now_dt = datetime.now(UTC)
        kept: list[dict[str, Any]] = []
        active: list[dict[str, Any]] = []
        for session in self.state["sessions"]:
            if session.get("user_id") != user_id:
                kept.append(session)
                continue
            if (
                self._is_session_expired(session, now_dt)
                or int(session.get("session_version") or 1) != expected_version
            ):
                token_hash = self._session_token_hash(session)
                if token_hash:
                    self.delete_github_authorization(token_hash)
                continue
            kept.append(session)
            active.append(deepcopy(session))
        self.state["sessions"] = kept
        active.sort(
            key=lambda item: (
                str(item.get("last_seen_at") or ""),
                str(item.get("created_at") or ""),
                str(item.get("id") or ""),
            ),
            reverse=True,
        )
        return active

    def revoke_session(self, token: str) -> bool:
        token_hash = hash_session_token(token)
        self.delete_github_authorization(token_hash)
        sessions = self.state["sessions"]
        index = next(
            (i for i, item in enumerate(sessions) if self._session_token_hash(item) == token_hash),
            -1,
        )
        if index == -1:
            return False
        sessions.pop(index)
        return True

    def revoke_user_session(self, user_id: str, session_id: str) -> dict[str, Any] | None:
        sessions = self.state["sessions"]
        index = next(
            (
                i
                for i, item in enumerate(sessions)
                if item.get("user_id") == user_id and item.get("id") == session_id
            ),
            -1,
        )
        if index == -1:
            return None
        removed = sessions.pop(index)
        token_hash = self._session_token_hash(removed)
        if token_hash:
            self.delete_github_authorization(token_hash)
        return deepcopy(removed)

    def revoke_other_user_sessions(self, user_id: str, keep_token: str) -> int:
        user = self.get_user_by_id(user_id)
        if not user:
            return 0
        expected_version = int(user.get("session_version") or 1)
        now_dt = datetime.now(UTC)
        keep_hash = hash_session_token(keep_token) if keep_token else ""
        kept: list[dict[str, Any]] = []
        removed = 0
        for session in self.state["sessions"]:
            token_hash = self._session_token_hash(session)
            if session.get("user_id") == user_id and token_hash != keep_hash:
                is_active = (
                    not self._is_session_expired(session, now_dt)
                    and int(session.get("session_version") or 1) == expected_version
                )
                if token_hash:
                    self.delete_github_authorization(token_hash)
                if is_active:
                    removed += 1
            else:
                kept.append(session)
        self.state["sessions"] = kept
        return removed

    def _revoke_sessions_for_user_locked(self, user_id: str) -> int:
        kept = []
        removed = 0
        for session in self.state["sessions"]:
            if session.get("user_id") == user_id:
                token_hash = self._session_token_hash(session)
                if token_hash:
                    self.delete_github_authorization(token_hash)
                removed += 1
            else:
                kept.append(session)
        self.state["sessions"] = kept
        getattr(self, "_github_authorization_references", {}).pop(user_id, None)
        return removed

    def revoke_all_user_sessions(self, user_id: str) -> int:
        user = self.get_user_by_id(user_id)
        if user:
            user["session_version"] = int(user.get("session_version") or 1) + 1
            user["updated_at"] = utc_now()
        return self._revoke_sessions_for_user_locked(user_id)

    def save_email_challenge(
        self, challenge_id: str, record: dict[str, Any], ttl_seconds: int
    ) -> None:
        challenges = self.state.setdefault("emailChallenges", {})
        challenges[challenge_id] = {
            **deepcopy(record),
            "expires_at_ts": time.time() + max(1, int(ttl_seconds)),
        }

    def get_email_challenge_salt(self, challenge_id: str) -> str | None:
        challenges = self.state.setdefault("emailChallenges", {})
        entry = challenges.get(challenge_id)
        if not entry:
            return None
        if float(entry.get("expires_at_ts") or 0) <= time.time():
            challenges.pop(challenge_id, None)
            return None
        return str(entry.get("salt") or "") or None

    def reserve_email_challenge(
        self,
        challenge_id: str,
        purpose: str,
        expected_digest: str,
        max_attempts: int,
    ) -> tuple[str, dict[str, Any] | None]:
        challenges = self.state.setdefault("emailChallenges", {})
        entry = challenges.get(challenge_id)
        if not entry:
            return ("not_found", None)
        if float(entry.get("expires_at_ts") or 0) <= time.time():
            challenges.pop(challenge_id, None)
            return ("expired", None)
        if str(entry.get("purpose") or "") != purpose:
            return ("wrong_purpose", None)
        if str(entry.get("state") or "") != "pending":
            return ("in_progress", None)
        attempts = int(entry.get("attempts") or 0)
        if attempts >= max_attempts:
            challenges.pop(challenge_id, None)
            return ("too_many_attempts", None)
        if not secrets.compare_digest(str(entry.get("code_digest") or ""), expected_digest):
            attempts += 1
            entry["attempts"] = attempts
            if attempts >= max_attempts:
                challenges.pop(challenge_id, None)
                return ("too_many_attempts", None)
            return ("invalid_code", None)
        entry["state"] = "in_progress"
        return ("ok", deepcopy(entry.get("payload") or {}))

    def release_email_challenge(self, challenge_id: str) -> None:
        entry = self.state.setdefault("emailChallenges", {}).get(challenge_id)
        if entry and entry.get("state") == "in_progress":
            entry["state"] = "pending"

    def delete_email_challenge(self, challenge_id: str) -> None:
        self.state.setdefault("emailChallenges", {}).pop(challenge_id, None)

    def get_rate_limit_count(self, key: str) -> int:
        limits = self.state.setdefault("rateLimits", {})
        entry = limits.get(key)
        now = time.time()
        if not entry or float(entry.get("expires_at_ts") or 0) <= now:
            limits.pop(key, None)
            return 0
        return int(entry.get("count") or 0)

    def increment_rate_limit(self, key: str, ttl_seconds: int) -> int:
        limits = self.state.setdefault("rateLimits", {})
        now = time.time()
        entry = limits.get(key)
        if not entry or float(entry.get("expires_at_ts") or 0) <= now:
            entry = {"count": 0, "expires_at_ts": now + max(1, int(ttl_seconds))}
            limits[key] = entry
        entry["count"] = int(entry.get("count") or 0) + 1
        return int(entry["count"])

    def reserve_rate_limit(self, key: str, limit: int, ttl_seconds: int) -> bool:
        if self.get_rate_limit_count(key) >= int(limit):
            return False
        self.increment_rate_limit(key, ttl_seconds)
        return True

    def decrement_rate_limit(self, key: str) -> None:
        limits = self.state.setdefault("rateLimits", {})
        entry = limits.get(key)
        if entry:
            entry["count"] = max(0, int(entry.get("count") or 0) - 1)

    def check_and_set_cooldown(self, key: str, ttl_seconds: int) -> int:
        cooldowns = self.state.setdefault("cooldowns", {})
        now = time.time()
        expires_at = float(cooldowns.get(key) or 0)
        if expires_at > now:
            return max(1, int(expires_at - now + 0.999))
        cooldowns[key] = now + max(1, int(ttl_seconds))
        return 0

    def clear_cooldown(self, key: str) -> None:
        self.state.setdefault("cooldowns", {}).pop(key, None)

    def set_github_authorization(self, reference: str, ciphertext: str, ttl_seconds: int) -> None:
        credentials = getattr(self, "_github_authorizations", {})
        credentials[reference] = (ciphertext, time.time() + ttl_seconds)
        self._github_authorizations = credentials

    def get_github_authorization(self, reference: str) -> str | None:
        value = getattr(self, "_github_authorizations", {}).get(reference)
        if value and value[1] > time.time():
            return value[0]
        self.delete_github_authorization(reference)
        return None

    def delete_github_authorization(self, reference: str) -> None:
        getattr(self, "_github_authorizations", {}).pop(reference, None)

    def set_latest_github_authorization(
        self, user_id: str, reference: str, ttl_seconds: int
    ) -> None:
        references = getattr(self, "_github_authorization_references", {})
        references[user_id] = (reference, time.time() + ttl_seconds)
        self._github_authorization_references = references

    def get_latest_github_authorization(self, user_id: str) -> str | None:
        value = getattr(self, "_github_authorization_references", {}).get(user_id)
        return value[0] if value and value[1] > time.time() else None

    def list_comments(self, plugin_id: str) -> list[dict[str, Any]]:
        comments = []
        for comment in self.state["comments"]:
            if comment["plugin_id"] != plugin_id or comment.get("deleted"):
                continue
            user = self.get_user_by_id(comment["user_id"]) or {}
            comments.append(self._comment_with_user(comment, user))
        return comments

    def has_plugin_like(self, plugin_id: str, user_id: str) -> bool:
        return self._has_like("pluginLikes", plugin_id, user_id)

    def list_liked_comment_ids(self, plugin_id: str, user_id: str) -> list[str]:
        comment_ids = {
            comment["id"]
            for comment in self.state["comments"]
            if comment["plugin_id"] == plugin_id and not comment.get("deleted")
        }
        return [
            like["comment_id"]
            for like in self.state["commentLikes"]
            if like["user_id"] == user_id and like["comment_id"] in comment_ids
        ]

    def _next_id(self, prefix: str) -> str:
        next_id = f"{prefix}_{self.state['nextNumericId']}"
        self.state["nextNumericId"] += 1
        return next_id

    def _drop_user_plugin_grants_locked(self, user_id: str) -> None:
        removed = {
            grant_id
            for grant_id, grant in self.state["pluginManagementGrants"].items()
            if user_id in {grant.get("owner_user_id"), grant.get("grantee_user_id")}
        }
        for grant_id in removed:
            self.state["pluginManagementGrants"].pop(grant_id, None)
            self.state["pluginManagementGrantPlugins"].pop(grant_id, None)

    def _find(self, collection: str, key: str, value: str) -> dict[str, Any] | None:
        return next((item for item in self.state[collection] if item.get(key) == value), None)

    def _has_like(self, collection: str, target_id: str, user_id: str) -> bool:
        target_key = "plugin_id" if collection == "pluginLikes" else "comment_id"
        return any(
            like[target_key] == target_id and like["user_id"] == user_id
            for like in self.state[collection]
        )

    def _merge_likes(
        self,
        collection: str,
        target_key: str,
        from_user_id: str,
        to_user_id: str,
    ) -> None:
        existing = {
            like[target_key] for like in self.state[collection] if like["user_id"] == to_user_id
        }
        merged = []
        for like in self.state[collection]:
            if like["user_id"] != from_user_id:
                merged.append(like)
            elif like[target_key] not in existing:
                merged.append({**like, "user_id": to_user_id})
                existing.add(like[target_key])
        self.state[collection] = merged

    def _refresh_like_counts(self) -> None:
        plugin_like_counts: dict[str, int] = {}
        for like in self.state["pluginLikes"]:
            plugin_like_counts[like["plugin_id"]] = plugin_like_counts.get(like["plugin_id"], 0) + 1
        for plugin in self.state["plugins"]:
            plugin["likes"] = plugin_like_counts.get(plugin["id"], 0)

        comment_like_counts: dict[str, int] = {}
        for like in self.state["commentLikes"]:
            comment_like_counts[like["comment_id"]] = (
                comment_like_counts.get(like["comment_id"], 0) + 1
            )
        for comment in self.state["comments"]:
            comment["likes"] = comment_like_counts.get(comment["id"], 0)

    def _upsert_plugin(self, plugin: dict[str, Any]) -> None:
        existing = self.get_plugin(plugin["id"])
        if existing:
            existing.update(plugin)
            return
        self.state["plugins"].append(plugin)

    def _comment_with_user(self, comment: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
        return {
            **deepcopy(comment),
            "likes": int(comment.get("likes") or 0),
            "public_username": user.get("public_username")
            or user.get("github_login")
            or user.get("internal_username")
            or "",
            "github_login": user.get("github_login") or "",
            "github_name": user.get("github_name")
            or user.get("public_username")
            or user.get("internal_username")
            or "",
            "avatar_url": str(
                user.get("uploaded_avatar_url") or user.get("avatar_url") or ""
            ).strip(),
            "role": normalize_role(user.get("role")).value,
        }


def _parse_utc_timestamp(value: Any) -> datetime | None:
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


def _pg_timestamp(value: Any, *, error_message: str = "Invalid timestamp") -> datetime | None:
    """Convert an optional ISO timestamp or datetime into a UTC datetime for asyncpg."""
    if value in {None, ""}:
        return None
    parsed = _parse_utc_timestamp(value)
    if parsed is None:
        raise ValueError(error_message)
    return parsed


def _oauth_timestamp(value: Any) -> datetime | None:
    """Convert an optional OAuth timestamp for asyncpg."""
    return _pg_timestamp(value, error_message="Invalid OAuth timestamp")


class LocalFileMarketStore(InMemoryMarketStore):
    """Single-process store persisting market state and sessions in one atomic JSON file."""

    def __init__(
        self,
        data_path: str | Path,
        session_ttl_seconds: int = 60 * 60 * 24 * 7,
        seed: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(seed=seed, session_ttl_seconds=session_ttl_seconds)
        self.data_path = Path(data_path)
        self._write_depth = 0
        self._session_persisted_at: dict[str, float] = {}

    def connect(self) -> None:
        with self._lock:
            self.data_path.parent.mkdir(parents=True, exist_ok=True)
            loaded = False
            migrated = False
            if self.data_path.exists():
                raw = self.data_path.read_text(encoding="utf-8").strip()
                if raw:
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError("Local market data file must contain a JSON object")
                    migrated = self._load_state_locked(data)
                    loaded = True
            pruned = self._prune_expired_sessions_locked()
            if not loaded or pruned or migrated:
                self._save_locked()

    def close(self) -> None:
        with self._lock:
            self._save_locked()

    def persist_object_storage(self) -> None:
        with self._lock:
            self._save_locked()

    def _set_plugin_reports(self, reports: list[dict[str, Any]]) -> None:
        previous = self.state["pluginReports"]
        super()._set_plugin_reports(reports)
        try:
            self._save_locked()
        except Exception:
            self.state["pluginReports"] = previous
            raise

    def get_first_internal_core_admin(self) -> dict[str, Any] | None:
        with self._lock:
            for user in self.state["users"]:
                if (
                    user.get("role") == Role.CORE_ADMIN.value
                    and user.get("internal_username")
                    and user.get("password_hash")
                ):
                    return deepcopy(user)
            return None

    def _load_state_locked(self, data: dict[str, Any]) -> bool:
        raw_sessions = list(data.get("sessions", []))
        migrated_sessions = any(
            isinstance(session, dict)
            and (
                "token" in session
                or not session.get("token_hash")
                or not session.get("expires_at")
                or not session.get("id")
            )
            for session in raw_sessions
        )
        self.state = {
            "users": [self._normalize_user(user) for user in data.get("users", [])],
            "plugins": [self._normalize_plugin(plugin) for plugin in data.get("plugins", [])],
            "pluginReports": list(data.get("pluginReports", [])),
            "submissions": list(data.get("submissions", [])),
            "zipQuarantineCleanup": list(data.get("zipQuarantineCleanup", [])),
            "comments": list(data.get("comments", [])),
            "pluginLikes": list(data.get("pluginLikes", [])),
            "pluginDailyViews": deepcopy(data.get("pluginDailyViews", {})),
            "pluginViewVisitors": deepcopy(data.get("pluginViewVisitors", {})),
            "commentLikes": list(data.get("commentLikes", [])),
            "announcements": list(data.get("announcements", [])),
            "notifications": list(data.get("notifications", [])),
            "apiKeys": list(data.get("apiKeys", [])),
            "oauthIdentities": list(data.get("oauthIdentities", [])),
            "oauthCredentials": dict(data.get("oauthCredentials", {})),
            "gitBindings": [{"installation_id": "", **row} for row in data.get("gitBindings", [])],
            "githubAppInstallations": dict(data.get("githubAppInstallations", {})),
            "githubAppRepos": dict(data.get("githubAppRepos", {})),
            "githubAppDeliveries": dict(data.get("githubAppDeliveries", {})),
            "pluginManagementGrants": dict(data.get("pluginManagementGrants", {})),
            "pluginManagementGrantPlugins": {
                str(key): list(value)
                for key, value in data.get("pluginManagementGrantPlugins", {}).items()
            },
            "emailChallenges": dict(data.get("emailChallenges", {})),
            "rateLimits": dict(data.get("rateLimits", {})),
            "cooldowns": dict(data.get("cooldowns", {})),
            "options": {
                str(key): str(value) for key, value in dict(data.get("options", {})).items()
            },
            "objectStorage": deepcopy(data.get("objectStorage", {})),
            "sessions": [self._normalize_session_record(session) for session in raw_sessions],
            "nextNumericId": max(1, int(data.get("nextNumericId") or 1)),
        }
        self._backfill_seeded_identities()
        return migrated_sessions

    def _prune_expired_sessions_locked(self) -> bool:
        now_dt = datetime.now(UTC)
        kept = []
        pruned = False
        for session in self.state["sessions"]:
            if self._is_session_expired(session, now_dt):
                pruned = True
                token_hash = self._session_token_hash(session)
                if token_hash:
                    self._session_persisted_at.pop(token_hash, None)
                    self.delete_github_authorization(token_hash)
                continue
            kept.append(session)
        if pruned:
            self.state["sessions"] = kept
        return pruned

    def _save_locked(self) -> None:
        self.data_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(serialize_value(self.state), ensure_ascii=False, indent=2) + "\n"
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.data_path.parent,
                prefix=f".{self.data_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = handle.name
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.data_path)
            tmp_path = None
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)

    @contextmanager
    def _persist(self) -> Iterator[None]:
        with self._lock:
            self._write_depth += 1
            succeeded = False
            try:
                yield
                succeeded = True
            finally:
                self._write_depth -= 1
                if succeeded and self._write_depth == 0:
                    self._save_locked()

    def upsert_github_user(self, profile: dict[str, Any]) -> dict[str, Any]:
        with self._persist():
            return super().upsert_github_user(profile)

    def create_internal_admin(self, username: str, password_hash: str) -> dict[str, Any]:
        with self._persist():
            return super().create_internal_admin(username, password_hash)

    def create_internal_user(
        self,
        username: str,
        password_hash: str,
        role: str = Role.USER.value,
        email: str = "",
    ) -> dict[str, Any]:
        with self._persist():
            return super().create_internal_user(username, password_hash, role, email=email)

    def create_email_user(
        self,
        *,
        username: str,
        email: str,
        password_hash: str,
        email_verified_at: str | None = None,
        role: str = Role.USER.value,
    ) -> dict[str, Any]:
        with self._persist():
            return super().create_email_user(
                username=username,
                email=email,
                password_hash=password_hash,
                email_verified_at=email_verified_at,
                role=role,
            )

    def set_user_password(
        self,
        user_id: str,
        password_hash: str,
        *,
        bump_session_version: bool = True,
        verify_email_at: str | None = None,
        email: str | None = None,
        expected_email: str | None = None,
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().set_user_password(
                user_id,
                password_hash,
                bump_session_version=bump_session_version,
                verify_email_at=verify_email_at,
                email=email,
                expected_email=expected_email,
            )

    def update_user_email(
        self,
        user_id: str,
        new_email: str,
        *,
        email_verified_at: str | None,
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().update_user_email(
                user_id, new_email, email_verified_at=email_verified_at
            )

    def upsert_oauth_identity(
        self,
        user_id: str,
        *,
        provider: str,
        instance_url: str,
        provider_user_id: str,
        provider_login: str,
        provider_email: str = "",
        avatar_url: str = "",
        scopes: str = "",
        credential_ref: str = "",
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        with self._persist():
            return super().upsert_oauth_identity(
                user_id,
                provider=provider,
                instance_url=instance_url,
                provider_user_id=provider_user_id,
                provider_login=provider_login,
                provider_email=provider_email,
                avatar_url=avatar_url,
                scopes=scopes,
                credential_ref=credential_ref,
                expires_at=expires_at,
            )

    def revoke_oauth_identity(self, user_id: str, identity_id: str) -> dict[str, Any] | None:
        with self._persist():
            return super().revoke_oauth_identity(user_id, identity_id)

    def create_oauth_user(
        self,
        *,
        provider: str,
        provider_login: str,
        display_name: str = "",
        avatar_url: str = "",
    ) -> dict[str, Any]:
        with self._persist():
            return super().create_oauth_user(
                provider=provider,
                provider_login=provider_login,
                display_name=display_name,
                avatar_url=avatar_url,
            )

    def update_oauth_identity_rotation(
        self,
        identity_id: str,
        *,
        credential_ref: str = "",
        expires_at: str | None = None,
        rotation_status: str = "",
        token_refreshed_at: str | None = None,
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().update_oauth_identity_rotation(
                identity_id,
                credential_ref=credential_ref,
                expires_at=expires_at,
                rotation_status=rotation_status,
                token_refreshed_at=token_refreshed_at,
            )

    def upsert_oauth_credential(
        self,
        credential_ref: str,
        *,
        user_id: str,
        provider: str,
        ciphertext: str,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        with self._persist():
            return super().upsert_oauth_credential(
                credential_ref,
                user_id=user_id,
                provider=provider,
                ciphertext=ciphertext,
                expires_at=expires_at,
            )

    def get_oauth_credential(self, credential_ref: str) -> dict[str, Any] | None:
        with self._lock:
            return super().get_oauth_credential(credential_ref)

    def list_oauth_credentials_by_user(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return super().list_oauth_credentials_by_user(user_id)

    def delete_oauth_credential(self, credential_ref: str) -> bool:
        with self._persist():
            return super().delete_oauth_credential(credential_ref)

    def invalidate_oauth_credential(
        self,
        identity_id: str,
        credential_ref: str,
        *,
        expected_ciphertext: str,
        rotation_status: str = "reauth_required",
    ) -> bool:
        with self._persist():
            return super().invalidate_oauth_credential(
                identity_id,
                credential_ref,
                expected_ciphertext=expected_ciphertext,
                rotation_status=rotation_status,
            )

    @contextmanager
    def _github_app_write(self) -> Iterator[None]:
        keys = (
            "githubAppInstallations",
            "githubAppRepos",
            "githubAppDeliveries",
            "gitBindings",
            "nextNumericId",
        )
        with self._lock:
            previous = {key: deepcopy(self.state[key]) for key in keys}
            try:
                with self._persist():
                    yield
            except Exception:
                self.state.update(previous)
                raise

    def get_active_git_repository_binding(self, normalized_repo: str) -> dict[str, Any] | None:
        with self._lock:
            return super().get_active_git_repository_binding(normalized_repo)

    def list_git_repository_bindings(self, include_revoked: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            return super().list_git_repository_bindings(include_revoked=include_revoked)

    def revoke_git_repository_binding(
        self,
        binding_id: str,
        *,
        revoked_by: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().revoke_git_repository_binding(
                binding_id, revoked_by=revoked_by, reason=reason
            )

    def transfer_git_repository_binding(
        self,
        binding_id: str,
        *,
        target_user_id: str,
        actor_user_id: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().transfer_git_repository_binding(
                binding_id,
                target_user_id=target_user_id,
                actor_user_id=actor_user_id,
                reason=reason,
            )

    @contextmanager
    def _plugin_grant_write(self) -> Iterator[None]:
        keys = ("pluginManagementGrants", "pluginManagementGrantPlugins")
        with self._lock:
            previous = {key: deepcopy(self.state[key]) for key in keys}
            try:
                with self._persist():
                    yield
            except Exception:
                self.state.update(previous)
                raise

    def create_plugin_management_grant(
        self,
        owner_user_id: str,
        grantee_user_id: str,
        scope: str,
        plugin_ids: list[str] | None,
        note: str = "",
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        with self._plugin_grant_write():
            return super().create_plugin_management_grant(
                owner_user_id, grantee_user_id, scope, plugin_ids, note, expires_at
            )

    @contextmanager
    def _plugin_grant_read(self) -> Iterator[None]:
        key = "pluginManagementGrants"
        with self._lock:
            previous = deepcopy(self.state[key])
            try:
                yield
                if self.state[key] != previous:
                    self._save_locked()
            except Exception:
                self.state[key] = previous
                raise

    def get_plugin_management_grant(self, grant_id: str) -> dict[str, Any] | None:
        with self._plugin_grant_read():
            return super().get_plugin_management_grant(grant_id)

    def list_plugin_management_grants(self, user_id: str) -> dict[str, list[dict[str, Any]]]:
        with self._plugin_grant_read():
            return super().list_plugin_management_grants(user_id)

    def update_plugin_management_grant(
        self,
        grant_id: str,
        owner_user_id: str,
        *,
        scope: str,
        plugin_ids: list[str] | None,
    ) -> dict[str, Any]:
        with self._plugin_grant_write():
            return super().update_plugin_management_grant(
                grant_id, owner_user_id, scope=scope, plugin_ids=plugin_ids
            )

    def accept_plugin_management_grant(self, grant_id: str, grantee_user_id: str) -> dict[str, Any]:
        with self._plugin_grant_write():
            return super().accept_plugin_management_grant(grant_id, grantee_user_id)

    def decline_plugin_management_grant(
        self, grant_id: str, grantee_user_id: str
    ) -> dict[str, Any]:
        with self._plugin_grant_write():
            return super().decline_plugin_management_grant(grant_id, grantee_user_id)

    def revoke_plugin_management_grant(
        self, grant_id: str, actor_user_id: str, *, allow_admin: bool = False
    ) -> dict[str, Any]:
        with self._plugin_grant_write():
            return super().revoke_plugin_management_grant(
                grant_id, actor_user_id, allow_admin=allow_admin
            )

    def leave_plugin_management_grant(self, grant_id: str, grantee_user_id: str) -> dict[str, Any]:
        with self._plugin_grant_write():
            return super().leave_plugin_management_grant(grant_id, grantee_user_id)

    def upsert_options(self, values: dict[str, str]) -> dict[str, str]:
        with self._persist():
            return super().upsert_options(values)

    def delete_plugin(self, plugin_id: str) -> bool:
        with self._persist():
            return super().delete_plugin(plugin_id)

    @contextmanager
    def _plugin_write(self) -> Iterator[None]:
        with self._persist():
            yield

    def submit_plugin(
        self, user: dict[str, Any], payload: dict[str, Any], *, submitted_by: str = ""
    ) -> dict[str, Any]:
        with self._persist():
            return super().submit_plugin(user, payload, submitted_by=submitted_by)

    def register_plugin(self, user: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        with self._persist():
            return super().register_plugin(user, payload)

    def update_plugin_status(
        self,
        plugin_id: str,
        status: str,
        by_user_id: str | None,
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().update_plugin_status(plugin_id, status, by_user_id)

    def unlist_plugin(
        self,
        plugin_id: str,
        by_user_id: str,
        reason: str,
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().unlist_plugin(plugin_id, by_user_id, reason)

    def request_plugin_listing(
        self,
        plugin_id: str,
        user_id: str,
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().request_plugin_listing(plugin_id, user_id)

    def update_plugin_metadata(
        self,
        plugin_id: str,
        patch: dict[str, Any],
        *,
        cdn_observation: CdnObservation | None = None,
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().update_plugin_metadata(plugin_id, patch, cdn_observation=cdn_observation)

    def add_comment(
        self,
        plugin_id: str,
        user_id: str,
        body: str,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        with self._persist():
            return super().add_comment(plugin_id, user_id, body, parent_id)

    def like_plugin(self, plugin_id: str, user_id: str) -> dict[str, Any] | None:
        with self._persist():
            return super().like_plugin(plugin_id, user_id)

    def unlike_plugin(self, plugin_id: str, user_id: str) -> dict[str, Any] | None:
        with self._persist():
            return super().unlike_plugin(plugin_id, user_id)

    def record_plugin_view(
        self,
        plugin_id: str,
        visitor_hash: str,
        view_date: date | None = None,
    ) -> bool:
        with self._lock:
            recorded = super().record_plugin_view(plugin_id, visitor_hash, view_date=view_date)
            if recorded and self._write_depth == 0:
                self._save_locked()
            return recorded

    def prune_plugin_view_visitors(self, retain_days: int = VIEW_VISITOR_RETENTION_DAYS) -> int:
        with self._lock:
            removed = super().prune_plugin_view_visitors(retain_days=retain_days)
            if removed and self._write_depth == 0:
                self._save_locked()
            return removed

    def like_comment(self, comment_id: str, user_id: str) -> dict[str, Any] | None:
        with self._persist():
            return super().like_comment(comment_id, user_id)

    def unlike_comment(self, comment_id: str, user_id: str) -> dict[str, Any] | None:
        with self._persist():
            return super().unlike_comment(comment_id, user_id)

    def delete_comment(self, comment_id: str, by_user_id: str) -> dict[str, Any] | None:
        with self._persist():
            return super().delete_comment(comment_id, by_user_id)

    def mute_user(
        self,
        user_id: str,
        muted_until: str,
        by_user_id: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().mute_user(user_id, muted_until, by_user_id, reason)

    def unmute_user(self, user_id: str) -> dict[str, Any] | None:
        with self._persist():
            return super().unmute_user(user_id)

    def update_user_role(self, user_id: str, role: str) -> dict[str, Any] | None:
        with self._persist():
            return super().update_user_role(user_id, role)

    def delete_user(self, user_id: str, replacement_user_id: str) -> dict[str, Any] | None:
        with self._persist():
            return super().delete_user(user_id, replacement_user_id)

    def update_user_profile(
        self,
        user_id: str,
        profile: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().update_user_profile(user_id, profile)

    def set_user_uploaded_avatar(self, user_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._persist():
            return super().set_user_uploaded_avatar(user_id, **fields)

    def clear_user_uploaded_avatar(
        self, user_id: str, *, expected_object_id: str
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().clear_user_uploaded_avatar(
                user_id, expected_object_id=expected_object_id
            )

    def merge_user_into_user(self, from_user_id: str, to_user_id: str) -> dict[str, Any] | None:
        with self._persist():
            return super().merge_user_into_user(from_user_id, to_user_id)

    def publish_announcement(
        self,
        title: str,
        body: str,
        author_user_id: str,
    ) -> dict[str, Any]:
        with self._persist():
            return super().publish_announcement(title, body, author_user_id)

    def update_announcement(
        self,
        announcement_id: str | int,
        *,
        title: str | None = None,
        body: str | None = None,
        expected_updated_at: str | None = None,
    ) -> dict[str, Any] | None:
        with self._persist():
            return super().update_announcement(
                announcement_id,
                title=title,
                body=body,
                expected_updated_at=expected_updated_at,
            )

    def delete_announcement(self, announcement_id: str | int) -> bool:
        with self._persist():
            return super().delete_announcement(announcement_id)

    def create_notification(
        self,
        user_id: str,
        title: str,
        body: str,
        notification_type: str = "system",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._persist():
            return super().create_notification(user_id, title, body, notification_type, metadata)

    def create_notification_once(
        self,
        user_id: str,
        title: str,
        body: str,
        notification_type: str,
        metadata: dict[str, Any],
        dedupe_key: str,
    ) -> dict[str, Any]:
        with self._persist():
            return super().create_notification_once(
                user_id,
                title,
                body,
                notification_type,
                metadata,
                dedupe_key,
            )

    def mark_notifications_read(self, user_id: str) -> int:
        with self._persist():
            return super().mark_notifications_read(user_id)

    def delete_notifications(
        self,
        user_id: str,
        notification_ids: list[str] | None = None,
    ) -> int:
        with self._persist():
            return super().delete_notifications(user_id, notification_ids)

    def issue_api_key(
        self,
        name: str,
        user_id: str,
        scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._persist():
            return super().issue_api_key(name, user_id, scopes)

    def delete_api_key(self, user_id: str, key_id: str) -> int:
        with self._persist():
            return super().delete_api_key(user_id, key_id)

    def create_session(
        self,
        user_id: str,
        token: str | None = None,
        *,
        trusted: bool = False,
        ttl_seconds: int | None = None,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict[str, Any]:
        with self._persist():
            session = super().create_session(
                user_id,
                token,
                trusted=trusted,
                ttl_seconds=ttl_seconds,
                user_agent=user_agent,
                ip_address=ip_address,
            )
            self._session_persisted_at[session["token_hash"]] = time.monotonic()
            return session

    def get_session_by_token(self, token: str) -> dict[str, Any] | None:
        with self._lock:
            return super().get_session_by_token(token)

    def get_user_by_session(self, token: str, *, read_only: bool = False) -> dict[str, Any] | None:
        with self._lock:
            if read_only:
                return super().get_user_by_session(token, read_only=True)
            token_hash = hash_session_token(token)
            session = self._find_session_by_token_hash(token_hash)
            if not session:
                return None
            if self._is_session_expired(session):
                self.revoke_session(token)
                return None
            user = self.get_user_by_id(session["user_id"])
            if not user:
                return None
            expected_version = int(user.get("session_version") or 1)
            if int(session.get("session_version") or 1) != expected_version:
                self.revoke_session(token)
                return None
            session["last_seen_at"] = utc_now()
            now_mono = time.monotonic()
            if now_mono - self._session_persisted_at.get(token_hash, 0.0) >= 60.0:
                self._session_persisted_at[token_hash] = now_mono
                self._save_locked()
            return deepcopy(user)

    def list_user_sessions(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            before = len(self.state["sessions"])
            active = super().list_user_sessions(user_id)
            if len(self.state["sessions"]) != before:
                self._save_locked()
            return active

    def revoke_session(self, token: str) -> bool:
        with self._persist():
            self._session_persisted_at.pop(hash_session_token(token), None)
            return super().revoke_session(token)

    def revoke_user_session(self, user_id: str, session_id: str) -> dict[str, Any] | None:
        with self._persist():
            removed = super().revoke_user_session(user_id, session_id)
            if removed:
                self._session_persisted_at.pop(self._session_token_hash(removed), None)
            return removed

    def revoke_other_user_sessions(self, user_id: str, keep_token: str) -> int:
        with self._persist():
            keep_hash = hash_session_token(keep_token) if keep_token else ""
            for session in list(self.state["sessions"]):
                token_hash = self._session_token_hash(session)
                if session.get("user_id") == user_id and token_hash != keep_hash:
                    self._session_persisted_at.pop(token_hash, None)
            return super().revoke_other_user_sessions(user_id, keep_token)

    def revoke_all_user_sessions(self, user_id: str) -> int:
        with self._persist():
            for session in list(self.state["sessions"]):
                if session.get("user_id") == user_id:
                    self._session_persisted_at.pop(self._session_token_hash(session), None)
            return super().revoke_all_user_sessions(user_id)

    def save_email_challenge(
        self, challenge_id: str, record: dict[str, Any], ttl_seconds: int
    ) -> None:
        with self._persist():
            super().save_email_challenge(challenge_id, record, ttl_seconds)

    def get_email_challenge_salt(self, challenge_id: str) -> str | None:
        with self._lock:
            return super().get_email_challenge_salt(challenge_id)

    def reserve_email_challenge(
        self,
        challenge_id: str,
        purpose: str,
        expected_digest: str,
        max_attempts: int,
    ) -> tuple[str, dict[str, Any] | None]:
        with self._persist():
            return super().reserve_email_challenge(
                challenge_id, purpose, expected_digest, max_attempts
            )

    def release_email_challenge(self, challenge_id: str) -> None:
        with self._persist():
            super().release_email_challenge(challenge_id)

    def delete_email_challenge(self, challenge_id: str) -> None:
        with self._persist():
            super().delete_email_challenge(challenge_id)

    def get_rate_limit_count(self, key: str) -> int:
        with self._lock:
            return super().get_rate_limit_count(key)

    def increment_rate_limit(self, key: str, ttl_seconds: int) -> int:
        with self._persist():
            return super().increment_rate_limit(key, ttl_seconds)

    def reserve_rate_limit(self, key: str, limit: int, ttl_seconds: int) -> bool:
        with self._persist():
            return super().reserve_rate_limit(key, limit, ttl_seconds)

    def decrement_rate_limit(self, key: str) -> None:
        with self._persist():
            super().decrement_rate_limit(key)

    def check_and_set_cooldown(self, key: str, ttl_seconds: int) -> int:
        with self._persist():
            return super().check_and_set_cooldown(key, ttl_seconds)

    def clear_cooldown(self, key: str) -> None:
        with self._persist():
            super().clear_cooldown(key)


PLUGIN_COLUMN_KEYS = {
    "name",
    "display_name",
    "desc",
    "author",
    "repo",
    "hosting_mode",
    "repo_provider",
    "repo_external_id",
    "normalized_repo",
    "tags",
    "social_link",
    "owner_user_id",
    "owner_github_login",
    "owner_username",
    "status",
    "stars",
    "likes",
    "comments_count",
    "download_count",
    "moderated_by",
    "repo_version",
    "current_artifact_id",
    "category",
    "category_source",
    "suggested_category",
    "category_confidence",
    "category_reason",
}


def plugin_metadata_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in payload.items()
        if key not in PLUGIN_COLUMN_KEYS
        and key not in {"id", "created_at", "updated_at", "version_updated_at"}
        and value is not None
    }


def submission_payload_from_plugin(plugin: dict[str, Any]) -> dict[str, Any]:
    payload = {
        key: deepcopy(plugin[key])
        for key in (
            "name",
            "display_name",
            "desc",
            "author",
            "repo",
            "tags",
            "social_link",
            "category",
        )
        if key in plugin and plugin[key] is not None
    }
    return payload


SCHEMA_COMPATIBILITY_SQL = """
ALTER TABLE IF EXISTS market_notifications
    ADD COLUMN IF NOT EXISTS dedupe_key text;
ALTER TABLE IF EXISTS market_plugins
    ADD COLUMN IF NOT EXISTS hosting_mode text NOT NULL DEFAULT 'git' CHECK (hosting_mode IN ('git', 'zip'));
ALTER TABLE IF EXISTS market_submissions
    ADD COLUMN IF NOT EXISTS idempotency_key text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS request_digest text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS reservation_token text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz,
    ADD COLUMN IF NOT EXISTS result_json jsonb;
"""


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS market_users (
    id text PRIMARY KEY,
    github_id text UNIQUE,
    github_login text NOT NULL DEFAULT '',
    internal_username text NOT NULL DEFAULT '',
    password_hash text NOT NULL DEFAULT '',
    auth_source text NOT NULL DEFAULT 'github' CHECK (auth_source IN ('github', 'internal')),
    github_name text NOT NULL DEFAULT '',
    bio text NOT NULL DEFAULT '' CHECK (char_length(bio) <= 500),
    github_email text NOT NULL DEFAULT '',
    avatar_url text NOT NULL DEFAULT '',
    github_token text NOT NULL DEFAULT '',
    github_refresh_interval_seconds integer NOT NULL DEFAULT 3600,
    notification_email text NOT NULL DEFAULT '',
    notify_plugin_review boolean NOT NULL DEFAULT true,
    notify_comments boolean NOT NULL DEFAULT true,
    notify_replies boolean NOT NULL DEFAULT true,
    notify_likes boolean NOT NULL DEFAULT true,
    notify_unlist boolean NOT NULL DEFAULT true,
    email_notify_plugin_review boolean NOT NULL DEFAULT true,
    email_notify_pending_review boolean NOT NULL DEFAULT true,
    email_notify_comments boolean NOT NULL DEFAULT false,
    email_notify_replies boolean NOT NULL DEFAULT false,
    email_notify_likes boolean NOT NULL DEFAULT false,
    email_notify_unlist boolean NOT NULL DEFAULT true,
    uploaded_avatar_url text NOT NULL DEFAULT '',
    uploaded_avatar_profile_id text NOT NULL DEFAULT '',
    uploaded_avatar_object_id text NOT NULL DEFAULT '',
    uploaded_avatar_sha256 text NOT NULL DEFAULT '',
    uploaded_avatar_updated_at timestamptz,
    role text NOT NULL CHECK (role IN ('core_admin', 'admin', 'user')),
    muted_until timestamptz,
    muted_by text REFERENCES market_users(id) ON DELETE SET NULL,
    muted_reason text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS market_users_github_login_lower_idx
    ON market_users (lower(github_login)) WHERE github_login <> '';
CREATE UNIQUE INDEX IF NOT EXISTS market_users_internal_username_lower_idx
    ON market_users (lower(internal_username)) WHERE internal_username <> '';

CREATE TABLE IF NOT EXISTS market_plugins (
    id text PRIMARY KEY,
    name text NOT NULL,
    display_name text NOT NULL,
    desc_text text NOT NULL,
    author text NOT NULL,
    repo text NOT NULL,
    hosting_mode text NOT NULL DEFAULT 'git' CHECK (hosting_mode IN ('git', 'zip')),
    tags jsonb NOT NULL DEFAULT '[]'::jsonb,
    social_link text NOT NULL DEFAULT '',
    owner_user_id text NOT NULL REFERENCES market_users(id) ON DELETE RESTRICT,
    owner_github_login text NOT NULL,
    status text NOT NULL CHECK (status IN ('pending', 'listed', 'unlisted')),
    stars integer NOT NULL DEFAULT 0 CHECK (stars >= 0),
    likes integer NOT NULL DEFAULT 0 CHECK (likes >= 0),
    comments_count integer NOT NULL DEFAULT 0 CHECK (comments_count >= 0),
    moderated_by text REFERENCES market_users(id) ON DELETE SET NULL,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    version_updated_at timestamptz NOT NULL DEFAULT now(),
    listed_at timestamptz
);
CREATE INDEX IF NOT EXISTS market_plugins_status_idx ON market_plugins(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS market_plugins_tags_gin_idx ON market_plugins USING GIN (tags);
CREATE UNIQUE INDEX IF NOT EXISTS market_plugins_git_repo_key
    ON market_plugins (repo) WHERE hosting_mode = 'git' AND btrim(repo) <> '';
CREATE INDEX IF NOT EXISTS idx_market_plugins_hosting_mode ON market_plugins (hosting_mode);

CREATE TABLE IF NOT EXISTS market_submissions (
    id text PRIMARY KEY,
    plugin_id text REFERENCES market_plugins(id) ON DELETE CASCADE,
    idempotency_key text NOT NULL DEFAULT '',
    request_digest text NOT NULL DEFAULT '',
    reservation_token text NOT NULL DEFAULT '',
    lease_expires_at timestamptz,
    result_json jsonb,
    CONSTRAINT market_submissions_plugin_required
        CHECK (plugin_id IS NOT NULL OR (status = 'processing' AND btrim(idempotency_key) <> '')),
    user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    payload jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS market_submissions_status_idx
    ON market_submissions(status, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS market_submissions_user_idempotency_key
    ON market_submissions (user_id, idempotency_key) WHERE btrim(idempotency_key) <> '';

CREATE TABLE IF NOT EXISTS zip_quarantine_cleanup (
    quarantine_key text PRIMARY KEY,
    purpose text NOT NULL DEFAULT 'quarantine' CHECK (purpose IN ('quarantine', 'published')),
    claimed_at timestamptz,
    claim_expires_at timestamptz,
    grace_until timestamptz NOT NULL DEFAULT now() + interval '15 minutes',
    queued_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS market_comments (
    id text PRIMARY KEY,
    plugin_id text NOT NULL REFERENCES market_plugins(id) ON DELETE CASCADE,
    user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    parent_id text REFERENCES market_comments(id) ON DELETE SET NULL,
    body text NOT NULL,
    likes integer NOT NULL DEFAULT 0 CHECK (likes >= 0),
    muted boolean NOT NULL DEFAULT false,
    deleted boolean NOT NULL DEFAULT false,
    deleted_by text REFERENCES market_users(id) ON DELETE SET NULL,
    deleted_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS market_comments_plugin_idx
    ON market_comments(plugin_id, created_at ASC) WHERE deleted = false;

CREATE TABLE IF NOT EXISTS market_plugin_likes (
    plugin_id text NOT NULL REFERENCES market_plugins(id) ON DELETE CASCADE,
    user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (plugin_id, user_id)
);
CREATE INDEX IF NOT EXISTS market_plugin_likes_user_idx
    ON market_plugin_likes(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS market_comment_likes (
    comment_id text NOT NULL REFERENCES market_comments(id) ON DELETE CASCADE,
    user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (comment_id, user_id)
);
CREATE INDEX IF NOT EXISTS market_comment_likes_user_idx
    ON market_comment_likes(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS market_announcements (
    id text PRIMARY KEY,
    title text NOT NULL,
    body text NOT NULL,
    author_user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS market_announcements_created_idx
    ON market_announcements(created_at DESC);

CREATE TABLE IF NOT EXISTS market_notifications (
    id text PRIMARY KEY,
    user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    type text NOT NULL DEFAULT 'system',
    title text NOT NULL,
    body text NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    dedupe_key text,
    read boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS market_notifications_user_idx
    ON market_notifications(user_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS market_notifications_dedupe_idx
    ON market_notifications(dedupe_key)
    WHERE dedupe_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS market_api_keys (
    id text PRIMARY KEY,
    name text NOT NULL,
    user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    scopes jsonb NOT NULL DEFAULT '["market:read"]'::jsonb,
    key text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS market_options (
    option_key text PRIMARY KEY,
    option_value text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS plugin_management_grants (
    id text PRIMARY KEY,
    owner_user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    grantee_user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    scope text NOT NULL CHECK (scope IN ('selected', 'all_future')),
    status text NOT NULL CHECK (status IN ('pending', 'active', 'declined', 'revoked', 'left', 'expired')),
    note text NOT NULL DEFAULT '',
    invited_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    accepted_at timestamptz,
    ended_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (owner_user_id <> grantee_user_id)
);
CREATE TABLE IF NOT EXISTS plugin_management_grant_plugins (
    grant_id text NOT NULL REFERENCES plugin_management_grants(id) ON DELETE CASCADE,
    plugin_id text NOT NULL REFERENCES market_plugins(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (grant_id, plugin_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_plugin_management_grants_live
    ON plugin_management_grants (owner_user_id, grantee_user_id)
    WHERE status IN ('pending', 'active');
CREATE INDEX IF NOT EXISTS idx_plugin_management_grants_owner
    ON plugin_management_grants (owner_user_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_plugin_management_grants_grantee
    ON plugin_management_grants (grantee_user_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_plugin_management_grant_plugins_plugin
    ON plugin_management_grant_plugins (plugin_id);
"""


class PgRedisMarketStore(PostgresGithubAppStore, PostgresPluginGrantStore, _StoreRecordNormalizer):
    """Production store backed by PostgreSQL for durable data and Redis for sessions."""

    def __init__(self, database_url: str, redis_url: str, session_ttl_seconds: int) -> None:
        self.session_ttl_seconds = max(1, int(session_ttl_seconds))
        self.database_url = database_url
        self.redis_url = redis_url
        self.pool: asyncpg.Pool | None = None
        self.redis: redis_asyncio.Redis | None = None

    async def _check_pg_retained_installations(
        self, connection: ConnectionLike, user_id: str
    ) -> None:
        if await connection.fetchval(
            "SELECT true FROM market_github_app_installations WHERE linked_user_id=$1 LIMIT 1",
            user_id,
        ):
            raise app_grants.conflict(
                "github_app_installation_retained", "不能删除留有 GitHub App 安装记录的账号"
            )

    async def _check_app_binding(
        self,
        connection: ConnectionLike,
        iid: str,
        user_id: str,
        key: str,
        external_id: str,
        owner_id: str,
    ) -> None:
        present = await connection.fetchval(
            "SELECT true FROM market_github_app_installations WHERE installation_id=$1 FOR UPDATE",
            iid,
        )
        if not present:
            app_grants.check_binding(None, external_id, owner_id)
        repo = await connection.fetchrow(
            ACTIVE_REPOS
            + " AND i.installation_id=$1 AND i.linked_user_id=$2 AND lower(r.normalized_repo)=$3",
            iid,
            user_id,
            key,
        )
        app_grants.check_binding(repo, external_id, owner_id)

    async def connect(self) -> None:
        self.pool = await asyncpg.create_pool(
            self.database_url,
            min_size=1,
            max_size=10,
            init=self._init_connection,
        )
        redis_client = redis_asyncio.from_url(self.redis_url, decode_responses=True)
        self.redis = redis_client
        await self._ensure_schema()
        await _redis_call(redis_client.ping)

    async def close(self) -> None:
        if self.redis:
            await self.redis.aclose()
        if self.pool:
            await self.pool.close()

    async def _init_connection(self, connection: ConnectionLike) -> None:
        for type_name in ("json", "jsonb"):
            await connection.set_type_codec(
                type_name,
                encoder=serialize_json,
                decoder=parse_json,
                schema="pg_catalog",
            )

    async def _ensure_schema(self) -> None:
        async with self._pool().acquire() as connection:
            # Existing installations need the column before SCHEMA_SQL recreates its index.
            await connection.execute(SCHEMA_COMPATIBILITY_SQL)
            await connection.execute(SCHEMA_SQL)
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS internal_username text "
                "NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS password_hash text "
                "NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS auth_source text "
                "NOT NULL DEFAULT 'github'"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS github_token text "
                "NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "github_refresh_interval_seconds integer NOT NULL DEFAULT 3600"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS github_email text "
                "NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS notification_email text "
                "NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "notify_plugin_review boolean NOT NULL DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "notify_comments boolean NOT NULL DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "notify_replies boolean NOT NULL DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "notify_likes boolean NOT NULL DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "notify_unlist boolean NOT NULL DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "email_notify_plugin_review boolean NOT NULL DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ALTER COLUMN email_notify_plugin_review SET DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "email_notify_pending_review boolean NOT NULL DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ALTER COLUMN email_notify_pending_review SET DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "email_notify_comments boolean NOT NULL DEFAULT false"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "email_notify_replies boolean NOT NULL DEFAULT false"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "email_notify_likes boolean NOT NULL DEFAULT false"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "email_notify_unlist boolean NOT NULL DEFAULT true"
            )
            await connection.execute(
                "ALTER TABLE market_users ALTER COLUMN email_notify_unlist SET DEFAULT true"
            )
            await self._apply_email_notification_defaults_migration(connection)
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS muted_reason text "
                "NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_comments ADD COLUMN IF NOT EXISTS likes integer "
                "NOT NULL DEFAULT 0"
            )
            await connection.execute(
                "ALTER TABLE market_notifications ADD COLUMN IF NOT EXISTS read boolean "
                "NOT NULL DEFAULT false"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS uploaded_avatar_url text "
                "NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "uploaded_avatar_profile_id text NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "uploaded_avatar_object_id text NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS uploaded_avatar_sha256 text "
                "NOT NULL DEFAULT ''"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS "
                "uploaded_avatar_updated_at timestamptz"
            )
            await connection.execute(
                "ALTER TABLE market_users ADD COLUMN IF NOT EXISTS bio text "
                "NOT NULL DEFAULT '' CHECK (char_length(bio) <= 500)"
            )
            await apply_schema_migrations(connection)

    async def _apply_email_notification_defaults_migration(
        self,
        connection: ConnectionLike,
    ) -> None:
        migration_key = "migration_email_notification_defaults_20260704"
        applied = await connection.fetchval(
            "SELECT option_value FROM market_options WHERE option_key = $1",
            migration_key,
        )
        if applied == "done":
            return
        await connection.execute(
            """
            UPDATE market_users
               SET email_notify_plugin_review = true,
                   email_notify_pending_review = true,
                   email_notify_unlist = true
            """
        )
        await connection.execute(
            """
            INSERT INTO market_options (option_key, option_value)
            VALUES ($1, 'done')
            ON CONFLICT (option_key) DO UPDATE
               SET option_value = EXCLUDED.option_value,
                   updated_at = now()
            """,
            migration_key,
        )

    async def _allocate_pg_public_username(
        self,
        connection: ConnectionLike,
        preferred: str,
        *,
        exclude_user_id: str = "",
        suffix_tag: str = "gh",
    ) -> str:
        base = str(preferred or "").strip() or f"user_{secrets.token_hex(4)}"
        for suffix in ("", f"_{suffix_tag}", *(f"_{i}" for i in range(1, 100))):
            candidate = f"{base}{suffix}"
            exists = await connection.fetchval(
                """
                SELECT 1
                  FROM market_users
                 WHERE (
                       lower(btrim(public_username)) = lower($1)
                    OR lower(btrim(internal_username)) = lower($1)
                    OR lower(btrim(github_login)) = lower($1)
                 )
                   AND id <> $2
                """,
                candidate,
                exclude_user_id,
            )
            if not exists:
                return candidate
        return f"{base}_{secrets.token_hex(4)}"

    async def create_oauth_user(
        self,
        *,
        provider: str,
        provider_login: str,
        display_name: str = "",
        avatar_url: str = "",
    ) -> dict[str, Any]:
        norm_provider = str(provider or "oauth").strip().lower()
        clean_login = str(provider_login or "").strip() or f"{norm_provider}_{secrets.token_hex(3)}"
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                await connection.execute("LOCK TABLE market_users IN EXCLUSIVE MODE")
                public_username = await self._allocate_pg_public_username(
                    connection, clean_login, suffix_tag=norm_provider
                )
                row = await connection.fetchrow(
                    """
                    INSERT INTO market_users (
                        id, github_id, github_login, internal_username, public_username,
                        email, email_verified_at, session_version, password_hash,
                        auth_source, github_name, github_email, avatar_url, role
                    )
                    VALUES ($1, NULL, '', '', $2, '', NULL, 1, '', 'oauth', $3, '', $4, $5)
                    RETURNING *
                    """,
                    new_id("user"),
                    public_username,
                    str(display_name or clean_login).strip(),
                    str(avatar_url or "").strip(),
                    Role.USER.value,
                )
                return self._user_from_record(row)

    async def _upsert_pg_oauth_identity(
        self,
        connection: ConnectionLike,
        user_id: str,
        *,
        provider: str,
        instance_url: str,
        provider_user_id: str,
        provider_login: str,
        provider_email: str = "",
        avatar_url: str = "",
        scopes: str = "",
        credential_ref: str = "",
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        norm_provider = str(provider or "").strip().lower()
        norm_instance = str(instance_url or "").strip()
        uid = str(provider_user_id or "").strip()
        existing = await connection.fetchrow(
            """
            SELECT *
              FROM market_oauth_identities
             WHERE lower(provider) = lower($1)
               AND lower(instance_url) = lower($2)
               AND provider_user_id = $3
               AND revoked_at IS NULL
            """,
            norm_provider,
            norm_instance,
            uid,
        )
        if existing:
            if existing["user_id"] != user_id:
                raise GithubIdentityConflict("该 OAuth 账号已绑定到其他市场账号")
            row = await connection.fetchrow(
                """
                UPDATE market_oauth_identities
                   SET provider_login = $2,
                       provider_email = COALESCE(NULLIF($3, ''), provider_email),
                       avatar_url = COALESCE(NULLIF($4, ''), avatar_url),
                       scopes = COALESCE(NULLIF($5, ''), scopes),
                       credential_ref = COALESCE(NULLIF($6, ''), credential_ref),
                       expires_at = COALESCE($7::timestamptz, expires_at),
                       updated_at = now()
                 WHERE id = $1
             RETURNING *
                """,
                existing["id"],
                str(provider_login or ""),
                str(provider_email or ""),
                str(avatar_url or ""),
                str(scopes or ""),
                str(credential_ref or ""),
                _oauth_timestamp(expires_at),
            )
            if row is None:
                raise RuntimeError("OAuth identity update did not return a row")
            return serialize_value(dict(row))
        row = await connection.fetchrow(
            """
            INSERT INTO market_oauth_identities (
                id, user_id, provider, instance_url, provider_user_id,
                provider_login, provider_email, avatar_url, scopes,
                credential_ref, expires_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::timestamptz)
            RETURNING *
            """,
            new_id("oauth"),
            user_id,
            norm_provider,
            norm_instance,
            uid,
            str(provider_login or ""),
            str(provider_email or ""),
            str(avatar_url or ""),
            str(scopes or ""),
            str(credential_ref or ""),
            _oauth_timestamp(expires_at),
        )
        if row is None:
            raise RuntimeError("OAuth identity insert did not return a row")
        return serialize_value(dict(row))

    async def upsert_github_user(self, profile: dict[str, Any]) -> dict[str, Any]:
        login = profile.get("login") or profile.get("github_login")
        if not login:
            raise ValueError("GitHub profile login is required")

        async with self._pool().acquire() as connection:
            async with connection.transaction():
                await connection.execute("LOCK TABLE market_users IN EXCLUSIVE MODE")
                login_owner = await connection.fetchrow(
                    "SELECT * FROM market_users WHERE lower(github_login) = lower($1)",
                    str(login),
                )
                github_id = str(profile.get("id") or "")
                if (
                    github_id
                    and login_owner
                    and str(login_owner["github_id"] or login_owner["id"]) != github_id
                ):
                    raise GithubIdentityConflict("GitHub 用户名已关联其他身份，请联系管理员核对")
                identity_owner = None
                if github_id:
                    identity_row = await connection.fetchrow(
                        """
                        SELECT user_id
                          FROM market_oauth_identities
                         WHERE lower(provider) = 'github'
                           AND lower(instance_url) = 'https://github.com'
                           AND provider_user_id = $1
                           AND revoked_at IS NULL
                        """,
                        github_id,
                    )
                    if identity_row:
                        identity_owner = await connection.fetchrow(
                            "SELECT * FROM market_users WHERE id = $1",
                            identity_row["user_id"],
                        )
                existing = (
                    identity_owner
                    or (
                        await connection.fetchrow(
                            "SELECT * FROM market_users WHERE github_id = $1 OR (github_id IS NULL AND auth_source = 'github' AND id = $1)",
                            github_id,
                        )
                        if github_id
                        else None
                    )
                    or login_owner
                )
                github_email = str(profile.get("github_email") or profile.get("email") or "")
                avatar_url = str(profile.get("avatar_url") or "")
                if existing:
                    is_github_origin = existing["auth_source"] == "github"
                    public_username = existing["public_username"] or (
                        await self._allocate_pg_public_username(
                            connection, str(login), exclude_user_id=existing["id"]
                        )
                    )
                    next_name = (
                        profile.get("name") or login
                        if is_github_origin or not existing["github_name"]
                        else existing["github_name"]
                    )
                    next_avatar = (
                        avatar_url or existing["avatar_url"]
                        if is_github_origin or not existing["avatar_url"]
                        else existing["avatar_url"]
                    )
                    row = await connection.fetchrow(
                        """
                        UPDATE market_users
                           SET github_id = COALESCE($2, github_id),
                               github_login = $3,
                               public_username = $4,
                               github_name = $5,
                               avatar_url = $6,
                               github_email = COALESCE(NULLIF($7, ''), github_email),
                               updated_at = now()
                         WHERE id = $1
                     RETURNING *
                        """,
                        existing["id"],
                        str(profile.get("id")) if profile.get("id") else None,
                        str(login),
                        public_username,
                        next_name,
                        next_avatar,
                        github_email,
                    )
                    await self._upsert_pg_oauth_identity(
                        connection,
                        existing["id"],
                        provider="github",
                        instance_url="https://github.com",
                        provider_user_id=str(row["github_id"] or row["id"]),
                        provider_login=str(login),
                        provider_email=github_email,
                        avatar_url=avatar_url,
                    )
                    return self._user_from_record(row)

                user_id = str(profile.get("id") or new_id("user"))
                public_username = await self._allocate_pg_public_username(connection, str(login))
                row = await connection.fetchrow(
                    """
                    INSERT INTO market_users (
                        id, github_id, github_login, internal_username, public_username,
                        email, email_verified_at, session_version, password_hash,
                        auth_source, github_name, github_email, avatar_url, role
                    )
                    VALUES ($1, $2, $3, '', $4, '', NULL, 1, '', 'github', $5, $6, $7, $8)
                    RETURNING *
                    """,
                    user_id,
                    str(profile.get("id")) if profile.get("id") else None,
                    str(login),
                    public_username,
                    profile.get("name") or login,
                    github_email,
                    avatar_url,
                    Role.USER.value,
                )
                await self._upsert_pg_oauth_identity(
                    connection,
                    row["id"],
                    provider="github",
                    instance_url="https://github.com",
                    provider_user_id=str(row["github_id"] or row["id"]),
                    provider_login=str(login),
                    provider_email=github_email,
                    avatar_url=avatar_url,
                )
                return self._user_from_record(row)

    async def create_internal_admin(self, username: str, password_hash: str) -> dict[str, Any]:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                await connection.execute("LOCK TABLE market_users IN EXCLUSIVE MODE")
                existing = await connection.fetchrow(
                    "SELECT * FROM market_users WHERE lower(internal_username) = lower($1)",
                    username,
                )
                if existing:
                    public_username = existing["public_username"] or (
                        await self._allocate_pg_public_username(
                            connection, username, exclude_user_id=existing["id"]
                        )
                    )
                    row = await connection.fetchrow(
                        """
                        UPDATE market_users
                           SET password_hash = $2,
                               role = $3,
                               public_username = $4,
                               updated_at = now()
                         WHERE id = $1
                     RETURNING *
                        """,
                        existing["id"],
                        password_hash,
                        Role.CORE_ADMIN.value,
                        public_username,
                    )
                    return self._user_from_record(row)

                public_username = await self._allocate_pg_public_username(connection, username)
                row = await connection.fetchrow(
                    """
                    INSERT INTO market_users (
                        id, github_id, github_login, internal_username, public_username,
                        email, email_verified_at, session_version, password_hash,
                        auth_source, github_name, avatar_url, role
                    )
                    VALUES ($1, NULL, '', $2, $3, '', NULL, 1, $4, 'internal', $2, '', $5)
                    RETURNING *
                    """,
                    new_id("user"),
                    username,
                    public_username,
                    password_hash,
                    Role.CORE_ADMIN.value,
                )
                return self._user_from_record(row)

    async def create_internal_user(
        self,
        username: str,
        password_hash: str,
        role: str = Role.USER.value,
        email: str = "",
    ) -> dict[str, Any]:
        clean_username = str(username or "").strip()
        clean_email = str(email or "").strip()
        try:
            row = await self._pool().fetchrow(
                """
                INSERT INTO market_users (
                    id, github_id, github_login, internal_username, public_username,
                    email, email_verified_at, session_version, password_hash,
                    auth_source, github_name, avatar_url, role
                )
                VALUES ($1, NULL, '', $2, $2, $3, NULL, 1, $4, 'internal', $2, '', $5)
                RETURNING *
                """,
                new_id("user"),
                clean_username,
                clean_email,
                password_hash,
                normalize_role(role).value,
            )
        except asyncpg.UniqueViolationError as exc:
            if _unique_violation_constraint_name(exc) == "market_users_email_lower_idx":
                raise UserIdentityConflict("邮箱已被注册", "email_already_exists") from exc
            if _unique_violation_constraint_name(exc) in {
                "market_users_internal_username_lower_idx",
                "market_users_public_username_lower_idx",
            }:
                raise UserIdentityConflict("用户名已被占用", "username_already_exists") from exc
            raise
        return self._user_from_record(row)

    async def create_email_user(
        self,
        *,
        username: str,
        email: str,
        password_hash: str,
        email_verified_at: str | None = None,
        role: str = Role.USER.value,
    ) -> dict[str, Any]:
        clean_username = str(username or "").strip()
        clean_email = str(email or "").strip()
        try:
            row = await self._pool().fetchrow(
                """
                INSERT INTO market_users (
                    id, github_id, github_login, internal_username, public_username,
                    email, email_verified_at, session_version, password_hash,
                    auth_source, github_name, avatar_url, role
                )
                VALUES ($1, NULL, '', $2, $2, $3, $4::timestamptz, 1, $5, 'email', $2, '', $6)
                RETURNING *
                """,
                new_id("user"),
                clean_username,
                clean_email,
                _pg_timestamp(email_verified_at),
                password_hash,
                normalize_role(role).value,
            )
        except asyncpg.UniqueViolationError as exc:
            if _unique_violation_constraint_name(exc) == "market_users_email_lower_idx":
                raise UserIdentityConflict("邮箱已被注册", "email_already_exists") from exc
            if _unique_violation_constraint_name(exc) in {
                "market_users_internal_username_lower_idx",
                "market_users_public_username_lower_idx",
            }:
                raise UserIdentityConflict("用户名已被占用", "username_already_exists") from exc
            raise
        return self._user_from_record(row)

    async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow("SELECT * FROM market_users WHERE id = $1", user_id)
        return self._user_from_record(row) if row else None

    async def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        clean = str(email or "").strip()
        if not clean:
            return None
        row = await self._pool().fetchrow(
            "SELECT * FROM market_users WHERE lower(btrim(email)) = lower($1)",
            clean,
        )
        return self._user_from_record(row) if row else None

    async def get_user_by_public_username(self, username: str) -> dict[str, Any] | None:
        clean = str(username or "").strip()
        if not clean:
            return None
        row = await self._pool().fetchrow(
            "SELECT * FROM market_users WHERE lower(btrim(public_username)) = lower($1)",
            clean,
        )
        return self._user_from_record(row) if row else None

    async def get_user_by_login_identifier(self, identifier: str) -> dict[str, Any] | None:
        clean = str(identifier or "").strip()
        if not clean:
            return None
        if "@" in clean:
            return await self.get_user_by_email(clean)
        rows = await self._pool().fetch(
            """
            SELECT *
              FROM market_users
             WHERE lower(btrim(internal_username)) = lower($1)
                OR lower(btrim(public_username)) = lower($1)
             LIMIT 2
            """,
            clean,
        )
        if len(rows) > 1:
            raise UserIdentityConflict(
                "登录标识符存在歧义，请联系管理员处理", "login_identifier_ambiguous"
            )
        return self._user_from_record(rows[0]) if rows else None

    async def get_user_by_github_id(self, github_id: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            SELECT u.*
              FROM market_users u
              JOIN market_oauth_identities oi
                ON oi.user_id = u.id
               AND lower(oi.provider) = 'github'
               AND lower(oi.instance_url) = 'https://github.com'
               AND oi.provider_user_id = $1
               AND oi.revoked_at IS NULL
             LIMIT 1
            """,
            github_id,
        )
        if row:
            return self._user_from_record(row)
        row = await self._pool().fetchrow(
            "SELECT * FROM market_users WHERE github_id = $1 OR (github_id IS NULL AND auth_source = 'github' AND id = $1)",
            github_id,
        )
        return self._user_from_record(row) if row else None

    async def get_user_by_github_login(self, login: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM market_users WHERE lower(github_login) = lower($1)",
            login,
        )
        return self._user_from_record(row) if row else None

    async def get_user_by_internal_username(self, username: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM market_users WHERE lower(internal_username) = lower($1)",
            username,
        )
        return self._user_from_record(row) if row else None

    async def set_user_password(
        self,
        user_id: str,
        password_hash: str,
        *,
        bump_session_version: bool = True,
        verify_email_at: str | None = None,
        email: str | None = None,
        expected_email: str | None = None,
    ) -> dict[str, Any] | None:
        clean_email = str(email).strip() if email is not None else None
        expected = str(expected_email or "").strip()
        revoked_hashes: list[str] = []
        try:
            async with self._pool().acquire() as connection:
                async with connection.transaction():
                    row = await connection.fetchrow(
                        """
                        UPDATE market_users
                           SET password_hash = $2,
                               email = COALESCE(NULLIF($3, ''), email),
                               email_verified_at = COALESCE($4::timestamptz, email_verified_at),
                               session_version = CASE
                                   WHEN $5 THEN session_version + 1
                                   ELSE session_version
                               END,
                               updated_at = now()
                         WHERE id = $1
                           AND ($6 = '' OR lower(btrim(email)) = lower($6))
                     RETURNING *
                        """,
                        user_id,
                        password_hash,
                        clean_email or "",
                        _pg_timestamp(verify_email_at),
                        bump_session_version,
                        expected,
                    )
                    if row and bump_session_version:
                        revoked_rows = await connection.fetch(
                            """
                            UPDATE market_user_sessions
                               SET revoked_at = now()
                             WHERE user_id = $1
                               AND revoked_at IS NULL
                               AND session_version < $2
                         RETURNING token_hash
                            """,
                            user_id,
                            int(row["session_version"]),
                        )
                        revoked_hashes = [
                            str(item["token_hash"])
                            for item in revoked_rows
                            if item.get("token_hash")
                        ]
        except asyncpg.UniqueViolationError as exc:
            if _unique_violation_constraint_name(exc) == "market_users_email_lower_idx":
                raise UserIdentityConflict(
                    "该邮箱已被其他账号使用", "email_already_exists"
                ) from exc
            raise
        if row and bump_session_version:
            await self._best_effort_purge_user_oauth_caches(user_id, revoked_hashes)
        return self._user_from_record(row) if row else None

    async def update_user_email(
        self,
        user_id: str,
        new_email: str,
        *,
        email_verified_at: str | None,
    ) -> dict[str, Any] | None:
        clean_email = str(new_email or "").strip()
        try:
            row = await self._pool().fetchrow(
                """
                UPDATE market_users
                   SET email = $2,
                       email_verified_at = $3::timestamptz,
                       updated_at = now()
                 WHERE id = $1
             RETURNING *
                """,
                user_id,
                clean_email,
                _pg_timestamp(email_verified_at),
            )
        except asyncpg.UniqueViolationError as exc:
            if _unique_violation_constraint_name(exc) == "market_users_email_lower_idx":
                raise UserIdentityConflict(
                    "该邮箱已被其他账号使用", "email_already_exists"
                ) from exc
            raise
        return self._user_from_record(row) if row else None

    async def list_oauth_identities(
        self,
        user_id: str,
        include_revoked: bool = False,
    ) -> list[dict[str, Any]]:
        if include_revoked:
            rows = await self._pool().fetch(
                "SELECT * FROM market_oauth_identities WHERE user_id = $1 ORDER BY created_at ASC",
                user_id,
            )
        else:
            rows = await self._pool().fetch(
                """
                SELECT *
                  FROM market_oauth_identities
                 WHERE user_id = $1
                   AND revoked_at IS NULL
              ORDER BY created_at ASC
                """,
                user_id,
            )
        return [serialize_value(dict(row)) for row in rows]

    async def get_oauth_identity_by_provider_user(
        self,
        provider: str,
        instance_url: str,
        provider_user_id: str,
    ) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            SELECT *
              FROM market_oauth_identities
             WHERE lower(provider) = lower($1)
               AND lower(instance_url) = lower($2)
               AND provider_user_id = $3
               AND revoked_at IS NULL
            """,
            provider,
            instance_url,
            provider_user_id,
        )
        return serialize_value(dict(row)) if row else None

    async def upsert_oauth_identity(
        self,
        user_id: str,
        *,
        provider: str,
        instance_url: str,
        provider_user_id: str,
        provider_login: str,
        provider_email: str = "",
        avatar_url: str = "",
        scopes: str = "",
        credential_ref: str = "",
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                return await self._upsert_pg_oauth_identity(
                    connection,
                    user_id,
                    provider=provider,
                    instance_url=instance_url,
                    provider_user_id=provider_user_id,
                    provider_login=provider_login,
                    provider_email=provider_email,
                    avatar_url=avatar_url,
                    scopes=scopes,
                    credential_ref=credential_ref,
                    expires_at=expires_at,
                )

    async def revoke_oauth_identity(self, user_id: str, identity_id: str) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE market_oauth_identities
                       SET revoked_at = now(),
                           updated_at = now()
                     WHERE id = $1
                       AND user_id = $2
                       AND revoked_at IS NULL
                 RETURNING *
                    """,
                    identity_id,
                    user_id,
                )
                if not row:
                    return None
                cred_ref = str(row["credential_ref"] or "").strip()
                if cred_ref:
                    await connection.execute(
                        "DELETE FROM market_oauth_credentials WHERE credential_ref = $1",
                        cred_ref,
                    )
                if row["provider"] == "github":
                    remaining = await connection.fetchrow(
                        """
                        SELECT provider_user_id, provider_login, provider_email
                          FROM market_oauth_identities
                         WHERE user_id = $1
                           AND provider = 'github'
                           AND revoked_at IS NULL
                         ORDER BY updated_at DESC, created_at DESC, id DESC
                         LIMIT 1
                        """,
                        user_id,
                    )
                    await connection.execute(
                        """
                        UPDATE market_users
                           SET github_id = $2,
                               github_login = $3,
                               github_email = $4,
                               updated_at = now()
                         WHERE id = $1
                        """,
                        user_id,
                        str(remaining["provider_user_id"]) if remaining else None,
                        str(remaining["provider_login"] or "") if remaining else "",
                        str(remaining["provider_email"] or "") if remaining else "",
                    )
        return serialize_value(dict(row))

    async def update_oauth_identity_rotation(
        self,
        identity_id: str,
        *,
        credential_ref: str = "",
        expires_at: str | None = None,
        rotation_status: str = "",
        token_refreshed_at: str | None = None,
    ) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            UPDATE market_oauth_identities
               SET credential_ref = COALESCE(NULLIF($2, ''), credential_ref),
                   expires_at = COALESCE($3::timestamptz, expires_at),
                   rotation_status = COALESCE(NULLIF($4, ''), rotation_status),
                   token_refreshed_at = COALESCE($5::timestamptz, token_refreshed_at),
                   updated_at = now()
             WHERE id = $1
               AND revoked_at IS NULL
         RETURNING *
            """,
            identity_id,
            str(credential_ref or ""),
            _oauth_timestamp(expires_at),
            str(rotation_status or ""),
            _oauth_timestamp(token_refreshed_at),
        )
        return serialize_value(dict(row)) if row else None

    async def upsert_oauth_credential(
        self,
        credential_ref: str,
        *,
        user_id: str,
        provider: str,
        ciphertext: str,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        row = await self._pool().fetchrow(
            """
            INSERT INTO market_oauth_credentials (
                credential_ref, user_id, provider, ciphertext, expires_at
            )
            VALUES ($1, $2, $3, $4, $5::timestamptz)
            ON CONFLICT (credential_ref) DO UPDATE
               SET user_id = EXCLUDED.user_id,
                   provider = EXCLUDED.provider,
                   ciphertext = EXCLUDED.ciphertext,
                   expires_at = EXCLUDED.expires_at,
                   updated_at = now()
            RETURNING *
            """,
            str(credential_ref),
            str(user_id),
            str(provider or "").strip().lower(),
            str(ciphertext),
            _oauth_timestamp(expires_at),
        )
        return serialize_value(dict(row))

    async def get_oauth_credential(self, credential_ref: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM market_oauth_credentials WHERE credential_ref = $1",
            str(credential_ref),
        )
        return serialize_value(dict(row)) if row else None

    async def list_oauth_credentials_by_user(self, user_id: str) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            "SELECT * FROM market_oauth_credentials WHERE user_id = $1",
            str(user_id),
        )
        return [serialize_value(dict(row)) for row in rows]

    async def delete_oauth_credential(self, credential_ref: str) -> bool:
        result = await self._pool().execute(
            "DELETE FROM market_oauth_credentials WHERE credential_ref = $1",
            str(credential_ref),
        )
        return int(result.rsplit(" ", 1)[-1]) > 0

    async def invalidate_oauth_credential(
        self,
        identity_id: str,
        credential_ref: str,
        *,
        expected_ciphertext: str,
        rotation_status: str = "reauth_required",
    ) -> bool:
        ref = str(credential_ref or "").strip()
        if not ref or not expected_ciphertext:
            return False
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                deleted = await connection.fetchval(
                    """
                    DELETE FROM market_oauth_credentials
                     WHERE credential_ref = $1
                       AND ciphertext = $2
                 RETURNING credential_ref
                    """,
                    ref,
                    str(expected_ciphertext),
                )
                if not deleted:
                    return False
                await connection.execute(
                    """
                    UPDATE market_oauth_identities
                       SET rotation_status = $2,
                           updated_at = now()
                     WHERE id = $1
                       AND credential_ref = $3
                       AND revoked_at IS NULL
                    """,
                    identity_id,
                    str(rotation_status or "reauth_required"),
                    ref,
                )
                return True

    @plugin_identity_write
    async def upsert_git_repository_binding(
        self,
        user_id: str,
        *,
        normalized_repo: str,
        repo_url: str,
        provider: str,
        instance_url: str = "",
        repo_external_id: str = "",
        owner_id: str = "",
        permission_level: str = "",
        verification_method: str = "oauth",
        installation_id: str = "",
        credential_ref: str = "",
        verified_at: str | None = None,
    ) -> dict[str, Any]:
        installation_id = str(installation_id or "")
        norm_key = app_grants.binding_key(
            verification_method, installation_id, provider, repo_url, normalized_repo
        )
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                if installation_id:
                    await self._check_app_binding(
                        connection, installation_id, user_id, norm_key, repo_external_id, owner_id
                    )
                    credential_ref = ""
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    f"git_binding:{norm_key}",
                )
                active = await connection.fetchrow(
                    """
                    SELECT *
                      FROM market_git_repository_bindings
                     WHERE lower(normalized_repo) = lower($1)
                       AND revoked_at IS NULL
                       FOR UPDATE
                    """,
                    norm_key,
                )
                if active:
                    if str(active["user_id"]) != str(user_id):
                        raise PluginIdentityConflict("该仓库已绑定到其他市场账号，请联系管理员核对")
                    gen = int(active["binding_generation"] or 1)
                    identity_changed = (
                        bool(active["repo_external_id"])
                        and bool(repo_external_id)
                        and str(active["repo_external_id"]) != str(repo_external_id)
                    ) or (
                        bool(active["owner_id"])
                        and bool(owner_id)
                        and str(active["owner_id"]) != str(owner_id)
                    )
                    if (
                        identity_changed
                        or active["verification_method"] != verification_method
                        or active["installation_id"] != installation_id
                    ):
                        gen += 1
                    row = await connection.fetchrow(
                        """
                        UPDATE market_git_repository_bindings
                           SET repo_url = $2,
                               provider = $3,
                               instance_url = COALESCE(NULLIF($4, ''), instance_url),
                               repo_external_id = COALESCE(NULLIF($5, ''), repo_external_id),
                               owner_id = COALESCE(NULLIF($6, ''), owner_id),
                               permission_level = COALESCE(NULLIF($7, ''), permission_level),
                               verification_method = $8,
                               installation_id = $12,
                               credential_ref = CASE WHEN $12 <> '' THEN ''
                                   ELSE COALESCE(NULLIF($9, ''), credential_ref) END,
                               binding_generation = $10,
                               verified_at = COALESCE($11::timestamptz, now()),
                               updated_at = now()
                         WHERE id = $1
                     RETURNING *
                        """,
                        active["id"],
                        str(repo_url),
                        str(provider or "").strip().lower(),
                        str(instance_url or ""),
                        str(repo_external_id or ""),
                        str(owner_id or ""),
                        str(permission_level or ""),
                        str(verification_method or "oauth"),
                        str(credential_ref or ""),
                        gen,
                        _oauth_timestamp(verified_at),
                        installation_id,
                    )
                    return serialize_value(dict(row))

                prior_max = int(
                    await connection.fetchval(
                        """
                        SELECT COALESCE(MAX(binding_generation), 0)
                          FROM market_git_repository_bindings
                         WHERE lower(normalized_repo) = lower($1)
                        """,
                        norm_key,
                    )
                    or 0
                )
                row = await connection.fetchrow(
                    """
                    INSERT INTO market_git_repository_bindings (
                        id, user_id, normalized_repo, repo_url, provider, instance_url,
                        repo_external_id, owner_id, permission_level, verification_method,
                        credential_ref, binding_generation, verified_at, installation_id
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                            COALESCE($13::timestamptz, now()), $14)
                    RETURNING *
                    """,
                    new_id("gitbind"),
                    str(user_id),
                    norm_key,
                    str(repo_url),
                    str(provider or "").strip().lower(),
                    str(instance_url or ""),
                    str(repo_external_id or ""),
                    str(owner_id or ""),
                    str(permission_level or ""),
                    str(verification_method or "oauth"),
                    str(credential_ref or ""),
                    prior_max + 1,
                    _oauth_timestamp(verified_at),
                    installation_id,
                )
                return serialize_value(dict(row))

    async def get_active_git_repository_binding(
        self, normalized_repo: str
    ) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            SELECT *
              FROM market_git_repository_bindings
             WHERE lower(normalized_repo) = lower($1)
               AND revoked_at IS NULL
             LIMIT 1
            """,
            str(normalized_repo or "").strip().lower(),
        )
        return serialize_value(dict(row)) if row else None

    async def list_git_repository_bindings(
        self, include_revoked: bool = False
    ) -> list[dict[str, Any]]:
        if include_revoked:
            rows = await self._pool().fetch(
                "SELECT * FROM market_git_repository_bindings ORDER BY created_at DESC"
            )
        else:
            rows = await self._pool().fetch(
                """
                SELECT *
                  FROM market_git_repository_bindings
                 WHERE revoked_at IS NULL
              ORDER BY created_at DESC
                """
            )
        return [serialize_value(dict(row)) for row in rows]

    async def revoke_git_repository_binding(
        self,
        binding_id: str,
        *,
        revoked_by: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            UPDATE market_git_repository_bindings
               SET revoked_at = now(),
                   revoked_by = $2,
                   revoke_reason = $3,
                   updated_at = now()
             WHERE id = $1
               AND revoked_at IS NULL
         RETURNING *
            """,
            binding_id,
            str(revoked_by),
            str(reason or ""),
        )
        return serialize_value(dict(row)) if row else None

    @plugin_identity_write
    async def transfer_git_repository_binding(
        self,
        binding_id: str,
        *,
        target_user_id: str,
        actor_user_id: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                old = await connection.fetchrow(
                    """
                    UPDATE market_git_repository_bindings
                       SET revoked_at = now(),
                           revoked_by = $2,
                           revoke_reason = $3,
                           updated_at = now()
                     WHERE id = $1
                       AND revoked_at IS NULL
                 RETURNING *
                    """,
                    binding_id,
                    str(actor_user_id),
                    str(reason or "管理员转移绑定"),
                )
                if not old:
                    return None
                if old["installation_id"]:
                    raise app_grants.conflict(
                        "github_app_binding_transfer", "请先解除安装关联，再由目标用户重新授权"
                    )
                row = await connection.fetchrow(
                    """
                    INSERT INTO market_git_repository_bindings (
                        id, user_id, normalized_repo, repo_url, provider, instance_url,
                        repo_external_id, owner_id, permission_level, verification_method,
                        credential_ref, binding_generation, verified_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, '', $11, now())
                    RETURNING *
                    """,
                    new_id("gitbind"),
                    str(target_user_id),
                    old["normalized_repo"],
                    old["repo_url"],
                    old["provider"],
                    old["instance_url"],
                    old["repo_external_id"],
                    old["owner_id"],
                    old["permission_level"],
                    old["verification_method"],
                    int(old["binding_generation"] or 1) + 1,
                )
                return serialize_value(dict(row))

    async def list_users(self) -> list[dict[str, Any]]:
        rows = await self._pool().fetch("SELECT * FROM market_users ORDER BY created_at ASC")
        return [self._user_from_record(row) for row in rows]

    async def list_public_plugins(self) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            "SELECT * FROM market_plugins WHERE status = 'listed' ORDER BY updated_at DESC"
        )
        return [self._plugin_from_record(row) for row in rows]

    async def list_due_github_sync_plugins(
        self, limit: int, *, include_cdn: bool = True
    ) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            SELECT *
              FROM market_plugins
             WHERE hosting_mode = 'git'
               AND (status = 'listed' OR (status='pending' AND metadata->>'cdn_enabled'='true'
                    AND EXISTS (
                      SELECT 1 FROM plugin_cdn_subscriptions s WHERE s.plugin_id=market_plugins.id
                      AND s.generation=COALESCE((metadata->>'cdn_generation')::int,0)
                      AND s.state IN ('queued','submitted'))))
               AND COALESCE(
                       (metadata->>'github_next_sync_at')::timestamptz,
                       'epoch'::timestamptz
                   ) <= now()
               AND ($2::boolean OR metadata->>'cdn_enabled' IS DISTINCT FROM 'true')
          ORDER BY COALESCE(
                       (metadata->>'github_next_sync_at')::timestamptz,
                       'epoch'::timestamptz
                   ) ASC,
                   updated_at ASC
             LIMIT $1
            """,
            limit,
            include_cdn,
        )
        return [self._plugin_from_record(row) for row in rows]

    async def list_author_plugins(self, username: str) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            SELECT *
              FROM market_plugins
             WHERE lower(COALESCE(NULLIF(owner_username, ''), owner_github_login)) = lower($1)
               AND status = 'listed'
             ORDER BY updated_at DESC
            """,
            username,
        )
        return [self._plugin_from_record(row) for row in rows]

    async def has_active_plugins(self, user_id: str) -> bool:
        return bool(
            await self._pool().fetchval(
                """
                SELECT 1
                  FROM market_plugins
                 WHERE owner_user_id = $1
                   AND status IN ('listed', 'pending')
                 LIMIT 1
                """,
                user_id,
            )
        )

    async def list_plugins(self) -> list[dict[str, Any]]:
        rows = await self._pool().fetch("SELECT * FROM market_plugins ORDER BY updated_at DESC")
        return [self._plugin_from_record(row) for row in rows]

    async def list_user_plugins(self, user_id: str, github_login: str = "") -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            SELECT *
              FROM market_plugins
             WHERE owner_user_id = $1
          ORDER BY updated_at DESC
            """,
            user_id,
        )
        return [self._plugin_from_record(row) for row in rows]

    async def create_plugin_report(
        self, plugin_id: str, reporter_id: str, payload: PluginReportSubmission
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as conn, conn.transaction(isolation="read_committed"):
            await conn.execute(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('market_plugin_reports:' || $1::text, 0))",
                reporter_id,
            )
            name = await conn.fetchval(
                "SELECT name FROM market_plugins WHERE id = $1 AND status = 'listed' FOR SHARE",
                plugin_id,
            )
            if name is None:
                return None
            # Use database time after lock waits for both the quota window and the inserted row.
            now = await conn.fetchval("SELECT clock_timestamp()")
            start, end = report_day_bounds(now)
            count = await conn.fetchval(
                """SELECT count(*) FROM market_plugin_reports
                   WHERE reporter_id = $1 AND created_at >= $2 AND created_at < $3""",
                reporter_id,
                start,
                end,
            )
            check_report_quota(count, now, end)
            row = await conn.fetchrow(
                """INSERT INTO market_plugin_reports
                       (id, plugin_id, plugin_name, category, reason, reporter_id, created_at)
                   VALUES ($1, $2, $3, $4, $5, $6, $7)
                   RETURNING id, status, created_at""",
                uuid.uuid4().hex,
                plugin_id,
                name,
                payload.category,
                payload.reason,
                reporter_id,
                now,
            )
            return serialize_value(dict(row))

    async def list_plugin_reports(
        self, status: ReportStatus, limit: int, offset: int
    ) -> dict[str, Any]:
        async with (
            self._pool().acquire() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            total = await conn.fetchval(
                "SELECT count(*) FROM market_plugin_reports WHERE status = $1", status
            )
            rows = await conn.fetch(
                """SELECT * FROM market_plugin_reports WHERE status = $1
                   ORDER BY created_at DESC, id DESC LIMIT $2 OFFSET $3""",
                status,
                limit,
                offset,
            )
            return {
                "items": [serialize_value(dict(row)) for row in rows],
                "total": total,
                "limit": limit,
                "offset": offset,
            }

    async def resolve_plugin_report(
        self, report_id: str, resolved_by: str, payload: PluginReportResolution
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """UPDATE market_plugin_reports
                   SET status = $2, resolution_note = $3,
                       resolved_at = clock_timestamp(), resolved_by = $4
                   WHERE id = $1 AND status = 'pending' RETURNING *""",
                report_id,
                payload.status,
                payload.resolution_note,
                resolved_by,
            )
            if row:
                return serialize_value(dict(row))
            if await conn.fetchval("SELECT 1 FROM market_plugin_reports WHERE id = $1", report_id):
                raise PluginReportAlreadyResolved
            return None

    async def get_plugin(self, plugin_id: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow("SELECT * FROM market_plugins WHERE id = $1", plugin_id)
        return self._plugin_from_record(row) if row else None

    async def reserve_zip_submission(
        self,
        user_id: str,
        key: str,
        digest: str,
        *,
        quarantine_key: str = "",
        lease_seconds: int = 300,
    ) -> dict[str, Any] | ZipSubmissionReservation:
        async with self._pool().acquire() as db, db.transaction():
            # The advisory lock also serializes first inserts when there is no row to lock.
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"zip:{user_id}:{key}"
            )
            row = await db.fetchrow(
                """SELECT id, request_digest, result_json, status, lease_expires_at, payload, plugin_id
                   FROM market_submissions
                   WHERE user_id = $1 AND idempotency_key = $2 FOR UPDATE""",
                user_id,
                key,
            )
            now = await db.fetchval("SELECT now()")
            expires = now + timedelta(seconds=max(1, lease_seconds))
            token = uuid.uuid4().hex
            if row:
                if (
                    row["request_digest"] != digest
                    or row["status"] != "processing"
                    or row["plugin_id"] is not None
                    or row["lease_expires_at"] is None
                    or row["lease_expires_at"] > now
                ):
                    return _zip_replay(digest, row["request_digest"], row["result_json"])
                old_key = row["payload"].get("quarantine_key")
                if old_key and old_key != quarantine_key:
                    await db.execute(
                        """INSERT INTO zip_quarantine_cleanup (quarantine_key)
                           SELECT $1
                           WHERE NOT EXISTS (
                               SELECT 1 FROM plugin_artifacts WHERE quarantine_key = $1
                           )
                           ON CONFLICT DO NOTHING""",
                        old_key,
                    )
                submission_id = await db.fetchval(
                    """UPDATE market_submissions
                       SET reservation_token=$2, request_digest=$3, payload=$4, lease_expires_at=$5,
                           result_json=NULL
                       WHERE id=$1 AND status='processing' AND plugin_id IS NULL
                         AND lease_expires_at <= now() RETURNING id""",
                    row["id"],
                    token,
                    digest,
                    {"quarantine_key": quarantine_key},
                    expires,
                )
                if not submission_id:
                    raise _reservation_lost()
            else:
                submission_id = new_id("submission")
                await db.execute(
                    """INSERT INTO market_submissions
                       (id, user_id, idempotency_key, request_digest, status, payload,
                        lease_expires_at, reservation_token)
                       VALUES ($1,$2,$3,$4,'processing',$5,$6,$7)""",
                    submission_id,
                    user_id,
                    key,
                    digest,
                    {"quarantine_key": quarantine_key},
                    expires,
                    token,
                )
            return ZipSubmissionReservation(submission_id, token)

    async def record_zip_submission_quarantine(
        self, reservation: ZipSubmissionReservation, quarantine_key: str
    ) -> None:
        saved = await self._pool().fetchval(
            """UPDATE market_submissions SET payload=$3
               WHERE id=$1 AND status='processing' AND reservation_token=$2 RETURNING id""",
            reservation.id,
            reservation.reservation_token,
            {"quarantine_key": quarantine_key},
        )
        if not saved:
            raise _reservation_lost()

    async def release_zip_submission(self, reservation: ZipSubmissionReservation) -> None:
        key = None
        async with self._pool().acquire() as db, db.transaction():
            key = await db.fetchval(
                """DELETE FROM market_submissions
                   WHERE id=$1 AND status='processing' AND reservation_token=$2
                   RETURNING payload->>'quarantine_key'""",
                reservation.id,
                reservation.reservation_token,
            )
        if key:
            await self.enqueue_zip_cleanup(key)

    async def enqueue_zip_cleanup(self, key: str, purpose: str = "quarantine") -> None:
        await self._pool().execute(
            """INSERT INTO zip_quarantine_cleanup (quarantine_key, purpose)
               VALUES ($1, $2) ON CONFLICT DO NOTHING""",
            key,
            purpose,
        )

    async def pending_zip_cleanup(self) -> list[str]:
        rows = await self._pool().fetch(
            "SELECT quarantine_key FROM zip_quarantine_cleanup ORDER BY queued_at LIMIT 8"
        )
        return [row["quarantine_key"] for row in rows]

    async def claim_zip_cleanup(self, key: str = "") -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """WITH candidate AS (
                   SELECT quarantine_key FROM zip_quarantine_cleanup
                   WHERE ($1 = '' OR quarantine_key = $1)
                     AND (claim_expires_at IS NULL OR claim_expires_at <= now())
                   ORDER BY queued_at LIMIT 1 FOR UPDATE SKIP LOCKED
               )
               UPDATE zip_quarantine_cleanup q
               SET claimed_at=now(), claim_expires_at=now() + interval '5 minutes', queued_at=now()
               FROM candidate c WHERE q.quarantine_key=c.quarantine_key
               RETURNING q.*, now() < q.grace_until AS in_grace""",
            key,
        )
        return dict(row) if row else None

    async def finish_zip_cleanup(
        self, key: str, claimed_at: datetime, *, missing: bool = False
    ) -> None:
        action = (
            "UPDATE zip_quarantine_cleanup SET claimed_at=NULL, claim_expires_at=NULL"
            if missing
            else "DELETE FROM zip_quarantine_cleanup"
        )
        await self._pool().execute(
            f"{action} WHERE quarantine_key=$1 AND claimed_at=$2", key, claimed_at
        )

    @asynccontextmanager
    async def zip_submission(
        self,
        user: dict[str, Any],
        payload: dict[str, Any],
        limit: int,
        reservation: ZipSubmissionReservation | None,
    ) -> AsyncIterator[tuple[dict[str, Any], ConnectionLike]]:
        async with self._pool().acquire() as db, db.transaction():
            await db.fetchval("SELECT id FROM market_users WHERE id=$1 FOR UPDATE", user["id"])
            if reservation and not await db.fetchval(
                """SELECT id FROM market_submissions
                   WHERE id=$1 AND status='processing' AND reservation_token=$2 AND user_id=$3
                   FOR UPDATE""",
                reservation.id,
                reservation.reservation_token,
                user["id"],
            ):
                raise _reservation_lost()
            count = await db.fetchval(
                """SELECT count(*) FROM market_plugins WHERE owner_user_id=$1
                   AND hosting_mode='zip' AND status='pending'""",
                user["id"],
            )
            _check_zip_limit(count, limit)
            plugin = await self._submit_plugin(
                db, user, payload, first_zip=True, reserved=reservation is not None
            )
            yield plugin, db

    async def set_submission_result(
        self,
        connection: ConnectionLike,
        reservation: ZipSubmissionReservation,
        payload: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        saved = await connection.fetchval(
            """UPDATE market_submissions
               SET plugin_id=$3, payload=$4::jsonb || payload, result_json=$5,
                   status='pending', lease_expires_at=NULL
               WHERE id=$1 AND status='processing' AND reservation_token=$2 RETURNING id""",
            reservation.id,
            reservation.reservation_token,
            result["plugin"]["id"],
            payload,
            result,
        )
        if not saved:
            raise _reservation_lost()

    async def delete_plugin(self, plugin_id: str) -> bool:
        result = await self._pool().execute("DELETE FROM market_plugins WHERE id=$1", plugin_id)
        return result.endswith(" 1")

    async def get_plugin_by_author(self, username: str, name: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            SELECT *
              FROM market_plugins
             WHERE lower(COALESCE(NULLIF(owner_username, ''), owner_github_login)) = lower($1)
               AND lower(name) = lower($2)
            """,
            username,
            name,
        )
        return self._plugin_from_record(row) if row else None

    async def get_owned_plugin_by_name(self, user_id: str, name: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM market_plugins WHERE owner_user_id = $1 AND lower(name) = lower($2)",
            user_id,
            name,
        )
        return self._plugin_from_record(row) if row else None

    async def _plugin_registration_id(
        self, connection: Any, user: dict[str, Any], payload: dict[str, Any]
    ) -> str:
        # Keep historical IDs, while serializing allocation for simultaneous same-name registrations.
        await connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", payload["name"].lower()
        )
        if payload.get("id"):
            existing = await connection.fetchrow(
                "SELECT * FROM market_plugins WHERE id = $1", payload["id"]
            )
        else:
            existing = await connection.fetchrow(
                "SELECT * FROM market_plugins WHERE owner_user_id = $1 AND lower(name) = lower($2)",
                user["id"],
                payload["name"],
            )
        if existing:
            if existing["hosting_mode"] != (payload.get("hosting_mode") or "git"):
                raise PluginIdentityConflict("插件托管方式不一致")
            if existing["owner_user_id"] != user["id"]:
                raise PermissionError("plugin_owner_mismatch")
            _, _, existing_repo_key = _canonical_repo_fields(
                str(existing.get("normalized_repo") or existing.get("repo") or "")
            )
            _, _, payload_repo_key = _canonical_repo_fields(
                str(payload.get("normalized_repo") or payload.get("repo") or "")
            )
            if (
                existing.get("hosting_mode", "git") == "git"
                and str(payload.get("hosting_mode") or "git") == "git"
                and existing_repo_key != payload_repo_key
            ):
                raise PluginIdentityConflict("该用户名下的插件名已关联其他仓库")
            return existing["id"]
        plugin_id = payload.get("id") or payload["name"]
        if await connection.fetchval("SELECT 1 FROM market_plugins WHERE id = $1", plugin_id):
            return new_id("astrbot_plugin")
        return plugin_id

    async def get_comment(self, comment_id: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow("SELECT * FROM market_comments WHERE id = $1", comment_id)
        return self._comment_from_record(row) if row else None

    async def submit_plugin(
        self, user: dict[str, Any], payload: dict[str, Any], *, submitted_by: str = ""
    ) -> dict[str, Any]:
        async with self._pool().acquire() as db, db.transaction():
            return await self._submit_plugin(db, user, payload, submitted_by=submitted_by)

    @plugin_identity_write
    async def _submit_plugin(
        self,
        connection: ConnectionLike,
        user: dict[str, Any],
        payload: dict[str, Any],
        *,
        submitted_by: str = "",
        first_zip: bool = False,
        reserved: bool = False,
    ) -> dict[str, Any]:
        payload = _hosting_payload(payload)
        metadata = plugin_metadata_from_payload(payload)
        explicit_version_updated_at = _parse_utc_timestamp(payload.get("version_updated_at"))
        repo_provider, repo_external_id, normalized_repo = _canonical_repo_fields(
            str(payload.get("repo") or ""),
            str(payload.get("repo_provider") or ""),
            str(payload.get("repo_external_id") or ""),
        )
        owner_username = str(
            user.get("public_username")
            or user.get("github_login")
            or user.get("internal_username")
            or ""
        )
        plugin_id = await self._plugin_registration_id(connection, user, payload)
        if first_zip and await connection.fetchval(
            "SELECT 1 FROM market_plugins WHERE id=$1", plugin_id
        ):
            raise PluginIdentityConflict("该用户名下已存在同名插件")
        submitted_category = str(payload.get("category") or "").strip()
        submitted_category_source = str(payload.get("category_source") or "user")
        row = await connection.fetchrow(
            """
            INSERT INTO market_plugins (
                id, name, display_name, desc_text, author, repo,
                repo_provider, repo_external_id, normalized_repo,
                tags, social_link,
                owner_user_id, owner_github_login, owner_username, status, stars, likes,
                comments_count, metadata, category, category_source, repo_version,
                version_updated_at, hosting_mode
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11, $12, $13, $14,
                    'pending', 0, 0, 0, $15::jsonb, $16, $17, $18,
                    COALESCE($19::timestamptz, now()), $21)
            ON CONFLICT (id) DO UPDATE
               SET name = EXCLUDED.name,
                   display_name = EXCLUDED.display_name,
                   desc_text = EXCLUDED.desc_text,
                   author = EXCLUDED.author,
                   repo = EXCLUDED.repo,
                   hosting_mode = EXCLUDED.hosting_mode,
                   repo_provider = COALESCE(NULLIF(EXCLUDED.repo_provider, ''), market_plugins.repo_provider),
                   repo_external_id = CASE WHEN EXCLUDED.hosting_mode='zip' THEN '' ELSE COALESCE(NULLIF(EXCLUDED.repo_external_id, ''), market_plugins.repo_external_id) END,
                   normalized_repo = CASE WHEN EXCLUDED.hosting_mode='zip' THEN '' ELSE COALESCE(NULLIF(EXCLUDED.normalized_repo, ''), market_plugins.normalized_repo) END,
                   tags = EXCLUDED.tags,
                   social_link = EXCLUDED.social_link,
                   category = COALESCE(NULLIF($20, ''), market_plugins.category),
                   category_source = CASE
                       WHEN NULLIF($20, '') IS NOT NULL THEN $17
                       ELSE market_plugins.category_source
                   END,
                   repo_version = COALESCE(NULLIF(EXCLUDED.repo_version, ''), market_plugins.repo_version),
                   version_updated_at = CASE
                       WHEN $19::timestamptz IS NOT NULL THEN $19::timestamptz
                       WHEN NULLIF(EXCLUDED.repo_version, '') IS NOT NULL
                            AND market_plugins.repo_version IS DISTINCT FROM EXCLUDED.repo_version
                       THEN now()
                       ELSE market_plugins.version_updated_at
                   END,
                   metadata = EXCLUDED.metadata ||
                       CASE WHEN market_plugins.metadata ? 'cdn_enabled'
                            THEN jsonb_build_object(
                                'cdn_enabled', market_plugins.metadata->'cdn_enabled',
                                'cdn_generation', COALESCE(market_plugins.metadata->'cdn_generation', '0'::jsonb),
                                'cdn_whitelist', COALESCE(market_plugins.metadata->'cdn_whitelist', 'false'::jsonb))
                            ELSE '{}'::jsonb END,
                   updated_at = now()
             WHERE market_plugins.owner_user_id = EXCLUDED.owner_user_id
            RETURNING *
            """,
            plugin_id,
            payload["name"],
            payload.get("display_name") or "",
            payload["desc"],
            payload["author"],
            payload["repo"],
            repo_provider,
            repo_external_id,
            normalized_repo,
            payload.get("tags", []),
            payload.get("social_link", ""),
            user["id"],
            user.get("github_login", ""),
            owner_username,
            metadata,
            submitted_category or "other",
            submitted_category_source,
            payload.get("repo_version") or payload.get("version") or "",
            explicit_version_updated_at,
            submitted_category,
            payload.get("hosting_mode") or "git",
        )
        if not row:
            raise PermissionError("plugin_owner_mismatch")
        if reserved:
            return self._plugin_from_record(row)
        await connection.execute(
            """
            INSERT INTO market_submissions (id, plugin_id, user_id, payload, status)
            VALUES ($1, $2, $3, $4::jsonb, 'pending')
            """,
            new_id("submission"),
            plugin_id,
            submitted_by or user["id"],
            payload,
        )
        return self._plugin_from_record(row)

    @plugin_identity_write
    async def register_plugin(
        self, user: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        payload = _hosting_payload(payload)
        metadata = plugin_metadata_from_payload(payload)
        explicit_version_updated_at = _parse_utc_timestamp(payload.get("version_updated_at"))
        repo_provider, repo_external_id, normalized_repo = _canonical_repo_fields(
            str(payload.get("repo") or ""),
            str(payload.get("repo_provider") or ""),
            str(payload.get("repo_external_id") or ""),
        )
        owner_username = str(
            user.get("public_username")
            or user.get("github_login")
            or user.get("internal_username")
            or ""
        )
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                plugin_id = await self._plugin_registration_id(connection, user, payload)
                row = await connection.fetchrow(
                    """
                    INSERT INTO market_plugins (
                        id, name, display_name, desc_text, author, repo,
                        repo_provider, repo_external_id, normalized_repo,
                        tags, social_link,
                        owner_user_id, owner_github_login, owner_username, status, stars, likes,
                        comments_count, metadata, category, category_source, repo_version,
                        version_updated_at, hosting_mode
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11, $12, $13, $14,
                            'pending', 0, 0, 0, $15::jsonb, $16, $17, $18,
                            COALESCE($19::timestamptz, now()), $20)
                    ON CONFLICT (id) DO UPDATE SET
                        repo = CASE WHEN EXCLUDED.hosting_mode='zip' THEN '' ELSE market_plugins.repo END,
                        repo_provider = CASE WHEN EXCLUDED.hosting_mode='zip' THEN 'zip' ELSE market_plugins.repo_provider END,
                        normalized_repo = CASE WHEN EXCLUDED.hosting_mode='zip' THEN '' ELSE market_plugins.normalized_repo END,
                        repo_external_id = CASE WHEN EXCLUDED.hosting_mode='zip' THEN '' ELSE market_plugins.repo_external_id END
                      WHERE market_plugins.owner_user_id = EXCLUDED.owner_user_id
                        AND market_plugins.hosting_mode = EXCLUDED.hosting_mode
                    RETURNING *
                    """,
                    plugin_id,
                    payload["name"],
                    payload.get("display_name") or "",
                    payload["desc"],
                    payload["author"],
                    payload["repo"],
                    repo_provider,
                    repo_external_id,
                    normalized_repo,
                    payload.get("tags", []),
                    payload.get("social_link", ""),
                    user["id"],
                    user.get("github_login", ""),
                    owner_username,
                    metadata,
                    payload.get("category") or "other",
                    payload.get("category_source") or "user",
                    payload.get("version", ""),
                    explicit_version_updated_at,
                    payload.get("hosting_mode") or "git",
                )
                if not row:
                    raise PermissionError("plugin_owner_mismatch")
                return self._plugin_from_record(row)

    async def list_submissions(self) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            "SELECT * FROM market_submissions WHERE status = 'pending' ORDER BY created_at DESC"
        )
        return [self._submission_from_record(row) for row in rows]

    async def update_plugin_status(
        self,
        plugin_id: str,
        status: str,
        by_user_id: str | None,
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE market_plugins
                       SET status = $2,
                           moderated_by = $3,
                           metadata = CASE
                               WHEN $2 = 'listed'
                               THEN metadata - 'unlist_reason' - 'unlisted_at' - 'unlisted_by'
                               ELSE metadata
                           END,
                           listed_at = CASE WHEN $2 = 'listed' THEN now() ELSE listed_at END,
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    plugin_id,
                    status,
                    by_user_id,
                )
                if row and status != "pending":
                    await connection.execute(
                        """
                        UPDATE market_submissions
                           SET status = $2
                         WHERE plugin_id = $1
                           AND status = 'pending'
                        """,
                        plugin_id,
                        status,
                    )
        return self._plugin_from_record(row) if row else None

    async def unlist_plugin(
        self,
        plugin_id: str,
        by_user_id: str,
        reason: str,
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE market_plugins
                       SET status = 'unlisted',
                           moderated_by = $2,
                           metadata = metadata || $3::jsonb,
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    plugin_id,
                    by_user_id,
                    {
                        "unlist_reason": reason,
                        "unlisted_at": utc_now(),
                        "unlisted_by": by_user_id,
                    },
                )
                if row:
                    await connection.execute(
                        """
                        UPDATE market_submissions
                           SET status = 'unlisted'
                         WHERE plugin_id = $1
                           AND status = 'pending'
                        """,
                        plugin_id,
                    )
        return self._plugin_from_record(row) if row else None

    async def request_plugin_listing(
        self,
        plugin_id: str,
        user_id: str,
    ) -> dict[str, Any] | None:
        current = await self.get_plugin(plugin_id)
        if not current:
            return None
        payload = submission_payload_from_plugin(current)
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE market_plugins
                       SET status = 'pending',
                           moderated_by = NULL,
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    plugin_id,
                )
                existing_submission_id = await connection.fetchval(
                    """
                    SELECT id
                      FROM market_submissions
                     WHERE plugin_id = $1
                       AND status = 'pending'
                  ORDER BY created_at DESC
                     LIMIT 1
                    """,
                    plugin_id,
                )
                if existing_submission_id:
                    await connection.execute(
                        """
                        UPDATE market_submissions
                           SET user_id = $2,
                               payload = $3::jsonb
                         WHERE id = $1
                        """,
                        existing_submission_id,
                        user_id,
                        payload,
                    )
                else:
                    await connection.execute(
                        """
                        INSERT INTO market_submissions (id, plugin_id, user_id, payload, status)
                        VALUES ($1, $2, $3, $4::jsonb, 'pending')
                        """,
                        new_id("submission"),
                        plugin_id,
                        user_id,
                        payload,
                    )
        return self._plugin_from_record(row) if row else None

    @plugin_identity_write
    async def update_plugin_metadata(
        self,
        plugin_id: str,
        patch: dict[str, Any],
        *,
        cdn_observation: CdnObservation | None = None,
    ) -> dict[str, Any] | None:
        clean_patch = {key: value for key, value in patch.items() if value is not None}
        explicit_version_updated_at = _parse_utc_timestamp(
            clean_patch.pop("version_updated_at", None)
        )
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    "SELECT * FROM market_plugins WHERE id = $1 FOR UPDATE",
                    plugin_id,
                )
                if not row:
                    return None
                current = self._plugin_from_record(row)
                if current.get("hosting_mode") == "zip":
                    for field in ("name", "author"):
                        value = clean_patch.get(field)
                        if value and str(value) != str(current.get(field) or ""):
                            raise PluginIdentityConflict("纯 ZIP 插件的登记身份不能修改")
                if cdn_observation and not cdn_observation.matches(current):
                    return current
                if is_stale_observation(current, clean_patch, "github_sync_fetched_at"):
                    return current
                updated = {**current, **clean_patch, "updated_at": utc_now()}
                if "repo" in clean_patch:
                    prev_norm = str(current.get("normalized_repo") or "")
                    repo_provider, repo_external_id, normalized_repo = _canonical_repo_fields(
                        str(clean_patch["repo"]),
                        str(clean_patch.get("repo_provider") or ""),
                        str(clean_patch.get("repo_external_id") or ""),
                    )
                    if normalized_repo == prev_norm:
                        if "repo_provider" not in clean_patch and not repo_provider:
                            repo_provider = str(current.get("repo_provider") or "")
                        if "repo_external_id" not in clean_patch:
                            repo_external_id = str(current.get("repo_external_id") or "")
                    elif "version_updated_at_calibrated_version" not in clean_patch:
                        updated["version_updated_at_calibrated_version"] = ""
                else:
                    repo_provider, repo_external_id, normalized_repo = _canonical_repo_fields(
                        str(updated.get("repo") or ""),
                        str(updated.get("repo_provider") or ""),
                        str(updated.get("repo_external_id") or ""),
                    )
                updated["repo_provider"] = repo_provider
                updated["repo_external_id"] = repo_external_id
                updated["normalized_repo"] = normalized_repo
                metadata = {
                    key: value
                    for key, value in updated.items()
                    if key not in PLUGIN_COLUMN_KEYS
                    and key not in {"id", "created_at", "updated_at", "version_updated_at"}
                    and value is not None
                }
                row = await connection.fetchrow(
                    """
                    UPDATE market_plugins
                       SET name = $2,
                           display_name = $3,
                           desc_text = $4,
                           author = $5,
                           repo = $6,
                           repo_provider = $7,
                           repo_external_id = $8,
                           normalized_repo = $9,
                           tags = $10::jsonb,
                           social_link = $11,
                           owner_user_id = $12,
                           owner_github_login = $13,
                           owner_username = $14,
                           status = $15,
                           stars = $16,
                           likes = $17,
                           comments_count = $18,
                           moderated_by = $19,
                           repo_version = $20,
                           version_updated_at = CASE
                               WHEN $27::timestamptz IS NOT NULL THEN $27::timestamptz
                               WHEN NULLIF($20, '') IS NOT NULL
                                    AND market_plugins.repo_version IS DISTINCT FROM $20
                               THEN now()
                               ELSE market_plugins.version_updated_at
                           END,
                           category = $21,
                           category_source = $22,
                           suggested_category = $23,
                           category_confidence = $24,
                           category_reason = $25,
                           metadata = $26::jsonb,
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    plugin_id,
                    updated["name"],
                    updated["display_name"],
                    updated["desc"],
                    updated["author"],
                    updated["repo"],
                    repo_provider,
                    repo_external_id,
                    normalized_repo,
                    updated["tags"],
                    updated.get("social_link", ""),
                    updated["owner_user_id"],
                    updated["owner_github_login"],
                    updated.get("owner_username") or updated.get("owner_github_login") or "",
                    updated["status"],
                    int(updated.get("stars") or 0),
                    int(updated.get("likes") or 0),
                    int(updated.get("comments_count") or 0),
                    updated.get("moderated_by"),
                    updated.get("repo_version", ""),
                    updated.get("category") or "other",
                    updated.get("category_source") or "user",
                    updated.get("suggested_category", ""),
                    updated.get("category_confidence"),
                    updated.get("category_reason", ""),
                    metadata,
                    explicit_version_updated_at,
                )
                plugin = self._plugin_from_record(row)
                if cdn_observation and cdn_observation.version == plugin.get("repo_version"):
                    await CdnSubscriptions.queue_on_connection(
                        connection,
                        plugin,
                        cdn_observation.generation,
                        cdn_observation.source_target,
                    )
                return plugin

    async def add_comment(
        self,
        plugin_id: str,
        user_id: str,
        body: str,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    INSERT INTO market_comments (id, plugin_id, user_id, parent_id, body, likes)
                    VALUES ($1, $2, $3, $4, $5, 0)
                    RETURNING *
                    """,
                    new_id("comment"),
                    plugin_id,
                    user_id,
                    parent_id,
                    body,
                )
                await self._refresh_comments_count(connection, plugin_id)
                return self._comment_from_record(row)

    async def like_plugin(self, plugin_id: str, user_id: str) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                plugin = await connection.fetchrow(
                    "SELECT * FROM market_plugins WHERE id = $1 FOR UPDATE", plugin_id
                )
                if not plugin:
                    return None
                inserted = await connection.fetchval(
                    """
                    INSERT INTO market_plugin_likes (plugin_id, user_id)
                    VALUES ($1, $2)
                    ON CONFLICT DO NOTHING
                    RETURNING 1
                    """,
                    plugin_id,
                    user_id,
                )
                if inserted:
                    await connection.execute(
                        """
                        UPDATE market_plugins
                           SET likes = likes + 1, updated_at = now()
                         WHERE id = $1
                        """,
                        plugin_id,
                    )
                row = await connection.fetchrow(
                    "SELECT * FROM market_plugins WHERE id = $1", plugin_id
                )
                return {**self._plugin_from_record(row), "liked": True} if row else None

    async def unlike_plugin(self, plugin_id: str, user_id: str) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                plugin = await connection.fetchrow(
                    "SELECT * FROM market_plugins WHERE id = $1 FOR UPDATE", plugin_id
                )
                if not plugin:
                    return None
                deleted = await connection.fetchval(
                    """
                    DELETE FROM market_plugin_likes
                     WHERE plugin_id = $1 AND user_id = $2
                 RETURNING 1
                    """,
                    plugin_id,
                    user_id,
                )
                if deleted:
                    await connection.execute(
                        """
                        UPDATE market_plugins
                           SET likes = GREATEST(likes - 1, 0), updated_at = now()
                         WHERE id = $1
                        """,
                        plugin_id,
                    )
                row = await connection.fetchrow(
                    "SELECT * FROM market_plugins WHERE id = $1", plugin_id
                )
                return {**self._plugin_from_record(row), "liked": False} if row else None

    async def _fetch_comment_with_user(
        self,
        connection: ConnectionLike,
        comment_id: str,
    ) -> dict[str, Any] | None:
        row = await connection.fetchrow(
            """
            SELECT c.*,
                   u.public_username,
                   u.github_login,
                   u.github_name,
                   COALESCE(NULLIF(u.uploaded_avatar_url, ''), u.avatar_url, '') AS avatar_url,
                   u.internal_username,
                   u.role
              FROM market_comments c
         LEFT JOIN market_users u ON u.id = c.user_id
             WHERE c.id = $1
            """,
            comment_id,
        )
        return self._comment_from_record(row) if row else None

    async def like_comment(self, comment_id: str, user_id: str) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                comment = await connection.fetchrow(
                    "SELECT * FROM market_comments WHERE id = $1 AND deleted = false FOR UPDATE",
                    comment_id,
                )
                if not comment:
                    return None
                inserted = await connection.fetchval(
                    """
                    INSERT INTO market_comment_likes (comment_id, user_id)
                    VALUES ($1, $2)
                    ON CONFLICT DO NOTHING
                    RETURNING 1
                    """,
                    comment_id,
                    user_id,
                )
                if inserted:
                    await connection.execute(
                        "UPDATE market_comments SET likes = likes + 1 WHERE id = $1",
                        comment_id,
                    )
                item = await self._fetch_comment_with_user(connection, comment_id)
                return {**item, "liked": True} if item else None

    async def unlike_comment(self, comment_id: str, user_id: str) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                comment = await connection.fetchrow(
                    "SELECT * FROM market_comments WHERE id = $1 AND deleted = false FOR UPDATE",
                    comment_id,
                )
                if not comment:
                    return None
                deleted = await connection.fetchval(
                    """
                    DELETE FROM market_comment_likes
                     WHERE comment_id = $1 AND user_id = $2
                 RETURNING 1
                    """,
                    comment_id,
                    user_id,
                )
                if deleted:
                    await connection.execute(
                        "UPDATE market_comments SET likes = GREATEST(likes - 1, 0) WHERE id = $1",
                        comment_id,
                    )
                item = await self._fetch_comment_with_user(connection, comment_id)
                return {**item, "liked": False} if item else None

    async def delete_comment(self, comment_id: str, by_user_id: str) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE market_comments
                       SET deleted = true, deleted_by = $2, deleted_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    comment_id,
                    by_user_id,
                )
                if row:
                    await connection.execute(
                        """
                        UPDATE market_comments
                           SET deleted = true, deleted_by = $2, deleted_at = now()
                         WHERE parent_id = $1 AND deleted = false
                        """,
                        comment_id,
                        by_user_id,
                    )
                    await self._refresh_comments_count(connection, row["plugin_id"])
                return self._comment_from_record(row) if row else None

    async def mute_user(
        self,
        user_id: str,
        muted_until: str,
        by_user_id: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            UPDATE market_users
               SET muted_until = $2::timestamptz,
                   muted_by = $3,
                   muted_reason = $4,
                   updated_at = now()
             WHERE id = $1
         RETURNING *
            """,
            user_id,
            _pg_timestamp(muted_until),
            by_user_id,
            reason,
        )
        return self._user_from_record(row) if row else None

    async def unmute_user(self, user_id: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            UPDATE market_users
               SET muted_until = NULL,
                   muted_by = NULL,
                   muted_reason = '',
                   updated_at = now()
             WHERE id = $1
         RETURNING *
            """,
            user_id,
        )
        return self._user_from_record(row) if row else None

    async def update_user_role(self, user_id: str, role: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            UPDATE market_users
               SET role = $2, updated_at = now()
             WHERE id = $1
         RETURNING *
            """,
            user_id,
            normalize_role(role).value,
        )
        return self._user_from_record(row) if row else None

    async def set_user_uploaded_avatar(
        self,
        user_id: str,
        *,
        url: str,
        profile_id: str,
        object_id: str,
        sha256: str,
        expected_object_id: str,
    ) -> dict[str, Any] | None:
        # The WHERE clause is the compare-and-set: a concurrent upload that already moved the
        # pointer makes this no-op return None instead of overwriting the newer avatar.
        row = await self._pool().fetchrow(
            """
            UPDATE market_users
               SET uploaded_avatar_url = $3,
                   uploaded_avatar_profile_id = $4,
                   uploaded_avatar_object_id = $5,
                   uploaded_avatar_sha256 = $6,
                   uploaded_avatar_updated_at = now(),
                   updated_at = now()
             WHERE id = $1
               AND COALESCE(uploaded_avatar_object_id, '') = $2
         RETURNING *
            """,
            user_id,
            expected_object_id,
            url,
            profile_id,
            object_id,
            sha256,
        )
        return self._user_from_record(row) if row else None

    async def clear_user_uploaded_avatar(
        self,
        user_id: str,
        *,
        expected_object_id: str,
    ) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            UPDATE market_users
               SET uploaded_avatar_url = '',
                   uploaded_avatar_profile_id = '',
                   uploaded_avatar_object_id = '',
                   uploaded_avatar_sha256 = '',
                   uploaded_avatar_updated_at = NULL,
                   updated_at = now()
             WHERE id = $1
               AND COALESCE(uploaded_avatar_object_id, '') = $2
         RETURNING *
            """,
            user_id,
            expected_object_id,
        )
        return self._user_from_record(row) if row else None

    @plugin_identity_write
    async def delete_user(
        self,
        user_id: str,
        replacement_user_id: str,
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                target = await connection.fetchrow(
                    "SELECT * FROM market_users WHERE id = $1 FOR UPDATE",
                    user_id,
                )
                if not target:
                    return None
                await self._check_pg_retained_installations(connection, user_id)
                session_rows = await connection.fetch(
                    """
                    SELECT token_hash
                      FROM market_user_sessions
                     WHERE user_id = $1 AND revoked_at IS NULL
                    """,
                    user_id,
                )
                revoked_hashes = [
                    str(row["token_hash"]) for row in session_rows if row["token_hash"]
                ]
                await connection.execute(
                    """
                    UPDATE market_plugins
                       SET owner_user_id = $2,
                           updated_at = now()
                     WHERE owner_user_id = $1
                    """,
                    user_id,
                    replacement_user_id,
                )
                await connection.execute(
                    "UPDATE market_plugins SET moderated_by = NULL WHERE moderated_by = $1",
                    user_id,
                )
                await connection.execute(
                    "UPDATE market_comments SET deleted_by = NULL WHERE deleted_by = $1",
                    user_id,
                )
                await connection.execute(
                    "UPDATE market_users SET muted_by = NULL WHERE muted_by = $1",
                    user_id,
                )
                await connection.execute(
                    """
                    UPDATE market_git_repository_bindings
                       SET user_id = $2,
                           credential_ref = CASE WHEN revoked_at IS NULL THEN '' ELSE credential_ref END,
                           binding_generation = CASE
                               WHEN revoked_at IS NULL THEN binding_generation + 1
                               ELSE binding_generation
                           END,
                           updated_at = now()
                     WHERE user_id = $1
                    """,
                    user_id,
                    replacement_user_id,
                )
                await connection.execute("DELETE FROM market_users WHERE id = $1", user_id)
                await connection.execute(
                    """
                    UPDATE market_comments c
                       SET likes = counts.total
                      FROM (
                          SELECT c.id, count(cl.comment_id)::integer AS total
                            FROM market_comments c
                       LEFT JOIN market_comment_likes cl ON cl.comment_id = c.id
                        GROUP BY c.id
                      ) counts
                     WHERE c.id = counts.id
                    """
                )
                await connection.execute(
                    """
                    UPDATE market_plugins p
                       SET likes = counts.likes,
                           comments_count = counts.comments_count,
                           updated_at = now()
                      FROM (
                          SELECT p.id,
                                 count(DISTINCT pl.user_id)::integer AS likes,
                                 count(DISTINCT c.id)::integer AS comments_count
                            FROM market_plugins p
                       LEFT JOIN market_plugin_likes pl ON pl.plugin_id = p.id
                       LEFT JOIN market_comments c
                              ON c.plugin_id = p.id
                             AND c.deleted = false
                        GROUP BY p.id
                      ) counts
                     WHERE p.id = counts.id
                    """
                )
        await self._best_effort_purge_user_oauth_caches(user_id, revoked_hashes)
        return self._user_from_record(target)

    async def update_user_profile(
        self,
        user_id: str,
        profile: dict[str, Any],
    ) -> dict[str, Any] | None:
        values = {key: profile[key] for key in USER_PROFILE_FIELDS if key in profile}
        if not values:
            return await self.get_user_by_id(user_id)
        args: list[Any] = [user_id]
        set_clauses: list[str] = []
        for key, value in values.items():
            args.append(value)
            set_clauses.append(f"{key} = ${len(args)}")
        row = await self._pool().fetchrow(
            f"""
            UPDATE market_users
               SET {", ".join(set_clauses)},
                   updated_at = now()
             WHERE id = $1
         RETURNING *
            """,
            *args,
        )
        return self._user_from_record(row) if row else None

    @plugin_identity_write
    async def merge_user_into_user(
        self, from_user_id: str, to_user_id: str
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                source = await connection.fetchrow(
                    "SELECT * FROM market_users WHERE id = $1 FOR UPDATE",
                    from_user_id,
                )
                target = await connection.fetchrow(
                    "SELECT * FROM market_users WHERE id = $1 FOR UPDATE",
                    to_user_id,
                )
                if not source or not target:
                    return self._user_from_record(target) if target else None
                await self._check_pg_retained_installations(connection, from_user_id)

                await connection.execute(
                    """
                    UPDATE market_plugins
                       SET owner_user_id = $2, updated_at = now()
                     WHERE owner_user_id = $1
                    """,
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "UPDATE market_plugins SET moderated_by = $2 WHERE moderated_by = $1",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    """WITH deleted AS (
                           DELETE FROM market_submissions source
                           WHERE source.user_id = $1
                             AND source.status = 'processing'
                             AND source.plugin_id IS NULL
                             AND btrim(source.idempotency_key) <> ''
                             AND EXISTS (
                                 SELECT 1 FROM market_submissions target
                                 WHERE target.user_id = $2
                                   AND target.idempotency_key = source.idempotency_key
                             )
                           RETURNING payload->>'quarantine_key' AS quarantine_key
                       )
                       INSERT INTO zip_quarantine_cleanup (quarantine_key, purpose)
                       SELECT quarantine_key, 'quarantine'
                       FROM deleted
                       WHERE COALESCE(btrim(quarantine_key), '') <> ''
                       ON CONFLICT DO NOTHING""",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    """UPDATE market_submissions source
                       SET idempotency_key = ''
                       WHERE source.user_id = $1
                         AND source.plugin_id IS NOT NULL
                         AND btrim(source.idempotency_key) <> ''
                         AND EXISTS (
                             SELECT 1 FROM market_submissions target
                             WHERE target.user_id = $2
                               AND target.idempotency_key = source.idempotency_key
                         )""",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "UPDATE market_submissions SET user_id = $2 WHERE user_id = $1",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "UPDATE market_comments SET user_id = $2 WHERE user_id = $1",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "UPDATE market_comments SET deleted_by = $2 WHERE deleted_by = $1",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "UPDATE market_users SET muted_by = $2 WHERE muted_by = $1",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "UPDATE market_announcements SET author_user_id = $2 WHERE author_user_id = $1",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "UPDATE market_notifications SET user_id = $2 WHERE user_id = $1",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "UPDATE market_api_keys SET user_id = $2 WHERE user_id = $1",
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    """
                    UPDATE market_oauth_identities
                       SET user_id = $2, updated_at = now()
                     WHERE user_id = $1
                    """,
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    """
                    UPDATE market_oauth_credentials
                       SET user_id = $2, updated_at = now()
                     WHERE user_id = $1
                    """,
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    """
                    UPDATE market_git_repository_bindings
                       SET user_id = $2, updated_at = now()
                     WHERE user_id = $1
                    """,
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    """
                    INSERT INTO market_plugin_likes (plugin_id, user_id, created_at)
                    SELECT plugin_id, $2, min(created_at)
                      FROM market_plugin_likes
                     WHERE user_id = $1
                       AND NOT EXISTS (
                           SELECT 1 FROM market_plugin_likes existing
                            WHERE existing.plugin_id = market_plugin_likes.plugin_id
                              AND existing.user_id = $2
                       )
                  GROUP BY plugin_id
                    """,
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "DELETE FROM market_plugin_likes WHERE user_id = $1", from_user_id
                )
                await connection.execute(
                    """
                    UPDATE market_plugins p
                       SET likes = counts.total
                      FROM (
                          SELECT plugin_id, count(*)::integer AS total
                            FROM market_plugin_likes
                        GROUP BY plugin_id
                      ) counts
                     WHERE p.id = counts.plugin_id
                    """
                )
                await connection.execute(
                    """
                    INSERT INTO market_comment_likes (comment_id, user_id, created_at)
                    SELECT comment_id, $2, min(created_at)
                      FROM market_comment_likes
                     WHERE user_id = $1
                       AND NOT EXISTS (
                           SELECT 1 FROM market_comment_likes existing
                            WHERE existing.comment_id = market_comment_likes.comment_id
                              AND existing.user_id = $2
                       )
                  GROUP BY comment_id
                    """,
                    from_user_id,
                    to_user_id,
                )
                await connection.execute(
                    "DELETE FROM market_comment_likes WHERE user_id = $1", from_user_id
                )
                await connection.execute(
                    """
                    UPDATE market_comments c
                       SET likes = counts.total
                      FROM (
                          SELECT comment_id, count(*)::integer AS total
                            FROM market_comment_likes
                        GROUP BY comment_id
                      ) counts
                     WHERE c.id = counts.comment_id
                    """
                )
                # Keep the custom avatar when only the source account had one.
                await connection.execute(
                    """
                    UPDATE market_users
                       SET uploaded_avatar_url = source.uploaded_avatar_url,
                           uploaded_avatar_profile_id = source.uploaded_avatar_profile_id,
                           uploaded_avatar_object_id = source.uploaded_avatar_object_id,
                           uploaded_avatar_sha256 = source.uploaded_avatar_sha256,
                           uploaded_avatar_updated_at = source.uploaded_avatar_updated_at,
                           updated_at = now()
                      FROM (SELECT * FROM market_users WHERE id = $1) AS source
                     WHERE market_users.id = $2
                       AND COALESCE(market_users.uploaded_avatar_object_id, '') = ''
                    """,
                    from_user_id,
                    to_user_id,
                )
                # Keep the personal bio when only the source account had one.
                await connection.execute(
                    """
                    UPDATE market_users
                       SET bio = source.bio,
                           updated_at = now()
                      FROM (SELECT bio FROM market_users WHERE id = $1) AS source
                     WHERE market_users.id = $2
                       AND btrim(COALESCE(market_users.bio, '')) = ''
                       AND btrim(COALESCE(source.bio, '')) <> ''
                    """,
                    from_user_id,
                    to_user_id,
                )
                await connection.execute("DELETE FROM market_users WHERE id = $1", from_user_id)
                refreshed_target = await connection.fetchrow(
                    "SELECT * FROM market_users WHERE id = $1",
                    to_user_id,
                )
                return self._user_from_record(refreshed_target or target)

    async def publish_announcement(
        self,
        title: str,
        body: str,
        author_user_id: str,
    ) -> dict[str, Any]:
        row = await self._pool().fetchrow(
            """
            INSERT INTO market_announcements (id, title, body, author_user_id)
            VALUES ($1, $2, $3, $4)
            RETURNING *
            """,
            new_id("announcement"),
            title,
            body,
            author_user_id,
        )
        return self._announcement_from_record(row)

    async def update_announcement(
        self,
        announcement_id: str,
        *,
        title: str | None = None,
        body: str | None = None,
        expected_updated_at: str | None = None,
    ) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            UPDATE market_announcements
            SET title = COALESCE($2, title),
                body = COALESCE($3, body),
                updated_at = now()
            WHERE id = $1
              AND ($4::text IS NULL OR updated_at = $4::timestamptz)
            RETURNING *
            """,
            announcement_id,
            title,
            body,
            expected_updated_at,
        )
        if row is None and expected_updated_at is not None:
            exists = await self._pool().fetchval(
                "SELECT EXISTS(SELECT 1 FROM market_announcements WHERE id = $1)",
                announcement_id,
            )
            if exists:
                raise AnnouncementConflict("Announcement was updated by another administrator")
        return self._announcement_from_record(row) if row is not None else None

    async def delete_announcement(self, announcement_id: str) -> bool:
        row = await self._pool().fetchrow(
            "DELETE FROM market_announcements WHERE id = $1 RETURNING id",
            announcement_id,
        )
        return row is not None

    async def list_announcements(self) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            "SELECT * FROM market_announcements ORDER BY created_at DESC"
        )
        return [self._announcement_from_record(row) for row in rows]

    async def create_notification(
        self,
        user_id: str,
        title: str,
        body: str,
        notification_type: str = "system",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = await self._pool().fetchrow(
            """
            INSERT INTO market_notifications (id, user_id, type, title, body, metadata)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb)
            RETURNING *
            """,
            new_id("notification"),
            user_id,
            notification_type,
            title,
            body,
            metadata or {},
        )
        return self._notification_from_record(row)

    async def create_notification_once(
        self,
        user_id: str,
        title: str,
        body: str,
        notification_type: str,
        metadata: dict[str, Any],
        dedupe_key: str,
    ) -> dict[str, Any]:
        async with self._pool().acquire() as connection:
            row = await connection.fetchrow(
                """
                INSERT INTO market_notifications (
                    id, user_id, type, title, body, metadata, dedupe_key
                )
                VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)
                ON CONFLICT DO NOTHING
                RETURNING *
                """,
                new_id("notification"),
                user_id,
                notification_type,
                title,
                body,
                metadata,
                dedupe_key,
            )
            if row is None:
                row = await connection.fetchrow(
                    "SELECT * FROM market_notifications WHERE dedupe_key = $1",
                    dedupe_key,
                )
            if row is None:
                raise RuntimeError("notification_deduplication_failed")
            return self._notification_from_record(row)

    async def list_notifications(
        self,
        user_id: str,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            SELECT * FROM market_notifications
             WHERE user_id = $1
          ORDER BY created_at DESC
             LIMIT $2 OFFSET $3
            """,
            user_id,
            limit,
            offset,
        )
        return [self._notification_from_record(row) for row in rows]

    async def count_notifications(self, user_id: str) -> int:
        return int(
            await self._pool().fetchval(
                "SELECT count(*) FROM market_notifications WHERE user_id = $1",
                user_id,
            )
            or 0
        )

    async def count_unread_notifications(self, user_id: str) -> int:
        return int(
            await self._pool().fetchval(
                """
                SELECT count(*) FROM market_notifications
                 WHERE user_id = $1
                   AND read = false
                """,
                user_id,
            )
            or 0
        )

    async def mark_notifications_read(self, user_id: str) -> int:
        result = await self._pool().execute(
            """
            UPDATE market_notifications
               SET read = true
             WHERE user_id = $1
               AND read = false
            """,
            user_id,
        )
        return int(result.rsplit(" ", 1)[-1])

    async def delete_notifications(
        self,
        user_id: str,
        notification_ids: list[str] | None = None,
    ) -> int:
        if notification_ids is not None:
            ids = [str(item) for item in notification_ids if str(item)]
            if not ids:
                return 0
            result = await self._pool().execute(
                """
                DELETE FROM market_notifications
                 WHERE user_id = $1
                   AND id = ANY($2::text[])
                """,
                user_id,
                ids,
            )
            return int(result.rsplit(" ", 1)[-1])
        result = await self._pool().execute(
            "DELETE FROM market_notifications WHERE user_id = $1",
            user_id,
        )
        return int(result.rsplit(" ", 1)[-1])

    async def issue_api_key(
        self,
        name: str,
        user_id: str,
        scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        row = await self._pool().fetchrow(
            """
            INSERT INTO market_api_keys (id, name, user_id, scopes, key)
            VALUES ($1, $2, $3, $4::jsonb, $5)
            RETURNING *
            """,
            new_id("apikey"),
            name,
            user_id,
            scopes or ["market:read"],
            generate_access_key(),
        )
        return self._api_key_from_record(row)

    async def list_api_keys(self) -> list[dict[str, Any]]:
        rows = await self._pool().fetch("SELECT * FROM market_api_keys ORDER BY created_at DESC")
        return [self._api_key_from_record(row) for row in rows]

    async def list_api_keys_for_user(self, user_id: str) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            "SELECT * FROM market_api_keys WHERE user_id = $1 ORDER BY created_at DESC",
            user_id,
        )
        return [self._api_key_from_record(row) for row in rows]

    async def delete_api_key(self, user_id: str, key_id: str) -> int:
        result = await self._pool().execute(
            "DELETE FROM market_api_keys WHERE id = $1 AND user_id = $2",
            key_id,
            user_id,
        )
        return int(result.rsplit(" ", 1)[-1])

    async def list_options(self) -> dict[str, str]:
        rows = await self._pool().fetch("SELECT option_key, option_value FROM market_options")
        return {str(row["option_key"]): str(row["option_value"]) for row in rows}

    async def upsert_options(self, values: dict[str, str]) -> dict[str, str]:
        if not values:
            return await self.list_options()
        rows = [(str(key), str(value)) for key, value in values.items()]
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                await connection.executemany(
                    """
                    INSERT INTO market_options (option_key, option_value)
                    VALUES ($1, $2)
                    ON CONFLICT (option_key) DO UPDATE
                       SET option_value = EXCLUDED.option_value,
                           updated_at = now()
                    """,
                    rows,
                )
        return await self.list_options()

    _RESERVE_CHALLENGE_LUA = """
    local key = KEYS[1]
    local expected_purpose = ARGV[1]
    local expected_digest = ARGV[2]
    local max_attempts = tonumber(ARGV[3])
    if redis.call('EXISTS', key) == 0 then
        return {'not_found', ''}
    end
    local purpose = redis.call('HGET', key, 'purpose')
    if purpose ~= expected_purpose then
        return {'wrong_purpose', ''}
    end
    local state = redis.call('HGET', key, 'state')
    if state ~= 'pending' then
        return {'in_progress', ''}
    end
    local attempts = tonumber(redis.call('HGET', key, 'attempts') or '0')
    if attempts >= max_attempts then
        redis.call('DEL', key)
        return {'too_many_attempts', ''}
    end
    local actual_digest = redis.call('HGET', key, 'code_digest')
    if actual_digest ~= expected_digest then
        attempts = redis.call('HINCRBY', key, 'attempts', 1)
        if attempts >= max_attempts then
            redis.call('DEL', key)
            return {'too_many_attempts', ''}
        end
        return {'invalid_code', ''}
    end
    redis.call('HSET', key, 'state', 'in_progress')
    local payload = redis.call('HGET', key, 'payload')
    return {'ok', payload or '{}'}
    """

    async def _best_effort_delete_github_authorization(self, token_hash: str) -> None:
        if not token_hash or self.redis is None:
            return
        try:
            await self.delete_github_authorization(token_hash)
        except RedisError as exc:
            LOGGER.warning("Failed to clear GitHub OAuth session cache: %s", exc)

    async def _best_effort_redis_delete(self, *keys: str) -> int:
        if self.redis is None:
            return 0
        deleted = 0
        for key in keys:
            if not key:
                continue
            try:
                deleted += int(await self.redis.delete(key))
            except RedisError as exc:
                LOGGER.warning("Failed to delete Redis key %s: %s", key, exc)
        return deleted

    async def _best_effort_purge_user_oauth_caches(
        self,
        user_id: str,
        token_hashes: list[str],
    ) -> None:
        for token_hash in token_hashes:
            await self._best_effort_delete_github_authorization(token_hash)
        if self.redis is None:
            return
        try:
            latest_ref = await self.get_latest_github_authorization(user_id)
            if latest_ref:
                await self.delete_github_authorization(latest_ref)
            await self.redis.delete(f"astrbot_market:github_oauth_user:{user_id}")
        except RedisError as exc:
            LOGGER.warning("Failed to clear user GitHub OAuth cache: %s", exc)

    async def create_session(
        self,
        user_id: str,
        token: str | None = None,
        *,
        trusted: bool = False,
        ttl_seconds: int | None = None,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict[str, Any]:
        raw_token = token or f"sess_{secrets.token_urlsafe(24)}"
        token_hash = hash_session_token(raw_token)
        effective_ttl = max(
            1,
            int(ttl_seconds if ttl_seconds is not None else self.session_ttl_seconds),
        )
        now_dt = datetime.now(UTC)
        expires_dt = now_dt + timedelta(seconds=effective_ttl)
        clean_ua = str(user_agent or "").strip()[:MAX_USER_AGENT_LENGTH]
        clean_ip = str(ip_address or "").strip()[:MAX_IP_ADDRESS_LENGTH]
        session_id = new_id("sess")
        device_label = parse_device_label(clean_ua)
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                user_row = await connection.fetchrow(
                    "SELECT session_version FROM market_users WHERE id = $1 FOR SHARE",
                    user_id,
                )
                session_version = int((user_row or {}).get("session_version") or 1)
                await connection.execute(
                    """
                    DELETE FROM market_user_sessions
                     WHERE user_id = $1
                       AND (expires_at <= now() OR revoked_at IS NOT NULL)
                    """,
                    user_id,
                )
                row = await connection.fetchrow(
                    """
                    INSERT INTO market_user_sessions (
                        id, user_id, token_hash, trusted, session_version,
                        device_label, user_agent, ip_address,
                        created_at, last_seen_at, expires_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $9, $10)
                    RETURNING *
                    """,
                    session_id,
                    user_id,
                    token_hash,
                    bool(trusted),
                    session_version,
                    device_label,
                    clean_ua,
                    clean_ip,
                    now_dt,
                    expires_dt,
                )
        session = self._session_from_record(row)
        return {**session, "token": raw_token, "max_age_seconds": effective_ttl}

    async def _migrate_legacy_redis_session(
        self,
        token: str,
        now_dt: datetime,
        *,
        read_only: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if self.redis is None:
            return None
        legacy_key = self._legacy_session_key(token)
        try:
            legacy_payload = await self.redis.get(legacy_key)
        except RedisError as exc:
            LOGGER.warning("Legacy Redis session lookup failed: %s", exc)
            return None
        if not legacy_payload:
            return None

        session = self._normalize_session_record(parse_json(legacy_payload))
        session["token_hash"] = hash_session_token(token)
        if self._is_session_expired(session, now_dt):
            if not read_only:
                await self._best_effort_redis_delete(legacy_key)
                await self._best_effort_delete_github_authorization(session["token_hash"])
            return None

        user = await self.get_user_by_id(session["user_id"])
        if not user:
            if not read_only:
                await self._best_effort_redis_delete(legacy_key)
            return None
        expected_version = int(user.get("session_version") or 1)
        if int(session.get("session_version") or 1) != expected_version:
            if not read_only:
                await self._best_effort_redis_delete(legacy_key)
                await self._best_effort_delete_github_authorization(session["token_hash"])
            return None

        if self.pool is not None and not read_only:
            created_dt = _parse_utc_timestamp(session.get("created_at")) or now_dt
            last_seen_dt = _parse_utc_timestamp(session.get("last_seen_at")) or created_dt
            expires_dt = self._session_expires_at_dt(session) or (
                created_dt + timedelta(seconds=self.session_ttl_seconds)
            )
            await self.pool.execute(
                """
                INSERT INTO market_user_sessions (
                    id, user_id, token_hash, trusted, session_version,
                    device_label, user_agent, ip_address,
                    created_at, last_seen_at, expires_at
                )
                VALUES ($1, $2, $3, false, $4, $5, $6, $7, $8, $9, $10)
                ON CONFLICT (token_hash) DO NOTHING
                """,
                session["id"],
                session["user_id"],
                session["token_hash"],
                int(session.get("session_version") or 1),
                session["device_label"],
                session["user_agent"],
                session["ip_address"],
                created_dt,
                last_seen_dt,
                expires_dt,
            )
            await self._best_effort_redis_delete(legacy_key)
            row = await self.pool.fetchrow(
                """
                SELECT to_jsonb(s) AS session_row,
                       to_jsonb(u) AS user_row
                  FROM market_user_sessions s
                  JOIN market_users u ON u.id = s.user_id
                 WHERE s.token_hash = $1
                   AND s.revoked_at IS NULL
                """,
                session["token_hash"],
            )
            if not row:
                return None
            persisted = self._normalize_session_record(serialize_value(row["session_row"]))
            persisted_user = self._normalize_user(serialize_value(row["user_row"]))
            if self._is_session_expired(persisted, now_dt) or int(
                persisted.get("session_version") or 1
            ) != int(persisted_user.get("session_version") or 1):
                await self.revoke_session(token)
                return None
            return (persisted, persisted_user)

        return (session, user)

    async def _load_active_session_by_token(
        self, token: str, *, read_only: bool = False
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        token_hash = hash_session_token(token)
        now_dt = datetime.now(UTC)
        if self.pool is None:
            return None
        row = await self.pool.fetchrow(
            """
            SELECT to_jsonb(s) AS session_row,
                   to_jsonb(u) AS user_row
              FROM market_user_sessions s
         LEFT JOIN market_users u ON u.id = s.user_id
             WHERE s.token_hash = $1
            """,
            token_hash,
        )
        if row is None:
            return await self._migrate_legacy_redis_session(token, now_dt, read_only=read_only)
        session_row = row["session_row"]
        if session_row.get("revoked_at") is not None or row["user_row"] is None:
            return None
        session = self._normalize_session_record(serialize_value(session_row))
        user = self._normalize_user(serialize_value(row["user_row"]))
        expected_version = int(user.get("session_version") or 1)
        if (
            self._is_session_expired(session, now_dt)
            or int(session.get("session_version") or 1) != expected_version
        ):
            if not read_only:
                await self.revoke_session(token)
            return None
        return (session, user)

    async def get_session_by_token(self, token: str) -> dict[str, Any] | None:
        loaded = await self._load_active_session_by_token(token)
        if not loaded:
            return None
        session, _user = loaded
        return deepcopy(session)

    async def get_user_by_session(
        self, token: str, *, read_only: bool = False
    ) -> dict[str, Any] | None:
        loaded = await self._load_active_session_by_token(token, read_only=read_only)
        if not loaded:
            return None
        session, user = loaded
        if read_only:
            return user
        now_dt = datetime.now(UTC)
        seen_dt = _parse_utc_timestamp(session.get("last_seen_at"))
        stale = (
            seen_dt is None or (now_dt - seen_dt).total_seconds() >= SESSION_LAST_SEEN_SYNC_SECONDS
        )
        if stale and self.pool is not None and session.get("id"):
            result = await self.pool.execute(
                """
                UPDATE market_user_sessions
                   SET last_seen_at = $2
                 WHERE id = $1 AND revoked_at IS NULL
                """,
                session["id"],
                now_dt,
            )
            if result == "UPDATE 0":
                return None
        return user

    async def list_user_sessions(self, user_id: str) -> list[dict[str, Any]]:
        user = await self.get_user_by_id(user_id)
        if not user:
            return []
        expected_version = int(user.get("session_version") or 1)
        rows = await self._pool().fetch(
            """
            SELECT *
              FROM market_user_sessions
             WHERE user_id = $1
               AND revoked_at IS NULL
               AND expires_at > now()
               AND session_version = $2
          ORDER BY last_seen_at DESC, created_at DESC
            """,
            user_id,
            expected_version,
        )
        return [self._session_from_record(row) for row in rows]

    async def revoke_session(self, token: str) -> bool:
        token_hash = hash_session_token(token)
        updated_pg = False
        if self.pool is not None:
            result = await self.pool.execute(
                """
                UPDATE market_user_sessions
                   SET revoked_at = now()
                 WHERE token_hash = $1 AND revoked_at IS NULL
                """,
                token_hash,
            )
            updated_pg = result != "UPDATE 0"
        await self._best_effort_delete_github_authorization(token_hash)
        deleted_redis = await self._best_effort_redis_delete(self._legacy_session_key(token))
        return bool(updated_pg or deleted_redis)

    async def revoke_user_session(self, user_id: str, session_id: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            UPDATE market_user_sessions
               SET revoked_at = now()
             WHERE id = $1 AND user_id = $2 AND revoked_at IS NULL
         RETURNING *
            """,
            session_id,
            user_id,
        )
        if not row:
            return None
        session = self._session_from_record(row)
        await self._best_effort_delete_github_authorization(str(session.get("token_hash") or ""))
        return session

    async def revoke_other_user_sessions(self, user_id: str, keep_token: str) -> int:
        user = await self.get_user_by_id(user_id)
        if not user:
            return 0
        expected_version = int(user.get("session_version") or 1)
        keep_hash = hash_session_token(keep_token) if keep_token else ""
        rows = await self._pool().fetch(
            """
            UPDATE market_user_sessions
               SET revoked_at = now()
             WHERE user_id = $1
               AND revoked_at IS NULL
               AND token_hash <> $2
               AND expires_at > now()
               AND session_version = $3
         RETURNING token_hash
            """,
            user_id,
            keep_hash,
            expected_version,
        )
        for row in rows:
            await self._best_effort_delete_github_authorization(str(row["token_hash"] or ""))
        return len(rows)

    async def revoke_all_user_sessions(self, user_id: str) -> int:
        revoked_hashes: list[str] = []
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE market_users
                       SET session_version = session_version + 1,
                           updated_at = now()
                     WHERE id = $1
                 RETURNING session_version
                    """,
                    user_id,
                )
                if not row:
                    return 0
                revoked_rows = await connection.fetch(
                    """
                    UPDATE market_user_sessions
                       SET revoked_at = now()
                     WHERE user_id = $1
                       AND revoked_at IS NULL
                       AND session_version < $2
                 RETURNING token_hash
                    """,
                    user_id,
                    int(row["session_version"]),
                )
                revoked_hashes = [
                    str(item["token_hash"]) for item in revoked_rows if item.get("token_hash")
                ]
        await self._best_effort_purge_user_oauth_caches(user_id, revoked_hashes)
        return max(1, len(revoked_hashes))

    async def save_email_challenge(
        self, challenge_id: str, record: dict[str, Any], ttl_seconds: int
    ) -> None:
        key = f"astrbot_market:email_challenge:{challenge_id}"
        mapping = {
            "purpose": str(record["purpose"]),
            "email": str(record.get("email") or ""),
            "salt": str(record["salt"]),
            "code_digest": str(record["code_digest"]),
            "state": str(record.get("state") or "pending"),
            "attempts": str(int(record.get("attempts") or 0)),
            "payload": serialize_json(record.get("payload") or {}),
        }
        pipe = self._redis().pipeline()
        pipe.hset(key, mapping=mapping)
        pipe.expire(key, max(1, int(ttl_seconds)))
        await pipe.execute()

    async def get_email_challenge_salt(self, challenge_id: str) -> str | None:
        key = f"astrbot_market:email_challenge:{challenge_id}"
        value = await _redis_call(self._redis().hget, key, "salt")
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        return str(value) if value else None

    async def reserve_email_challenge(
        self,
        challenge_id: str,
        purpose: str,
        expected_digest: str,
        max_attempts: int,
    ) -> tuple[str, dict[str, Any] | None]:
        key = f"astrbot_market:email_challenge:{challenge_id}"
        result = await _redis_call(
            self._redis().eval,
            self._RESERVE_CHALLENGE_LUA,
            1,
            key,
            purpose,
            expected_digest,
            str(int(max_attempts)),
        )
        status = result[0].decode("utf-8") if isinstance(result[0], bytes) else str(result[0])
        raw_payload = (
            result[1].decode("utf-8") if isinstance(result[1], bytes) else str(result[1] or "")
        )
        if status == "ok":
            return ("ok", parse_json(raw_payload) if raw_payload else {})
        return (status, None)

    async def release_email_challenge(self, challenge_id: str) -> None:
        key = f"astrbot_market:email_challenge:{challenge_id}"
        if await _redis_call(self._redis().hget, key, "state") == "in_progress":
            await _redis_call(self._redis().hset, key, "state", "pending")

    async def delete_email_challenge(self, challenge_id: str) -> None:
        await _redis_call(self._redis().delete, f"astrbot_market:email_challenge:{challenge_id}")

    async def get_rate_limit_count(self, key: str) -> int:
        value = await _redis_call(self._redis().get, f"astrbot_market:rl:{key}")
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    async def increment_rate_limit(self, key: str, ttl_seconds: int) -> int:
        redis_key = f"astrbot_market:rl:{key}"
        count = int(await _redis_call(self._redis().incr, redis_key))
        if count == 1:
            await _redis_call(self._redis().expire, redis_key, max(1, int(ttl_seconds)))
        return count

    async def reserve_rate_limit(self, key: str, limit: int, ttl_seconds: int) -> bool:
        redis_key = f"astrbot_market:rl:{key}"
        result = await _redis_call(
            self._redis().eval,
            """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
if current >= tonumber(ARGV[1]) then
    return 0
end
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 1
            """,
            1,
            redis_key,
            str(int(limit)),
            str(max(1, int(ttl_seconds))),
        )
        return bool(result)

    async def decrement_rate_limit(self, key: str) -> None:
        await _redis_call(
            self._redis().eval,
            """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
if current > 0 then
    return redis.call('DECR', KEYS[1])
end
return 0
            """,
            1,
            f"astrbot_market:rl:{key}",
        )

    async def check_and_set_cooldown(self, key: str, ttl_seconds: int) -> int:
        redis_key = f"astrbot_market:cd:{key}"
        acquired = await _redis_call(
            self._redis().set,
            redis_key,
            "1",
            ex=max(1, int(ttl_seconds)),
            nx=True,
        )
        if acquired:
            return 0
        ttl = int(await _redis_call(self._redis().ttl, redis_key) or 1)
        return max(1, ttl)

    async def clear_cooldown(self, key: str) -> None:
        await _redis_call(self._redis().delete, f"astrbot_market:cd:{key}")

    async def set_github_authorization(
        self, reference: str, ciphertext: str, ttl_seconds: int
    ) -> None:
        await _redis_call(
            self._redis().set,
            f"astrbot_market:github_oauth:{reference}",
            ciphertext,
            ex=ttl_seconds,
        )

    async def get_github_authorization(self, reference: str) -> str | None:
        value = await _redis_call(self._redis().get, f"astrbot_market:github_oauth:{reference}")
        return value.decode() if isinstance(value, bytes) else value

    async def delete_github_authorization(self, reference: str) -> None:
        await _redis_call(self._redis().delete, f"astrbot_market:github_oauth:{reference}")

    async def set_latest_github_authorization(
        self, user_id: str, reference: str, ttl_seconds: int
    ) -> None:
        await _redis_call(
            self._redis().set,
            f"astrbot_market:github_oauth_user:{user_id}",
            reference,
            ex=ttl_seconds,
        )

    async def get_latest_github_authorization(self, user_id: str) -> str | None:
        value = await _redis_call(self._redis().get, f"astrbot_market:github_oauth_user:{user_id}")
        return value.decode() if isinstance(value, bytes) else value

    async def list_github_authorization_references(self, user_id: str) -> list[str]:
        references: list[str] = []
        if self.pool is not None:
            rows = await self.pool.fetch(
                """
                SELECT token_hash
                  FROM market_user_sessions
                 WHERE user_id = $1
                   AND revoked_at IS NULL
                   AND expires_at > now()
                """,
                user_id,
            )
            for row in rows:
                token_hash = str(row["token_hash"] or "").strip()
                if token_hash:
                    references.append(token_hash)
        if self.redis is not None:
            try:
                async for key in self.redis.scan_iter(match="astrbot_market:session:*", count=200):
                    payload = await self.redis.get(key)
                    if not payload:
                        continue
                    session = parse_json(payload)
                    if str(session.get("user_id") or "") != str(user_id):
                        continue
                    token_hash = str(session.get("token_hash") or "").strip()
                    if token_hash:
                        references.append(token_hash)
                        continue
                    token = str(session.get("token") or "")
                    if not token:
                        decoded = key.decode() if isinstance(key, bytes) else str(key)
                        token = decoded.rsplit(":", 1)[-1]
                    references.append(hash_session_token(token))
            except RedisError as exc:
                LOGGER.warning("Failed to scan legacy Redis sessions: %s", exc)
        try:
            latest = await self.get_latest_github_authorization(user_id)
        except RedisError as exc:
            LOGGER.warning("Failed to read latest GitHub OAuth ref: %s", exc)
            latest = None
        if latest:
            references.append(latest)
        return list(dict.fromkeys(references))

    async def clear_latest_github_authorization(self, user_id: str) -> None:
        await _redis_call(self._redis().delete, f"astrbot_market:github_oauth_user:{user_id}")

    async def list_comments(self, plugin_id: str) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            SELECT c.*,
                   u.public_username,
                   u.github_login,
                   u.github_name,
                   COALESCE(NULLIF(u.uploaded_avatar_url, ''), u.avatar_url, '') AS avatar_url,
                   u.internal_username,
                   u.role
            FROM market_comments c
         LEFT JOIN market_users u ON u.id = c.user_id
             WHERE c.plugin_id = $1 AND c.deleted = false
          ORDER BY c.created_at ASC
            """,
            plugin_id,
        )
        return [self._comment_from_record(row) for row in rows]

    async def has_plugin_like(self, plugin_id: str, user_id: str) -> bool:
        return bool(
            await self._pool().fetchval(
                "SELECT 1 FROM market_plugin_likes WHERE plugin_id = $1 AND user_id = $2",
                plugin_id,
                user_id,
            )
        )

    async def list_liked_comment_ids(self, plugin_id: str, user_id: str) -> list[str]:
        rows = await self._pool().fetch(
            """
            SELECT cl.comment_id
              FROM market_comment_likes cl
              JOIN market_comments c ON c.id = cl.comment_id
             WHERE c.plugin_id = $1
               AND c.deleted = false
               AND cl.user_id = $2
            """,
            plugin_id,
            user_id,
        )
        return [row["comment_id"] for row in rows]

    async def summary(self) -> dict[str, int]:
        row = await self._pool().fetchrow(
            """
            SELECT
                (SELECT count(*) FROM market_users) AS users,
                (SELECT count(*) FROM market_plugins) AS plugins,
                (SELECT count(*) FROM market_submissions) AS submissions,
                (SELECT count(*) FROM market_announcements) AS announcements
            """
        )
        return {key: int(str(row[key] or 0)) for key in row.keys()}

    async def _user_count(self, connection: ConnectionLike) -> int:
        return int(str(await connection.fetchval("SELECT count(*) FROM market_users") or 0))

    async def _refresh_comments_count(self, connection: ConnectionLike, plugin_id: str) -> None:
        await connection.execute(
            """
            UPDATE market_plugins
               SET comments_count = (
                   SELECT count(*) FROM market_comments
                    WHERE plugin_id = $1 AND deleted = false
               ),
                   updated_at = now()
             WHERE id = $1
            """,
            plugin_id,
        )

    async def record_plugin_download(self, plugin_id: str, requester_hash: str) -> bool:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                inserted = await connection.fetchval(
                    """
                    INSERT INTO market_plugin_download_windows (plugin_id, requester_hash)
                    SELECT id, $2 FROM market_plugins WHERE id = $1
                    ON CONFLICT (plugin_id, requester_hash) DO UPDATE
                       SET window_started_at = now()
                     WHERE market_plugin_download_windows.window_started_at
                           <= now() - interval '1 minute'
                    RETURNING 1
                    """,
                    plugin_id,
                    requester_hash,
                )
                if inserted is None:
                    return False
                result = await connection.execute(
                    """
                    UPDATE market_plugins
                       SET download_count = download_count + 1
                     WHERE id = $1
                    """,
                    plugin_id,
                )
                return result == "UPDATE 1"

    async def record_plugin_view(
        self,
        plugin_id: str,
        visitor_hash: str,
        view_date: date | None = None,
    ) -> bool:
        target_date = view_date or datetime.now(UTC).date()
        redis_key = (
            f"astrbot_market:plugin_view:{target_date.isoformat()}:{plugin_id}:{visitor_hash}"
        )
        if self.redis is not None:
            try:
                if await self.redis.exists(redis_key):
                    return False
            except RedisError:
                LOGGER.warning("Redis unavailable during plugin view dedupe check", exc_info=True)

        async with self._pool().acquire() as connection:
            async with connection.transaction():
                inserted = await connection.fetchval(
                    """
                    INSERT INTO market_plugin_view_visitors (plugin_id, view_date, visitor_hash)
                    SELECT id, $2, $3
                      FROM market_plugins
                     WHERE id = $1 AND status = 'listed'
                    ON CONFLICT (plugin_id, view_date, visitor_hash) DO NOTHING
                    RETURNING 1
                    """,
                    plugin_id,
                    target_date,
                    visitor_hash,
                )
                if inserted is None:
                    return False
                await connection.execute(
                    """
                    INSERT INTO market_plugin_daily_views (plugin_id, view_date, unique_views)
                    VALUES ($1, $2, 1)
                    ON CONFLICT (plugin_id, view_date) DO UPDATE
                       SET unique_views = market_plugin_daily_views.unique_views + 1
                    """,
                    plugin_id,
                    target_date,
                )

        if self.redis is not None:
            try:
                await self.redis.set(redis_key, "1", ex=86400)
            except RedisError:
                LOGGER.warning("Redis unavailable while caching plugin view dedupe", exc_info=True)
        return True

    async def prune_plugin_view_visitors(
        self, retain_days: int = VIEW_VISITOR_RETENTION_DAYS
    ) -> int:
        days = max(1, int(retain_days))
        status = await self._pool().execute(
            """
            DELETE FROM market_plugin_view_visitors
             WHERE view_date < (now() AT TIME ZONE 'UTC')::date - $1::int
            """,
            days,
        )
        parts = str(status or "").split()
        return int(parts[-1]) if len(parts) >= 2 and parts[-1].isdigit() else 0

    async def list_plugin_ranking_signals(
        self, days: int = RANKING_WINDOW_DAYS
    ) -> dict[str, PluginRankingSignals]:
        window = max(1, int(days))
        rows = await self._pool().fetch(
            """
            WITH listed AS (
                SELECT id FROM market_plugins WHERE status = 'listed'
            ),
            recent_likes AS (
                SELECT plugin_id, count(*)::int AS cnt
                  FROM market_plugin_likes
                 WHERE created_at >= now() - ($1::int * interval '1 day')
                 GROUP BY plugin_id
            ),
            recent_comments AS (
                SELECT plugin_id, count(*)::int AS cnt
                  FROM market_comments
                 WHERE deleted = false
                   AND created_at >= now() - ($1::int * interval '1 day')
                 GROUP BY plugin_id
            ),
            recent_views AS (
                SELECT plugin_id, COALESCE(SUM(unique_views), 0)::int AS cnt
                  FROM market_plugin_daily_views
                 WHERE view_date >= (now() AT TIME ZONE 'UTC')::date - ($1::int - 1)
                 GROUP BY plugin_id
            )
            SELECT l.id AS plugin_id,
                   COALESCE(rl.cnt, 0) AS recent_likes,
                   COALESCE(rc.cnt, 0) AS recent_comments,
                   COALESCE(rv.cnt, 0) AS recent_views
              FROM listed l
              LEFT JOIN recent_likes rl ON rl.plugin_id = l.id
              LEFT JOIN recent_comments rc ON rc.plugin_id = l.id
              LEFT JOIN recent_views rv ON rv.plugin_id = l.id
            """,
            window,
        )
        return {
            str(row["plugin_id"]): PluginRankingSignals(
                recent_likes=int(row["recent_likes"] or 0),
                recent_comments=int(row["recent_comments"] or 0),
                recent_views=int(row["recent_views"] or 0),
            )
            for row in rows
        }

    def _pool(self) -> asyncpg.Pool:
        if not self.pool:
            raise RuntimeError("PostgreSQL store is not connected")
        return self.pool

    def _redis(self) -> redis_asyncio.Redis:
        if not self.redis:
            raise RuntimeError("Redis store is not connected")
        return self.redis

    def _legacy_session_key(self, token: str) -> str:
        return f"astrbot_market:session:{token}"

    def _session_from_record(self, row: asyncpg.Record) -> dict[str, Any]:
        return serialize_value(dict(row))

    def _user_from_record(self, row: asyncpg.Record) -> dict[str, Any]:
        return self._normalize_user(serialize_value(dict(row)))

    def _plugin_from_record(self, row: asyncpg.Record) -> dict[str, Any]:
        data = serialize_value(dict(row))
        metadata = data.pop("metadata") or {}
        data["desc"] = data.pop("desc_text")
        data.update(metadata)
        return self._normalize_plugin(data)

    def _submission_from_record(self, row: asyncpg.Record) -> dict[str, Any]:
        return serialize_value(dict(row))

    def _comment_from_record(self, row: asyncpg.Record) -> dict[str, Any]:
        return serialize_value(dict(row))

    def _announcement_from_record(self, row: asyncpg.Record) -> dict[str, Any]:
        data = serialize_value(dict(row))
        data["updated_at"] = data.get("updated_at") or data["created_at"]
        return data

    def _notification_from_record(self, row: asyncpg.Record) -> dict[str, Any]:
        return serialize_value(dict(row))

    def _api_key_from_record(self, row: asyncpg.Record) -> dict[str, Any]:
        return serialize_value(dict(row))


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def serialize_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_json(value: str) -> Any:
    return json.loads(value)
