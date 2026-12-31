"""Per-plugin CDN consent and durable, version-scoped automatic review requests."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import FastAPI, HTTPException

from .artifacts.archive import (
    PrecheckError,
    normalize_github_repo,
    normalize_version,
    resolved_github_repo_url,
)
from .artifacts.github_source import GithubSourceError
from .artifacts.maintenance import review_maintenance_enabled

if TYPE_CHECKING:
    from .artifacts.repository import ArtifactRepository
from .artifacts.review_source import ReviewSource, pinned_review_version, matches_review_source
from .artifacts.storage import ArtifactStorageError
from .auth import can_configure_plugin_cdn_async, is_admin
from .git_sources.models import (
    THIRD_PARTY_PROVIDERS,
    GitSourceError,
    normalize_git_repo_key,
    normalize_git_repo_url,
    parse_repository_ref,
)
from .git_sources.registry import ensure_valid_provider_token, get_provider_adapter
from .github_app_recheck import (
    installation_owner_id,
    lock_installation_grant,
    matches_binding,
    recheck_installation,
    require_linked_installation,
    runtime_github_app_settings,
    same_grant,
    store_call,
    uses_installation,
)
from .plugin_grant_store import require_active_delegated_grant

PERMANENT_CDN_HTTP_STATUSES = {400, 403, 404, 409, 413, 422}


def _same_cdn_repo(left: str | None, right: str | None) -> bool:
    """Fold GitHub path case and keep exact matching for other providers."""
    if left == right:
        return bool(left)
    canonical = resolved_github_repo_url(left)
    return canonical is not None and canonical == resolved_github_repo_url(right)


def cdn_enabled(plugin: Mapping[str, Any]) -> bool:
    # Old internal callers lack the field; all HTTP submissions set it explicitly.
    return plugin.get("cdn_enabled", True) is True


def cdn_whitelist(plugin: Mapping[str, Any]) -> bool:
    return plugin.get("cdn_whitelist") is True


class CdnPublicationError(ValueError):
    code = "cdn_disabled_or_changed"

    def __init__(self) -> None:
        super().__init__(self.code)


def publication_payload(
    plugin: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    include_cdn_generation: bool | None = None,
) -> dict[str, Any]:
    result = dict(payload)
    if include_cdn_generation is False:
        result.pop("cdn_generation", None)
        return result
    if "cdn_generation" in result:
        check_publication_cdn(plugin, result["cdn_generation"])
    elif cdn_enabled(plugin) and cdn_generation(plugin):
        result["cdn_generation"] = cdn_generation(plugin)
    return result


def check_publication_cdn(plugin: Mapping[str, Any], expected_generation: int) -> None:
    if not cdn_enabled(plugin) or cdn_generation(plugin) != expected_generation:
        raise CdnPublicationError()


def cdn_generation(plugin: Mapping[str, Any]) -> int:
    return int(plugin.get("cdn_generation") or 0)


def version_key(version: Any) -> str:
    try:
        return normalize_version(str(version or ""))
    except PrecheckError:
        return str(version or "").strip()


def same_subscription_scope(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    if not _same_cdn_repo(left.get("repo"), right.get("repo")):
        return False
    scope = ("provider", "id", "owner_id", "user_id", "plugin_owner_user_id", "binding_generation")
    if uses_installation(left) or uses_installation(right):
        return (
            uses_installation(left)
            and uses_installation(right)
            and type(left.get("binding_generation")) is int
            and type(right.get("binding_generation")) is int
            and all(left.get(key) == right.get(key) for key in (*scope, "installation_id"))
        )
    return all(str(left.get(key)) == str(right.get(key)) for key in scope)


def cdn_error(code: str, message: str, status: int = 409) -> HTTPException:
    return HTTPException(status, {"code": code, "error": message})


def ensure_cdn_submission_allowed(user: Mapping[str, Any]) -> None:
    try:
        muted_until = datetime.fromisoformat(
            str(user.get("muted_until") or "").replace("Z", "+00:00")
        )
    except ValueError:
        return
    if muted_until.astimezone(UTC) > datetime.now(UTC):
        raise cdn_error("user_muted", "账号禁言期间不能提交插件版本", 403)


@dataclass(frozen=True, slots=True)
class CdnObservation:
    repo: str
    generation: int
    version: str
    source_target: ReviewSource | None

    def matches(self, plugin: Mapping[str, Any]) -> bool:
        return (
            cdn_enabled(plugin)
            and cdn_generation(plugin) == self.generation
            and _same_cdn_repo(self.repo, plugin.get("repo"))
        )


class CdnSubscriptions:
    def __init__(self, store: Any, *, repository: ArtifactRepository | None = None) -> None:
        self.store = store
        self.repository = repository
        if not hasattr(store, "_pool"):
            if not hasattr(store, "_cdn_subscriptions"):
                store._cdn_subscriptions = {}
                store._cdn_review_requests = {}
                store._cdn_lock = asyncio.Lock()
            self.rows = store._cdn_subscriptions
            self.requests = store._cdn_review_requests
            self.lock = store._cdn_lock

    def _require_repository(self) -> ArtifactRepository:
        if self.repository is None:
            raise RuntimeError("artifact repository is required")
        return self.repository

    async def get(self, plugin_id: str) -> dict[str, Any] | None:
        if hasattr(self.store, "_pool"):
            row = await self.store._pool().fetchrow(
                """SELECT s.plugin_id, s.generation, s.\"authorization\", s.requested_version,
                          COALESCE(r.state,s.state) AS state, r.artifact_id, r.observed_version, r.observed_at,
                          r.source_target, r.available_at, r.lease_id, r.lease_until, r.last_error_code
                   FROM plugin_cdn_subscriptions s LEFT JOIN plugin_cdn_review_requests r
                     USING (plugin_id,generation,requested_version) WHERE s.plugin_id=$1""",
                plugin_id,
            )
            return dict(row) if row else None
        sub = self.rows.get(plugin_id)
        return deepcopy({**sub, **self.requests.get(self.key(sub), {})}) if sub else None

    async def states_for_plugins(self, plugin_ids: list[str]) -> dict[str, tuple[str, str]]:
        if not plugin_ids:
            return {}
        if hasattr(self.store, "_pool"):
            rows = await self.store._pool().fetch(
                "SELECT plugin_id, state, last_error_code FROM plugin_cdn_subscriptions "
                "WHERE plugin_id = ANY($1::text[])",
                plugin_ids,
            )
        else:
            rows = [self.rows[pid] for pid in plugin_ids if pid in self.rows]
        return {row["plugin_id"]: (row["state"], row.get("last_error_code") or "") for row in rows}

    @staticmethod
    def key(row: Mapping[str, Any]) -> tuple[str, int, str]:
        return row["plugin_id"], row["generation"], row["requested_version"]

    async def configure(
        self,
        plugin_id: str,
        *,
        enabled: bool,
        actor: Mapping[str, Any],
        authorization: Mapping[str, Any] | None = None,
        queue_review: bool = True,
        source_target: ReviewSource | None = None,
        observed_version: str = "",
        whitelist: bool | None = None,
    ) -> dict[str, Any]:
        if enabled:
            ensure_cdn_submission_allowed(actor)
        if whitelist is True and not is_admin(actor):
            raise cdn_error("cdn_whitelist_admin_only", "CDN 白名单直发仅限管理员使用", 403)
        if hasattr(self.store, "_pool"):
            async with self.store._pool().acquire() as connection:
                async with connection.transaction():
                    row = await connection.fetchrow(
                        "SELECT * FROM market_plugins WHERE id=$1 FOR UPDATE", plugin_id
                    )
                    plugin = dict(self.store._plugin_from_record(row)) if row else None
                    plugin = dict(await self._check_actor(plugin, actor))
                    if source_target and version_key(observed_version) != version_key(
                        plugin.get("repo_version") or plugin.get("version")
                    ):
                        source_target = None
                    effective_whitelist = await self._resolve_whitelist(
                        plugin, enabled=enabled, actor=actor, whitelist=whitelist
                    )
                    old = await connection.fetchrow(
                        "SELECT * FROM plugin_cdn_subscriptions WHERE plugin_id=$1 FOR UPDATE",
                        plugin_id,
                    )
                    values = await self._configuration(
                        plugin=plugin,
                        old=old,
                        enabled=enabled,
                        authorization=authorization,
                        queue_review=queue_review,
                        effective_whitelist=effective_whitelist,
                        actor=actor,
                        connection=connection,
                    )
                    if values.get("unchanged"):
                        if source_target:
                            await self.queue_on_connection(
                                connection, plugin, old["generation"], source_target
                            )
                        if effective_whitelist != cdn_whitelist(plugin):
                            await connection.execute(
                                'UPDATE plugin_cdn_subscriptions SET "authorization"=$2::jsonb WHERE plugin_id=$1',
                                plugin_id,
                                values["authorization"],
                            )
                            row = await connection.fetchrow(
                                """UPDATE market_plugins SET metadata=metadata || $2::jsonb, updated_at=now()
                                   WHERE id=$1 RETURNING *""",
                                plugin_id,
                                {"cdn_whitelist": effective_whitelist},
                            )
                            return dict(self.store._plugin_from_record(row))
                        return plugin
                    await connection.execute(
                        """UPDATE market_plugins SET metadata=metadata || $2::jsonb, updated_at=now()
                           WHERE id=$1""",
                        plugin_id,
                        {
                            "cdn_enabled": enabled,
                            "cdn_generation": values["generation"],
                            "cdn_whitelist": effective_whitelist,
                        },
                    )
                    await connection.execute(
                        """INSERT INTO plugin_cdn_subscriptions
                            (plugin_id,"authorization",generation,requested_version,state)
                            VALUES ($1,$2::jsonb,$3,$4,$5)
                            ON CONFLICT (plugin_id) DO UPDATE SET "authorization"=EXCLUDED."authorization",
                            generation=EXCLUDED.generation, requested_version=EXCLUDED.requested_version,
                            state=EXCLUDED.state, artifact_id=NULL, lease_id='', lease_until=NULL,
                            last_error_code='', available_at=now(), updated_at=now()""",
                        plugin_id,
                        values["authorization"],
                        values["generation"],
                        values["requested_version"],
                        values["state"],
                    )
                    if values["state"] == "queued":
                        await self.queue_on_connection(
                            connection, plugin, values["generation"], source_target
                        )
            return await store_call(self.store, "get_plugin", plugin_id)
        async with self.lock:
            plugin = await store_call(self.store, "get_plugin", plugin_id)
            plugin = dict(await self._check_actor(plugin, actor))
            if source_target and version_key(observed_version) != version_key(
                plugin.get("repo_version") or plugin.get("version")
            ):
                source_target = None
            effective_whitelist = await self._resolve_whitelist(
                plugin, enabled=enabled, actor=actor, whitelist=whitelist
            )
            values = await self._configuration(
                plugin=plugin,
                old=self.rows.get(plugin_id),
                enabled=enabled,
                authorization=authorization,
                queue_review=queue_review,
                effective_whitelist=effective_whitelist,
                actor=actor,
            )
            if values.get("unchanged"):
                if source_target:
                    self.queue_in_memory(plugin, cdn_generation(plugin), source_target)
                if effective_whitelist != cdn_whitelist(plugin):
                    self.rows[plugin_id]["authorization"] = values["authorization"]
                    return await store_call(
                        self.store,
                        "update_plugin_metadata",
                        plugin_id,
                        {"cdn_whitelist": effective_whitelist},
                    )
                return plugin
            self.rows[plugin_id] = {
                **values,
                "plugin_id": plugin_id,
            }
            if values["state"] == "queued":
                self.queue_in_memory(plugin, values["generation"], source_target)
            return await store_call(
                self.store,
                "update_plugin_metadata",
                plugin_id,
                {
                    "cdn_enabled": enabled,
                    "cdn_generation": values["generation"],
                    "cdn_whitelist": effective_whitelist,
                },
            )

    async def _resolve_whitelist(
        self,
        plugin: Mapping[str, Any],
        *,
        enabled: bool,
        actor: Mapping[str, Any],
        whitelist: bool | None,
    ) -> bool:
        if not enabled:
            return False
        desired = cdn_whitelist(plugin) if whitelist is None else bool(whitelist)
        if not desired:
            return False
        if not is_admin(actor):
            if whitelist is True:
                raise cdn_error("cdn_whitelist_admin_only", "CDN 白名单直发仅限管理员使用", 403)
            return False
        owner_id = str(plugin.get("owner_user_id") or "").strip()
        owner = await store_call(self.store, "get_user_by_id", owner_id) if owner_id else None
        if not owner or not is_admin(owner):
            if whitelist is True:
                raise cdn_error(
                    "cdn_whitelist_admin_owner_required",
                    "CDN 白名单直发仅支持管理员名下的插件",
                    403,
                )
            return False
        return True

    async def _check_actor(
        self, plugin: Mapping[str, Any] | None, actor: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        if not plugin:
            raise cdn_error("plugin_not_found", "插件不存在", 404)
        if not await can_configure_plugin_cdn_async(self.store, actor, plugin):
            raise cdn_error("plugin_owner_changed", "无权管理此插件的 CDN", 403)
        return plugin

    async def _configuration(
        self,
        plugin: Mapping[str, Any],
        old: Mapping[str, Any] | None,
        enabled: bool,
        authorization: Mapping[str, Any] | None,
        queue_review: bool,
        effective_whitelist: bool,
        actor: Mapping[str, Any],
        *,
        connection: Any = None,
    ) -> dict[str, Any]:
        generation = cdn_generation(plugin) + int(enabled != cdn_enabled(plugin))
        proof = dict(authorization or (old or {}).get("authorization") or {})
        proof.pop("auth_reference", None)
        revision = int(((old or {}).get("authorization") or {}).get("whitelist_revision") or 0)
        revision += int(cdn_whitelist(plugin) and not effective_whitelist)
        proof["whitelist_revision"] = revision
        if enabled:
            plugin_repo = ""
            try:
                proof_repo = normalize_git_repo_url(str(proof.get("repo") or ""))
                plugin_repo = normalize_git_repo_url(str(plugin["repo"]))
                matches = _same_cdn_repo(proof_repo, plugin_repo)
            except (ValueError, GitSourceError):
                matches = False
            if not matches:
                raise cdn_error("cdn_authorization_required", "开启 CDN 前需要验证仓库权限", 403)
            proof["plugin_owner_user_id"] = str(plugin["owner_user_id"])
            if uses_installation(proof):
                actor_id = str(actor["id"])
                owner_install = (
                    actor_id == str(proof.get("user_id")) == str(plugin["owner_user_id"])
                )
                delegated_install = str(proof.get("acting_user_id") or "") == actor_id and str(
                    proof.get("user_id") or ""
                ) == str(plugin["owner_user_id"])
                if not (owner_install or delegated_install):
                    raise cdn_error("github_app_owner_mismatch", "只能使用当前主号的安装授权", 403)
                repo = normalize_git_repo_key(plugin_repo)
                if connection is None:
                    await require_linked_installation(self.store, proof, repo)
                else:
                    await lock_installation_grant(connection, proof, repo)
            elif connection is None:
                await require_active_delegated_grant(self.store, plugin, proof)
            else:
                await _lock_delegated_grant(
                    connection,
                    proof,
                    normalize_git_repo_key(plugin_repo),
                    plugin_id=str(plugin["id"]),
                )
        target = version_key(plugin.get("repo_version") or plugin.get("version"))
        same_scope = old and same_subscription_scope(proof, old["authorization"])
        if (
            old
            and enabled
            and cdn_enabled(plugin)
            and same_scope
            and version_key(old["requested_version"]) == target
            and old["state"] in {"queued", "running", "submitted"}
        ):
            return {"unchanged": True, "authorization": proof}
        if old and enabled and cdn_enabled(plugin) and not same_scope:
            generation += 1
        return {
            "generation": generation,
            "authorization": proof,
            "requested_version": target,
            "state": ("queued" if queue_review else "idle") if enabled else "disabled",
        }

    @staticmethod
    async def queue_on_connection(
        connection: Any,
        plugin: Mapping[str, Any],
        generation: int,
        source_target: ReviewSource | None,
    ) -> None:
        """Enqueue an accepted observation while the market plugin row is locked."""
        observed = str(plugin.get("repo_version") or plugin.get("version") or "").strip()
        version = version_key(observed)
        if source_target and not source_target.is_observed:
            source_target = None
        if not version:
            return
        sub = await connection.fetchrow(
            "SELECT * FROM plugin_cdn_subscriptions WHERE plugin_id=$1 AND generation=$2 FOR UPDATE",
            plugin["id"],
            generation,
        )
        if not sub or sub["state"] == "disabled" or plugin.get("status") == "unlisted":
            return
        await connection.execute(
            """INSERT INTO plugin_cdn_review_requests
                   (plugin_id,generation,requested_version,observed_version,source_target,state)
               VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (plugin_id,generation,requested_version)
              DO UPDATE SET source_target=EXCLUDED.source_target, state='queued',
                            observed_version=EXCLUDED.observed_version, observed_at=now(), available_at=now(),
                            artifact_id=CASE
                                WHEN plugin_cdn_review_requests.state='blocked'
                                     AND plugin_cdn_review_requests.last_error_code='plugin_unlisted'
                                THEN NULL
                                ELSE plugin_cdn_review_requests.artifact_id
                            END,
                            lease_id='', lease_until=NULL, last_error_code=''
              WHERE EXCLUDED.state='queued' AND (
                    plugin_cdn_review_requests.state='awaiting_observation'
                    OR (
                        plugin_cdn_review_requests.state='blocked'
                        AND plugin_cdn_review_requests.last_error_code='plugin_unlisted'
                    )
              )""",
            plugin["id"],
            generation,
            version,
            observed,
            source_target.as_dict() if source_target else {},
            "queued" if source_target else "awaiting_observation",
        )
        await connection.execute(
            """UPDATE plugin_cdn_subscriptions s SET requested_version=$3,
                   state=CASE WHEN r.state='awaiting_observation' THEN 'queued' ELSE r.state END,
                   artifact_id=r.artifact_id, lease_id=r.lease_id, lease_until=r.lease_until,
                   available_at=r.available_at, last_error_code=r.last_error_code, updated_at=now()
               FROM plugin_cdn_review_requests r WHERE s.plugin_id=$1 AND s.generation=$2
               AND r.plugin_id=s.plugin_id AND r.generation=s.generation AND r.requested_version=$3""",
            plugin["id"],
            generation,
            version,
        )

    def queue_in_memory(
        self, plugin: Mapping[str, Any], generation: int, source_target: ReviewSource | None
    ) -> None:
        sub = self.rows.get(plugin["id"])
        observed = str(plugin.get("repo_version") or plugin.get("version") or "").strip()
        if (
            not sub
            or sub["state"] == "disabled"
            or sub["generation"] != generation
            or not observed
            or plugin.get("status") == "unlisted"
        ):
            return
        if source_target and not source_target.is_observed:
            source_target = None
        key = plugin["id"], generation, version_key(observed)
        row = self.requests.setdefault(
            key,
            {
                "plugin_id": key[0],
                "generation": generation,
                "requested_version": key[2],
                "observed_version": observed,
                "observed_at": datetime.now(UTC),
                "state": "awaiting_observation",
                "source_target": {},
                "artifact_id": None,
                "lease_id": "",
                "lease_until": None,
                "available_at": datetime.now(UTC),
                "last_error_code": "",
            },
        )
        was_plugin_unlisted_blocked = (
            row["state"] == "blocked" and row.get("last_error_code") == "plugin_unlisted"
        )
        if source_target and (
            row["state"] == "awaiting_observation" or was_plugin_unlisted_blocked
        ):
            now = datetime.now(UTC)
            row.update(
                state="queued",
                observed_at=now,
                observed_version=observed,
                source_target=source_target.as_dict(),
                available_at=now,
                lease_id="",
                lease_until=None,
                last_error_code="",
                artifact_id=None if was_plugin_unlisted_blocked else row["artifact_id"],
            )
        sub.update(
            requested_version=key[2],
            artifact_id=row["artifact_id"],
            state="queued" if row["state"] == "awaiting_observation" else row["state"],
            last_error_code=row["last_error_code"],
        )

    async def queue_version(
        self, plugin: Mapping[str, Any], source_target: ReviewSource | None = None
    ) -> None:
        if not cdn_enabled(plugin) or plugin.get("status") == "unlisted":
            return
        if hasattr(self.store, "_pool"):
            async with self.store._pool().acquire() as connection, connection.transaction():
                record = await connection.fetchrow(
                    "SELECT * FROM market_plugins WHERE id=$1 FOR UPDATE", plugin["id"]
                )
                current = self.store._plugin_from_record(record) if record else None
                if self._same_observation(current, plugin):
                    await self.queue_on_connection(
                        connection, plugin, cdn_generation(plugin), source_target
                    )
            return
        async with self.lock:
            current = await store_call(self.store, "get_plugin", plugin["id"])
            if self._same_observation(current, plugin):
                self.queue_in_memory(plugin, cdn_generation(plugin), source_target)

    @staticmethod
    def _same_observation(current: Mapping[str, Any] | None, plugin: Mapping[str, Any]) -> bool:
        return bool(
            current
            and current.get("status") != "unlisted"
            and cdn_enabled(current)
            and cdn_generation(current) == cdn_generation(plugin)
            and current.get("repo") == plugin.get("repo")
            and current.get("repo_version") == plugin.get("repo_version")
        )

    async def claim(self, limit: int) -> list[dict[str, Any]]:
        lease_id = uuid.uuid4().hex
        if hasattr(self.store, "_pool"):
            rows = await self.store._pool().fetch(
                """WITH candidates AS (
                    SELECT r.plugin_id,r.generation,r.requested_version,s.\"authorization\"
                    FROM plugin_cdn_review_requests r JOIN plugin_cdn_subscriptions s USING (plugin_id,generation)
                    JOIN market_plugins p ON p.id=r.plugin_id
                    WHERE r.state IN ('queued','error','running') AND r.available_at<=now()
                    AND p.status <> 'unlisted'
                    AND (r.lease_until IS NULL OR r.lease_until<now()) AND s.state<>'disabled'
                    AND p.metadata->>'cdn_enabled'='true'
                    AND COALESCE((p.metadata->>'cdn_generation')::int,0)=r.generation
                    ORDER BY r.available_at, r.observed_at LIMIT $1 FOR UPDATE OF s,r SKIP LOCKED
                ), claimed AS (UPDATE plugin_cdn_review_requests r SET state='running', lease_id=$2,
                  lease_until=now()+interval '5 minutes' FROM candidates c
                  WHERE (r.plugin_id,r.generation,r.requested_version)=(c.plugin_id,c.generation,c.requested_version)
                  RETURNING r.*,c.\"authorization\"
                ), head AS (UPDATE plugin_cdn_subscriptions s SET state='running', lease_id=c.lease_id,
                   lease_until=c.lease_until, updated_at=now() FROM claimed c
                   WHERE (s.plugin_id,s.generation,s.requested_version)=(c.plugin_id,c.generation,c.requested_version))
                SELECT * FROM claimed""",
                limit,
                lease_id,
            )
            return [dict(row) for row in rows]
        async with self.lock:
            result = []
            now = datetime.now(UTC)
            for row in self.requests.values():
                if len(result) >= limit:
                    break
                if row["state"] not in {"queued", "error", "running"} or row["available_at"] > now:
                    continue
                if row.get("lease_until") and row["lease_until"] >= now:
                    continue
                sub = self.rows[row["plugin_id"]]
                plugin = await store_call(self.store, "get_plugin", row["plugin_id"])
                if (
                    not plugin
                    or not cdn_enabled(plugin)
                    or plugin.get("status") == "unlisted"
                    or sub["state"] == "disabled"
                    or sub["generation"] != row["generation"]
                    or cdn_generation(plugin) != row["generation"]
                ):
                    continue
                row.update(
                    state="running", lease_id=lease_id, lease_until=now + timedelta(minutes=5)
                )
                if sub["requested_version"] == row["requested_version"]:
                    sub["state"] = "running"
                result.append(deepcopy({**row, "authorization": sub["authorization"]}))
            return result

    @staticmethod
    async def lock_binding(
        connection: Any,
        proof: Mapping[str, Any],
        repo: str,
        *,
        plugin_id: str | None = None,
    ) -> None:
        if uses_installation(proof):
            await lock_installation_grant(connection, proof, repo)
        else:
            await _lock_delegated_grant(connection, proof, repo, plugin_id=plugin_id)
        await connection.execute(
            "SELECT pg_advisory_xact_lock_shared(hashtextextended($1, 0))", f"git_binding:{repo}"
        )
        binding = await connection.fetchrow(
            """SELECT *
               FROM market_git_repository_bindings WHERE lower(normalized_repo)=$1
               ORDER BY binding_generation DESC LIMIT 1 FOR SHARE""",
            repo,
        )
        _check_review_binding(proof, binding)

    def check_memory_binding(
        self, proof: Mapping[str, Any], repo: str, *, plugin_id: str | None = None
    ) -> None:
        history = self.store.list_git_repository_bindings(include_revoked=True)
        binding = max(
            (item for item in history if item["normalized_repo"] == repo),
            key=lambda item: item["binding_generation"],
            default=None,
        )
        _check_review_binding(proof, binding)
        if uses_installation(proof):
            row = self.store.find_active_github_app_repo_for_user(
                installation_owner_id(proof), repo
            )
            if not same_grant(row, proof):
                raise PrecheckError("github_app_authorization_changed", "GitHub App 安装授权已变化")
        else:
            _check_memory_delegated_grant(self.store, proof, repo, plugin_id=plugin_id)

    def active_request(self, claim: Mapping[str, Any]) -> dict[str, Any]:
        row = self.requests.get(self.key(claim))
        sub = self.rows.get(claim["plugin_id"])
        if (
            not row
            or not sub
            or sub["generation"] != claim["generation"]
            or sub["state"] == "disabled"
            or row["state"] != "running"
            or row["lease_id"] != claim["lease_id"]
            or row["lease_until"] <= datetime.now(UTC)
        ):
            raise CdnPublicationError()
        return row

    async def finish(
        self,
        claim: Mapping[str, Any],
        *,
        artifact_id: str | None = None,
        error_code: str = "",
        blocked: bool = False,
        notification: Mapping[str, Any] | None = None,
    ) -> None:
        state = "blocked" if blocked else ("error" if error_code else "submitted")
        from .artifacts.repository import PgArtifactRepository

        if hasattr(self.store, "_pool"):
            async with self.store._pool().acquire() as connection, connection.transaction():
                sub = await connection.fetchrow(
                    "SELECT * FROM plugin_cdn_subscriptions WHERE plugin_id=$1 AND generation=$2 FOR UPDATE",
                    claim["plugin_id"],
                    claim["generation"],
                )
                if not sub or sub["state"] == "disabled":
                    return
                if state == "submitted":
                    if not artifact_id or sub["authorization"] != claim["authorization"]:
                        return
                    await self.lock_binding(
                        connection,
                        sub["authorization"],
                        normalize_git_repo_key(sub["authorization"]["repo"]),
                        plugin_id=str(claim["plugin_id"]),
                    )
                updated = await connection.fetchval(
                    """UPDATE plugin_cdn_review_requests SET state=$5, artifact_id=COALESCE(artifact_id,$6),
                       last_error_code=$7, lease_until=NULL, lease_id='', available_at=now()+interval '5 minutes'
                       WHERE plugin_id=$1 AND generation=$2 AND requested_version=$3 AND lease_id=$4
                       AND state='running' AND lease_until>now() AND ($5<>'submitted' OR artifact_id=$6 OR
                         (artifact_id IS NULL AND EXISTS (SELECT 1 FROM market_plugins p JOIN plugin_artifacts a
                           ON a.id=p.current_artifact_id WHERE p.id=$1 AND a.plugin_id=$1 AND a.id=$6
                           AND a.publication_status='published' AND a.normalized_version=$3))) RETURNING true""",
                    *self.key(claim),
                    claim["lease_id"],
                    state,
                    artifact_id,
                    error_code,
                )
                if updated and sub["requested_version"] == claim["requested_version"]:
                    await connection.execute(
                        """UPDATE plugin_cdn_subscriptions s SET state=r.state, artifact_id=r.artifact_id,
                               lease_id='', lease_until=NULL, last_error_code=r.last_error_code,
                               available_at=r.available_at, updated_at=now() FROM plugin_cdn_review_requests r
                           WHERE (r.plugin_id,r.generation,r.requested_version)=($1,$2,$3) AND s.plugin_id=$1""",
                        *self.key(claim),
                    )
                    if notification is not None:
                        repository = self._require_repository()
                        if isinstance(repository, PgArtifactRepository):
                            await repository.enqueue_outbox(notification, connection=connection)
                        else:
                            await repository.enqueue_outbox(notification)
            return
        async with self.lock:
            try:
                row = self.active_request(claim)
            except CdnPublicationError:
                return
            sub = self.rows[claim["plugin_id"]]
            if state == "submitted":
                if not artifact_id or sub["authorization"] != claim["authorization"]:
                    return
                self.check_memory_binding(
                    sub["authorization"],
                    normalize_git_repo_key(sub["authorization"]["repo"]),
                    plugin_id=str(claim["plugin_id"]),
                )
                if row["artifact_id"] != artifact_id:
                    plugin = await store_call(self.store, "get_plugin", claim["plugin_id"])
                    if (
                        row["artifact_id"]
                        or not plugin
                        or plugin.get("current_artifact_id") != artifact_id
                    ):
                        return
            current = sub["requested_version"] == claim["requested_version"]
            if current and notification is not None:
                await self._require_repository().enqueue_outbox(notification)
            row.update(
                state=state,
                artifact_id=row["artifact_id"] or artifact_id,
                last_error_code=error_code,
                lease_id="",
                lease_until=None,
                available_at=datetime.now(UTC) + timedelta(minutes=5),
            )
            if current:
                sub["state"] = state
                sub["last_error_code"] = error_code


def _check_review_binding(proof: Mapping[str, Any], binding: Mapping[str, Any] | None) -> None:
    if not matches_binding(proof, binding):
        raise PrecheckError("git_binding_changed", "仓库归属绑定已撤销或变更")


def _check_memory_delegated_grant(
    store: Any, proof: Mapping[str, Any], repo: str, *, plugin_id: str | None = None
) -> None:
    grant_id = str(proof.get("management_grant_id") or "")
    if not grant_id or proof.get("mode") == "site_admin":
        return
    grant = store.find_active_plugin_management_grant(
        str(proof.get("user_id") or ""),
        owner_user_id=str(proof.get("plugin_owner_user_id") or ""),
        plugin_id=plugin_id,
        grant_id=grant_id,
    )
    allowed = bool(grant)
    if grant and plugin_id:
        plugin = store.get_plugin(plugin_id)
        allowed = bool(
            plugin
            and plugin.get("owner_user_id") == grant["owner_user_id"]
            and _same_repo_key(plugin.get("repo"), repo)
            and (grant["scope"] == "all_future" or plugin_id in grant["plugin_ids"])
        )
    elif grant and grant["scope"] == "selected":
        allowed = any(
            plugin.get("owner_user_id") == grant["owner_user_id"]
            and _same_repo_key(plugin.get("repo"), repo)
            for plugin in store.list_plugins()
            if plugin["id"] in grant["plugin_ids"]
        )
    if not allowed:
        raise cdn_error(
            "plugin_management_grant_revoked", "协作者管理授权已撤销、退出或不再覆盖该插件", 403
        )


async def _lock_delegated_grant(
    connection: Any,
    proof: Mapping[str, Any],
    repo: str,
    *,
    plugin_id: str | None = None,
) -> None:
    grant_id = str(proof.get("management_grant_id") or "")
    if not grant_id or proof.get("mode") == "site_admin":
        return
    row = await connection.fetchrow(
        """SELECT g.id FROM plugin_management_grants g
             JOIN market_plugins p ON p.owner_user_id = g.owner_user_id
            WHERE g.id=$1 AND g.grantee_user_id=$2 AND g.status='active'
              AND lower(p.normalized_repo)=lower($3)
              AND ($4::text IS NULL OR p.id=$4)
              AND (g.scope='all_future' OR EXISTS (
                  SELECT 1 FROM plugin_management_grant_plugins gp
                   WHERE gp.grant_id=g.id AND gp.plugin_id=p.id))
            FOR SHARE OF g""",
        grant_id,
        str(proof.get("user_id") or ""),
        repo,
        plugin_id,
    )
    if not row:
        raise cdn_error(
            "plugin_management_grant_revoked", "协作者管理授权已撤销、退出或不再覆盖该插件", 403
        )


async def list_grant_oauth_cdn_subscriptions(
    store: Any, grant_id: str, plugin_ids: list[str] | None = None
) -> list[dict[str, Any]]:
    selected = set(plugin_ids) if plugin_ids is not None else None
    if hasattr(store, "_pool"):
        rows = await store._pool().fetch(
            """SELECT plugin_id, generation, "authorization", state
                 FROM plugin_cdn_subscriptions
                WHERE "authorization"->>'management_grant_id'=$1 AND state<>'disabled'""",
            grant_id,
        )
        result = [dict(row) for row in rows]
    else:
        result = [
            deepcopy(row)
            for row in getattr(store, "_cdn_subscriptions", {}).values()
            if (row.get("authorization") or {}).get("management_grant_id") == grant_id
            and row.get("state") != "disabled"
        ]
    if selected is not None:
        result = [row for row in result if row["plugin_id"] in selected]
    return result


def _same_repo_key(raw_repo: Any, expected_normalized: str) -> bool:
    try:
        return normalize_git_repo_key(str(raw_repo or "")) == expected_normalized
    except GitSourceError:
        return False


def _same_github_repo(raw_repo: Any, canonical: str) -> bool:
    try:
        return normalize_github_repo(str(raw_repo or "")) == canonical
    except PrecheckError:
        return False


async def verify_subscription(
    store: Any,
    plugin: Mapping[str, Any],
    subscription: Mapping[str, Any],
    loader: Callable[[str], Awaitable[Mapping[str, Any]]] | None,
    *,
    settings: Any = None,
    github_app_transport: httpx.AsyncBaseTransport | None = None,
    installation_repository_loader: Callable[[str], Awaitable[Mapping[str, Any]]] | None = None,
    adapter_factory: Callable[[Any, str], Any] | None = None,
) -> tuple[dict[str, Any], Mapping[str, Any]]:
    if not cdn_enabled(plugin) or cdn_generation(plugin) != subscription["generation"]:
        raise cdn_error("cdn_disabled_or_changed", "CDN 已关闭或设置已变化")
    proof = subscription["authorization"]
    user = await store_call(store, "get_user_by_id", proof.get("user_id"))
    if not user or str(plugin.get("owner_user_id")) != proof.get("plugin_owner_user_id"):
        raise cdn_error("cdn_owner_changed", "CDN 授权的维护者已变化", 403)
    await require_active_delegated_grant(store, plugin, proof)
    try:
        ref = parse_repository_ref(str(plugin["repo"]))
    except GitSourceError as exc:
        raise cdn_error(exc.code, exc.message, exc.status_code) from exc

    if uses_installation(proof):
        if subscription.get("state") == "disabled" or subscription["plugin_id"] != plugin["id"]:
            raise cdn_error("cdn_disabled_or_changed", "CDN 授权不属于当前插件或已关闭")
        if plugin.get("repo_external_id") and str(plugin["repo_external_id"]) != str(
            proof.get("id")
        ):
            raise cdn_error("cdn_repository_changed", "登记的仓库身份与 CDN 授权不一致", 403)
        if (
            proof.get("provider") != "github"
            or ref.provider != "github"
            or proof.get("mode") == "site_admin"
        ):
            raise cdn_error("cdn_authorization_required", "GitHub App 授权与仓库来源不符", 403)
        current = await recheck_installation(
            store,
            settings,
            proof,
            ref.normalized_repo,
            transport=github_app_transport,
            installation_repository_loader=installation_repository_loader,
        )
        return user, current
    if ref.provider in THIRD_PARTY_PROVIDERS:
        if proof.get("mode") == "site_admin":
            if not is_admin(user):
                raise cdn_error("cdn_role_changed", "CDN 授权人的管理权限已失效", 403)
        if (
            not _same_repo_key(proof.get("repo"), ref.normalized_repo)
            or not proof.get("id")
            or not proof.get("owner_id")
        ):
            raise cdn_error("cdn_authorization_required", "请重新开启 CDN 以验证仓库权限", 403)
        if hasattr(store, "get_active_git_repository_binding"):
            binding = await store_call(
                store, "get_active_git_repository_binding", ref.normalized_repo
            )
            if not binding or str(binding.get("user_id") or "") != str(user["id"]):
                raise cdn_error("git_binding_revoked", "仓库归属绑定已撤销或变更", 403)
            if proof.get("binding_generation") and int(
                binding.get("binding_generation") or 0
            ) != int(proof["binding_generation"]):
                raise cdn_error("git_binding_changed", "仓库绑定代次已变化，请重新开启 CDN", 403)
        if settings is None:
            raise cdn_error("cdn_provider_unconfigured", "缺少第三方 Git 平台运行时配置", 503)
        adapter = (
            adapter_factory(settings, ref.provider)
            if adapter_factory is not None
            else get_provider_adapter(settings, ref.provider)
        )
        _, token_set = await ensure_valid_provider_token(
            store, settings, user, ref.provider, adapter=adapter
        )
        try:
            current_proof = await adapter.verify_repository_access(
                ref,
                user_id=str(user["id"]),
                token_set=token_set,
                expected_repository_id=str(proof["id"]),
            )
        except GitSourceError as exc:
            if exc.status_code == 409 and token_set.refresh_token:
                _, token_set = await ensure_valid_provider_token(
                    store, settings, user, ref.provider, adapter=adapter, force_refresh=True
                )
                try:
                    current_proof = await adapter.verify_repository_access(
                        ref,
                        user_id=str(user["id"]),
                        token_set=token_set,
                        expected_repository_id=str(proof["id"]),
                    )
                except GitSourceError as retry_exc:
                    raise cdn_error(
                        retry_exc.code, retry_exc.message, retry_exc.status_code
                    ) from retry_exc
            else:
                raise cdn_error(exc.code, exc.message, exc.status_code) from exc
        if (
            str(current_proof.repo_external_id) != str(proof["id"])
            or str(current_proof.owner_id) != str(proof["owner_id"])
            or current_proof.normalized_repo != ref.normalized_repo
            or (
                proof.get("provider_user_id")
                and str(current_proof.provider_user_id) != str(proof["provider_user_id"])
            )
        ):
            raise cdn_error("cdn_repository_changed", "仓库身份或归属已变化，需要重新授权", 403)
        return user, {
            "provider": ref.provider,
            "ref": ref,
            "proof": current_proof,
            "adapter": adapter,
        }

    if proof.get("mode") == "site_admin":
        if not is_admin(user):
            raise cdn_error("cdn_role_changed", "CDN 授权人的管理权限已失效", 403)
    elif str(user.get("github_id") or user["id"]) != str(proof.get("github_user_id") or ""):
        raise cdn_error("cdn_identity_changed", "CDN 授权的 GitHub 身份已变化", 403)
    canonical = normalize_github_repo(plugin["repo"])
    if (
        not _same_github_repo(proof.get("repo"), canonical)
        or not proof.get("id")
        or not proof.get("owner_id")
    ):
        raise cdn_error("cdn_authorization_required", "请重新开启 CDN 以验证仓库权限", 403)
    if loader is None:
        raise cdn_error("site_github_authorization_unavailable", "站点仓库复核尚未配置", 503)
    current = await loader(canonical)
    if (
        current.get("private") is not False
        or current.get("archived") is not False
        or current.get("disabled", False) is not False
    ):
        raise cdn_error("cdn_repository_unavailable", "CDN 仅支持公开且未归档的仓库", 403)
    current_repo = resolved_github_repo_url(f"https://github.com/{current.get('full_name') or ''}")
    if (
        str(current.get("id")) != str(proof["id"])
        or str((current.get("owner") or {}).get("id")) != str(proof["owner_id"])
        or current_repo != canonical
    ):
        raise cdn_error("cdn_repository_changed", "仓库身份或归属已变化，需要重新授权", 403)
    return user, current


def _cdn_blocked_event(
    claim: Mapping[str, Any], plugin: Mapping[str, Any], error_code: str
) -> dict[str, Any]:
    plugin_id, generation, version = CdnSubscriptions.key(claim)
    return {
        "event_type": "cdn_review_blocked",
        "aggregate_type": "plugin_cdn_subscription",
        "aggregate_id": plugin_id,
        "recipient_user_id": plugin["owner_user_id"],
        "payload": {
            "plugin_name": plugin["name"],
            "version": claim["observed_version"] or version,
            "error_code": error_code,
        },
        "dedupe_key": f"cdn_review_blocked:{plugin_id}:{generation}:{version}:{error_code}",
    }


async def process_cdn_reviews(
    app: FastAPI,
    *,
    repository_loader: Callable[[str], Awaitable[Mapping[str, Any]]],
    limit: int = 2,
) -> int:
    from .artifacts.publication import retry_publish_job
    from .artifacts.service import ArtifactServiceError  # Avoid the repository/CDN import cycle.

    runtime = app.state.artifact_runtime
    if not runtime.available or runtime.service is None:
        return 0
    # Claiming is the point where a queued CDN request turns into a new review batch. During
    # review maintenance the requests stay queued with their leases untouched and are claimed by
    # the same identity once maintenance ends.
    if review_maintenance_enabled(runtime):
        return 0
    settings = await runtime_github_app_settings(app)
    subscriptions = CdnSubscriptions(app.state.store, repository=runtime.repository)
    claims = await subscriptions.claim(limit)

    async def process_claim(claim: Mapping[str, Any]) -> None:
        plugin: Mapping[str, Any] | None = None
        try:
            async with asyncio.timeout(180):
                plugin = await store_call(app.state.store, "get_plugin", claim["plugin_id"])
                if not plugin:
                    raise cdn_error("plugin_not_found", "插件不存在", 404)
                user, repository = await verify_subscription(
                    app.state.store,
                    plugin,
                    claim,
                    repository_loader,
                    settings=settings,
                    github_app_transport=getattr(app.state, "github_app_transport", None),
                    adapter_factory=getattr(app.state, "git_provider_adapter_factory", None),
                )
                ensure_cdn_submission_allowed(user)
                target = ReviewSource(**claim["source_target"])
                if not _same_repo_key(target.repo, normalize_git_repo_key(plugin["repo"])) or (
                    target.repo_external_id != str(claim["authorization"]["id"])
                ):
                    raise cdn_error("cdn_repository_changed", "送审目标与已授权仓库不一致", 403)
                if claim["artifact_id"]:
                    # The artifact and its first job committed before the previous lease finished.
                    await subscriptions.finish(claim, artifact_id=claim["artifact_id"])
                    return
                publications = await runtime.repository.list_current_publications([plugin["id"]])
                published = publications.get(plugin["id"], {})
                if (
                    published.get("publication_status") == "published"
                    and version_key(published.get("version")) == claim["requested_version"]
                    and _same_cdn_repo(published.get("source_repo"), plugin["repo"])
                ):
                    if pinned_review_version(published) != claim["requested_version"]:
                        raise cdn_error("review_version_mismatch", "已发布包与送审版本不一致")
                    if not matches_review_source(published, target):
                        raise cdn_error(
                            "review_source_conflict", "此版本已发布，源码目标与原包不一致"
                        )
                    original = (published.get("submitted_by_snapshot") or {}).get(
                        "repository_authorization"
                    ) or {}
                    bound = claim["authorization"]
                    if uses_installation(original) or uses_installation(bound):
                        matches = same_subscription_scope(original, bound)
                    else:
                        matches = all(
                            str(original.get(key)) == str(bound.get(key))
                            for key in (
                                "id",
                                "owner_id",
                                "plugin_owner_user_id",
                                "binding_generation",
                            )
                        )
                    if not matches:
                        raise cdn_error("cdn_repository_changed", "已发布版本的仓库授权不一致", 403)
                    await subscriptions.finish(claim, artifact_id=published["id"])
                    return
                automatic_proof = {
                    **claim["authorization"],
                    "mode": "cdn_subscription",
                    "origin": "automatic_cdn_update",
                }
                automatic_proof.pop("acting_user_id", None)
                actor = {**user, "_repository_authorization": automatic_proof}
                if (
                    target.kind.startswith("release_")
                    and version_key(target.ref) != claim["requested_version"]
                ):
                    raise cdn_error("release_version_mismatch", "GitHub Release 与送审版本不一致")
                artifact = await runtime.service.submit_review_source(
                    plugin=plugin,
                    user=actor,
                    target=target,
                    observed_version=claim["observed_version"],
                    git_adapter=repository.get("adapter"),
                    review_claim=claim,
                )
                if artifact["review_status"] == "approved" and artifact["publication_status"] in {
                    "unpublished",
                    "publish_failed",
                }:
                    jobs = await runtime.repository.list_artifact_jobs(artifact["id"])
                    if not any(
                        job["type"] == "publish" and job["status"] in {"queued", "running"}
                        for job in jobs
                    ):
                        approved = await runtime.repository.get_publication_artifact(artifact["id"])
                        if approved is None:
                            raise cdn_error("artifact_not_found", "已批准的审查包不存在", 404)
                        try:
                            job = retry_publish_job(approved, jobs, suppress_email=False)
                        except ValueError as exc:
                            raise cdn_error(
                                getattr(exc, "code", str(exc)), "原发布任务或授权不允许重试"
                            ) from exc
                        await runtime.repository.enqueue_job(job)
                await subscriptions.finish(claim, artifact_id=artifact["id"])
                return
        except HTTPException as exc:
            code = (
                exc.detail.get("code") if isinstance(exc.detail, dict) else None
            ) or "cdn_review_unavailable"
            blocked = exc.status_code in PERMANENT_CDN_HTTP_STATUSES
        except Exception as exc:
            blocked = (
                (isinstance(exc, GithubSourceError) and not exc.retryable)
                or (
                    isinstance(exc, GitSourceError)
                    and not exc.retryable
                    and exc.status_code in PERMANENT_CDN_HTTP_STATUSES
                )
                or isinstance(exc, (PrecheckError, CdnPublicationError))
                or (isinstance(exc, ArtifactStorageError) and exc.code == "archive_too_large")
                or (
                    isinstance(exc, ArtifactServiceError)
                    and exc.status_code in PERMANENT_CDN_HTTP_STATUSES
                )
            )
            code = str(getattr(exc, "code", "cdn_review_unavailable"))

        notification = None
        if blocked and plugin and plugin.get("owner_user_id"):
            notification = _cdn_blocked_event(claim, plugin, code)
        await subscriptions.finish(
            claim, error_code=code, blocked=blocked, notification=notification
        )

    await asyncio.gather(*(process_claim(claim) for claim in claims))
    return len(claims)
