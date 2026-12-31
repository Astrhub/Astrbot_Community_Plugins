"""PostgreSQL admission and atomic replacement of an owner's review target."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg
from fastapi import HTTPException

from ..cdn import _same_cdn_repo, cdn_enabled, cdn_error, cdn_generation
from ..git_sources.models import RepositoryRef, parse_repository_ref
from ..github_app_recheck import lock_installation_grant, matches_binding, uses_installation
from ..plugin_name import plugin_name_key
from .author_rereview_mail import suppress_review_email
from .author_rereview_observation import accept_observation
from .manual_review import REVIEW_JOB_TYPES
from .models import new_domain_id
from .quarantine_cleanup import quarantine_lock_id
from .repository import ConnectionLike, PgArtifactRepository
from .whitelist import matches_authorized_repository, precheck_job


def _as_asyncpg_connection(db: ConnectionLike) -> asyncpg.Connection:
    if isinstance(db, asyncpg.Connection):
        return db
    connection = getattr(db, "_con", None)
    if not isinstance(connection, asyncpg.Connection):
        raise RuntimeError("database connection proxy is released")
    return connection


def _record_dict(record: asyncpg.Record) -> dict[str, Any]:
    return {key: record[key] for key in record.keys()}


WINDOW_LIMIT = 5
FETCH_SECONDS = 240
REREVIEW_MODES = frozenset({"git_refresh", "reuse_existing", "upload_new"})


def rereview_request_digest(**fields: Any) -> str:
    canonical = json.dumps(fields, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _matches_rereview_subscription(
    proof: Mapping[str, Any],
    repo: str,
    owner_user_id: str,
    market_repo_id: str | None,
) -> bool:
    if not isinstance(proof, Mapping):
        return False
    if str(proof.get("user_id") or "") == owner_user_id:
        return matches_authorized_repository(proof, repo, owner_user_id, market_repo_id)
    if (
        uses_installation(proof)
        or not proof.get("management_grant_id")
        or not proof.get("user_id")
        or proof.get("plugin_owner_user_id") != owner_user_id
        or proof.get("mode") == "site_admin"
    ):
        return False
    return matches_authorized_repository(
        {**proof, "user_id": owner_user_id}, repo, owner_user_id, market_repo_id
    )


@dataclass(frozen=True)
class Consent:
    plugin_id: str
    actor_id: str
    ref: RepositoryRef
    generation: int
    authorization: Mapping[str, Any]
    owner_user_id: str = ""
    grant_id: str = ""

    @classmethod
    def from_plugin(
        cls,
        plugin: Mapping[str, Any],
        user_id: str,
        subscription: Mapping[str, Any] | None,
        *,
        owner_user_id: str | None = None,
        grant_id: str = "",
    ) -> Consent:
        owner_id = str(owner_user_id or plugin.get("owner_user_id") or "")
        if not user_id or not owner_id:
            raise cdn_error("plugin_owner_required", "只能重新审查自己名下或协管的插件", 403)
        if (
            not cdn_enabled(plugin)
            or not subscription
            or subscription["generation"] != cdn_generation(plugin)
            or subscription["state"] == "disabled"
        ):
            raise cdn_error("cdn_disabled_or_changed", "请先核对并开启此插件的 CDN 授权")
        ref = parse_repository_ref(plugin["repo"])
        if (plugin.get("repo_provider") or ref.provider) != ref.provider or (
            plugin.get("normalized_repo") or ref.normalized_repo
        ) != ref.normalized_repo:
            raise cdn_error("repository_changed", "登记的仓库平台或地址与仓库标识不符")
        proof = subscription["authorization"]
        if not _matches_rereview_subscription(
            proof, ref.repo_url, owner_id, plugin.get("repo_external_id")
        ):
            raise cdn_error("cdn_authorization_required", "CDN 授权与登记的仓库或所有者不符", 403)
        return cls(
            plugin["id"], user_id, ref, subscription["generation"], proof, owner_id, grant_id
        )

    @property
    def provider_user_id(self) -> str:
        key = "github_user_id" if self.ref.provider == "github" else "provider_user_id"
        return str(self.authorization.get(key) or "")


async def _locked_target(
    db: ConnectionLike,
    target_id: str,
    consent: Consent,
    *,
    mode: str = "git_refresh",
    actor_proof: Mapping[str, Any] | None = None,
) -> asyncpg.Record:
    row = await db.fetchrow(
        """SELECT a.*, p.name AS plugin_name, p.owner_user_id, p.repo, p.repo_external_id,
                  p.repo_provider, p.normalized_repo,
                  p.current_artifact_id, p.metadata AS cdn, p.hosting_mode, p.repo_version, p.version_updated_at
             FROM plugin_artifacts a JOIN market_plugins p ON p.id=a.plugin_id
            WHERE a.id=$1 FOR NO KEY UPDATE OF a,p""",
        target_id,
    )
    owner_id = consent.owner_user_id or consent.actor_id
    if not row or row["plugin_id"] != consent.plugin_id or row["owner_user_id"] != owner_id:
        raise cdn_error("plugin_owner_required", "插件所有者已变化", 403)
    plugin = {**row["cdn"], **dict(row), "id": row["plugin_id"]}
    if plugin.get("hosting_mode") == "zip":
        if not cdn_enabled(plugin) or cdn_generation(plugin) != consent.generation:
            raise cdn_error("cdn_disabled_or_changed", "纯 ZIP 插件 CDN 状态已变化")
        if str(row["source_repo"] or ""):
            raise cdn_error("repository_changed", "纯 ZIP 审查记录不能包含 Git 仓库")
        if consent.grant_id:
            active_grant = await db.fetchval(
                """SELECT true FROM plugin_management_grants g
                   WHERE g.id=$1 AND g.grantee_user_id=$2 AND g.owner_user_id=$3
                     AND g.status='active' AND (g.scope='all_future' OR EXISTS (
                       SELECT 1 FROM plugin_management_grant_plugins gp
                        WHERE gp.grant_id=$1 AND gp.plugin_id=$4)) FOR SHARE OF g""",
                consent.grant_id,
                consent.actor_id,
                owner_id,
                consent.plugin_id,
            )
            if not active_grant:
                raise cdn_error("plugin_management_grant_revoked", "协管授权已失效", 403)
        user_id = await db.fetchval(
            "SELECT id FROM market_users WHERE id=$1 AND (muted_until IS NULL OR muted_until<=now()) FOR SHARE",
            consent.actor_id,
        )
        if not user_id:
            raise cdn_error("user_muted", "账号不可提交插件版本", 403)
        return row
    sub = await db.fetchrow(
        'SELECT generation, state, "authorization" '
        "FROM plugin_cdn_subscriptions WHERE plugin_id=$1 FOR UPDATE",
        consent.plugin_id,
    )
    if (
        Consent.from_plugin(
            plugin,
            consent.actor_id,
            sub,
            owner_user_id=owner_id,
            grant_id=consent.grant_id,
        )
        != consent
    ):
        raise cdn_error("cdn_disabled_or_changed", "取包期间 CDN 授权已变化")
    if consent.grant_id:
        active_grant = await db.fetchval(
            """SELECT true FROM plugin_management_grants g
                WHERE g.id=$1 AND g.grantee_user_id=$2 AND g.owner_user_id=$3 AND g.status='active'
                  AND (g.scope='all_future' OR EXISTS (
                      SELECT 1 FROM plugin_management_grant_plugins gp
                       WHERE gp.grant_id=g.id AND gp.plugin_id=$4))
                FOR SHARE""",
            consent.grant_id,
            consent.actor_id,
            owner_id,
            consent.plugin_id,
        )
        if not active_grant:
            raise cdn_error(
                "plugin_management_grant_revoked", "协作者管理授权已撤销、退出或不再覆盖该插件", 403
            )
    subscription_grant_id = (
        ""
        if uses_installation(consent.authorization)
        else str(consent.authorization.get("management_grant_id") or "")
    )
    if subscription_grant_id and subscription_grant_id != consent.grant_id:
        subscription_grant_active = await db.fetchval(
            """SELECT true FROM plugin_management_grants g
                WHERE g.id=$1 AND g.grantee_user_id=$2 AND g.owner_user_id=$3 AND g.status='active'
                  AND (g.scope='all_future' OR EXISTS (
                      SELECT 1 FROM plugin_management_grant_plugins gp
                       WHERE gp.grant_id=g.id AND gp.plugin_id=$4))
                FOR SHARE""",
            subscription_grant_id,
            str(consent.authorization.get("user_id") or ""),
            owner_id,
            consent.plugin_id,
        )
        if not subscription_grant_active:
            raise cdn_error(
                "plugin_management_grant_revoked", "协作者管理授权已撤销、退出或不再覆盖该插件", 403
            )
    ref = consent.ref
    if parse_repository_ref(row["source_repo"]).normalized_repo != ref.normalized_repo:
        raise cdn_error("repository_changed", "旧审查记录不属于当前登记仓库")
    if mode != "git_refresh":
        user_id = await db.fetchval(
            "SELECT id FROM market_users WHERE id=$1 AND (muted_until IS NULL OR muted_until<=now()) FOR SHARE",
            consent.actor_id,
        )
        if not user_id:
            raise cdn_error("user_muted", "账号不可提交插件版本", 403)
        return row
    if uses_installation(consent.authorization):
        user_id = await db.fetchval(
            "SELECT id FROM market_users WHERE id=$1 AND (muted_until IS NULL OR muted_until<=now()) FOR SHARE",
            consent.actor_id,
        )
        if not user_id:
            raise cdn_error("user_muted", "账号不可提交插件版本", 403)
    else:
        effective_proof = actor_proof or consent.authorization
        provider_user_id = str(
            (
                effective_proof.get("github_user_id")
                if ref.provider == "github"
                else effective_proof.get("provider_user_id")
            )
            or ""
        )
        identity = await db.fetchval(
            """SELECT i.id FROM market_oauth_identities i JOIN market_users u ON u.id=i.user_id
                WHERE i.user_id=$1 AND i.provider=$2 AND i.instance_url=$3 AND i.provider_user_id=$4
                  AND ($2 <> 'github' OR COALESCE(NULLIF(u.github_id,''),u.id)=$4)
                  AND i.revoked_at IS NULL AND (u.muted_until IS NULL OR u.muted_until <= now())
                FOR SHARE OF i,u""",
            consent.actor_id,
            ref.provider,
            ref.instance_url,
            provider_user_id,
        )
        if not identity:
            raise cdn_error(
                "oauth_binding_required", "账号不可提交或对应平台的 OAuth 绑定已失效", 403
            )
    if uses_installation(consent.authorization):
        await lock_installation_grant(db, consent.authorization, ref.normalized_repo)
    await db.execute(
        "SELECT pg_advisory_xact_lock_shared(hashtextextended($1,0))",
        f"git_binding:{ref.normalized_repo}",
    )
    binding = await db.fetchrow(
        """SELECT * FROM market_git_repository_bindings WHERE lower(normalized_repo)=$1
            ORDER BY binding_generation DESC LIMIT 1 FOR SHARE""",
        ref.normalized_repo,
    )
    effective_proof = actor_proof or consent.authorization
    if not matches_binding(effective_proof, binding) or (
        binding and not _same_cdn_repo(binding["repo_url"], ref.repo_url)
    ):
        raise cdn_error("git_binding_changed", "仓库绑定已撤销或变更，请重新授权", 403)
    return row


def _validate_target_source_type(row: Mapping[str, Any] | asyncpg.Record, mode: str) -> None:
    if mode not in REREVIEW_MODES:
        raise cdn_error("invalid_rereview_mode", "不支持的重审模式", 400)
    data = dict(row)
    source_type = str(data.get("source_type") or "")
    if mode == "git_refresh":
        if source_type not in {"github", "git"}:
            raise cdn_error(
                "invalid_rereview_mode", "手工上传 ZIP 版本必须显式使用 ZIP 重审模式", 400
            )
        return
    if source_type != "upload":
        raise cdn_error("invalid_rereview_mode", "Git 来源版本不支持 ZIP 重审模式", 400)
    if str(data.get("source_commit_sha") or ""):
        raise cdn_error("invalid_rereview_mode", "ZIP 重审目标不能包含 Git 提交哈希", 400)


async def _require_replaceable(db: ConnectionLike, row: asyncpg.Record) -> None:
    if (
        row["review_status"] in {"approved", "withdrawn"}
        or row["publication_status"] != "unpublished"
        or row["current_artifact_id"] == row["id"]
        or row["published_key"]
        or row["published_at"]
        or await db.fetchval(
            "SELECT EXISTS(SELECT 1 FROM plugin_artifacts WHERE supersedes_artifact_id=$1 "
            "AND review_status <> 'withdrawn')",
            row["id"],
        )
    ):
        raise cdn_error("rereview_target_changed", "该版本已获批、已发布或已被替代，请刷新工作台")


async def quota_retry_after(
    db: ConnectionLike, actor_id: str, at: datetime | None = None
) -> int | None:
    raw = await db.fetchval(
        """SELECT ceil(extract(epoch FROM min(started_at) + interval '3600 seconds'
                      - COALESCE($2::timestamptz, statement_timestamp())))::int
              FROM author_rereview_requests WHERE actor_id=$1
               AND started_at > COALESCE($2::timestamptz, statement_timestamp()) - interval '3600 seconds'
            HAVING count(*) >= $3""",
        actor_id,
        at,
        WINDOW_LIMIT,
    )
    return int(raw) if raw is not None else None


class AuthorRereviewStore:
    def __init__(self, repository: PgArtifactRepository) -> None:
        self.repository = repository
        self.pool: asyncpg.Pool = repository.store._pool()

    async def reserve(
        self,
        consent: Consent,
        target_id: str,
        key: UUID,
        *,
        mode: str = "git_refresh",
        request_sha256: str = "",
        actor_proof: Mapping[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        if mode not in REREVIEW_MODES:
            raise cdn_error("invalid_rereview_mode", "不支持的重审模式", 400)
        async with self.pool.acquire() as db, db.transaction():
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                f"author_rereview:{consent.actor_id}",
            )
            target = await _locked_target(
                db, target_id, consent, mode=mode, actor_proof=actor_proof
            )
            await db.execute(
                """UPDATE author_rereview_requests SET state='failed', result='{"code":"rereview_expired"}'
                    WHERE plugin_id=$1 AND state='fetching'
                      AND started_at <= statement_timestamp() - $2 * interval '1 second'""",
                consent.plugin_id,
                FETCH_SECONDS,
            )
            prior = await db.fetchrow(
                "SELECT * FROM author_rereview_requests WHERE actor_id=$1 AND request_key=$2",
                consent.actor_id,
                key,
            )
            if prior:
                prior_data = dict(prior)
                prior_mode = str(prior_data.get("mode") or "git_refresh")
                prior_sha = str(prior_data.get("request_sha256") or "")
                if (
                    prior["target_id"] != target_id
                    or prior_mode != mode
                    or (prior_sha and prior_sha != request_sha256)
                ):
                    raise cdn_error(
                        "idempotency_key_conflict",
                        "请求标识已用于其他版本、模式或包内容",
                        409,
                    )
                if prior["state"] == "completed":
                    cached = dict(prior["result"] or {})
                    cached.setdefault("mode", prior_mode)
                    return prior["id"], cached
                if prior["state"] == "failed":
                    raise cdn_error(prior["result"]["code"], "上次请求未完成，请发起新的重审请求")
                raise cdn_error("rereview_in_progress", "这个请求正在处理，请稍后刷新")
            _validate_target_source_type(target, mode)
            await _require_replaceable(db, target)
            retry_after = await quota_retry_after(db, consent.actor_id)
            if retry_after:
                message = f"所有插件合计每 3600 秒最多重审 5 次，请在 {retry_after} 秒后重试"
                raise HTTPException(
                    429,
                    {"code": "rereview_rate_limited", "error": message},
                    headers={"Retry-After": str(retry_after)},
                )
            if await db.fetchval(
                "SELECT id FROM author_rereview_requests WHERE plugin_id=$1 AND state='fetching'",
                consent.plugin_id,
            ):
                raise cdn_error("rereview_in_progress", "这个插件正在处理重审请求，请稍后刷新")
            request_id = new_domain_id("rereview")
            cdn_meta = target["cdn"] if isinstance(target["cdn"], Mapping) else {}
            listing_fetched_at = cdn_meta.get("github_sync_fetched_at")
            await db.execute(
                """INSERT INTO author_rereview_requests (
                       id, actor_id, request_key, plugin_id, target_id, mode, request_sha256,
                       state, listing_version, listing_version_updated_at, listing_fetched_at
                   ) VALUES ($1,$2,$3,$4,$5,$6,$7,'fetching',$8,$9,$10)""",
                request_id,
                consent.actor_id,
                key,
                consent.plugin_id,
                target_id,
                mode,
                request_sha256,
                str(target["repo_version"] or ""),
                target["version_updated_at"],
                str(listing_fetched_at) if listing_fetched_at is not None else None,
            )
            return request_id, None

    async def fail(self, request_id: str, code: str) -> None:
        await self.pool.execute(
            """UPDATE author_rereview_requests SET state='failed', result=$2::jsonb
                WHERE id=$1 AND state='fetching'""",
            request_id,
            {"code": code},
        )

    async def find_source(
        self,
        plugin_id: str,
        digest: str,
        size: int,
        commit: str = "",
        branch: str = "",
        *,
        source_type: str | None = None,
        db: ConnectionLike | None = None,
    ) -> asyncpg.Record | None:
        return await (db or self.pool).fetchrow(
            """SELECT a.* FROM plugin_artifacts a WHERE plugin_id=$1
                  AND archive_sha256=$2 AND size_bytes=$3
                ORDER BY ($6::text IS NOT NULL AND source_type=$6) DESC,
                         (source_commit_sha=$4 AND source_ref=$5) DESC,
                         (review_status IN ('quarantined','prechecking','scanning','pending_review')) DESC,
                         created_at DESC, id DESC LIMIT 1"""
            + (" FOR NO KEY UPDATE NOWAIT" if db else ""),
            plugin_id,
            digest,
            size,
            commit,
            branch,
            source_type,
        )

    async def finish(
        self,
        consent: Consent,
        target_id: str,
        request_id: str,
        candidate: dict[str, Any],
        tree: str,
        reuse: Mapping[str, Any] | None,
        *,
        mode: str = "git_refresh",
        actor_proof: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if mode not in REREVIEW_MODES:
            raise cdn_error("invalid_rereview_mode", "不支持的重审模式", 400)
        observed_sha = candidate["archive_sha256"]
        lock_keys = sorted(
            {
                key
                for key in (
                    str(candidate.get("quarantine_key") or ""),
                    str(reuse["quarantine_key"] or "") if reuse else "",
                )
                if key
            }
        )
        async with self.pool.acquire() as db, db.transaction():
            for lock_key in lock_keys:
                await db.execute(
                    "SELECT pg_advisory_xact_lock($1::bigint)",
                    quarantine_lock_id(lock_key),
                )
            target = await _locked_target(
                db, target_id, consent, mode=mode, actor_proof=actor_proof
            )
            reservation = await db.fetchrow(
                """SELECT * FROM author_rereview_requests WHERE id=$1 AND target_id=$2 AND state='fetching'
                    AND started_at > statement_timestamp() - $3 * interval '1 second' FOR UPDATE""",
                request_id,
                target_id,
                FETCH_SECONDS,
            )
            if not reservation:
                raise cdn_error("rereview_expired", "取包请求已过期，请重新发起重审")
            reservation_mode = str(dict(reservation).get("mode") or "git_refresh")
            if reservation_mode != mode:
                raise cdn_error("idempotency_key_conflict", "重审模式与预留请求不一致", 409)
            _validate_target_source_type(target, mode)
            await _require_replaceable(db, target)
            current_name = plugin_name_key(target["plugin_name"])
            reserved_name = plugin_name_key(
                candidate["submitted_by_snapshot"]["author_rereview"]["plugin_name"]
            )
            if current_name != reserved_name:
                raise cdn_error("plugin_name_changed", "取包期间登记名称已变化")
            version = candidate["normalized_version"]
            if await db.fetchval(
                """SELECT EXISTS(SELECT 1 FROM plugin_artifacts WHERE plugin_id=$1 AND normalized_version=$2
                    AND (review_status='approved' OR publication_status <> 'unpublished' OR published_key IS NOT NULL))""",
                consent.plugin_id,
                version,
            ):
                raise cdn_error("version_already_approved", "该版本已获批或已发布，请使用新版本号")
            same = await self.find_source(
                consent.plugin_id,
                observed_sha,
                candidate["size_bytes"],
                candidate["source_commit_sha"],
                candidate["source_ref"],
                source_type=candidate["source_type"],
                db=db,
            )
            same_id = same["id"] if same is not None else None
            reuse_id = reuse["id"] if reuse is not None else None
            if same_id != reuse_id:
                raise cdn_error("rereview_source_changed", "相同源码已有新的审查记录，请刷新工作台")
            if same is not None and (
                same["review_status"] == "approved"
                or same["publication_status"] != "unpublished"
                or same["published_key"]
                or same["published_at"]
            ):
                raise cdn_error("version_already_approved", "这份源码已获批或已发布")
            stable_id = await db.fetchval(
                """SELECT id FROM plugin_artifacts WHERE id=$1 AND plugin_id=$2
                    AND review_status='approved' AND publication_status='published' FOR SHARE""",
                target["current_artifact_id"],
                consent.plugin_id,
            )
            merge_target: asyncpg.Record | None = None
            if same is not None and await _review_in_progress(db, same):
                if _same_review_target(_record_dict(same), candidate, stable_id, consent):
                    merge_target = same
            if merge_target is not None:
                candidate_id = merge_target["id"]
                outcome = "merged"
            else:
                candidate_id = candidate["id"]
                outcome = "rescanned" if same is not None else "new_candidate"
                if mode == "reuse_existing":
                    expected_root_id = str(target["archive_root_id"] or target["id"])
                    if (
                        observed_sha != target["archive_sha256"]
                        or int(candidate["size_bytes"]) != int(target["size_bytes"])
                        or str(candidate["quarantine_key"]) != str(target["quarantine_key"])
                    ):
                        raise cdn_error(
                            "rereview_source_changed", "原隔离包记录已变化，请刷新工作台"
                        )
                    candidate.update(
                        archive_root_id=expected_root_id,
                        quarantine_key=target["quarantine_key"],
                    )
                elif same is not None:
                    candidate.update(
                        archive_root_id=same["archive_root_id"] or same["id"],
                        quarantine_key=same["quarantine_key"],
                    )
                candidate["base_artifact_id"] = stable_id
                inserted = await self.repository._insert_artifact(db, candidate_id, candidate)
                if not inserted:
                    raise cdn_error("rereview_source_changed", "相同源码刚刚进入审查，请刷新工作台")
                await self.repository._insert_initial_job(db, precheck_job(candidate_id), None)
            if mode == "git_refresh":
                await accept_observation(
                    _as_asyncpg_connection(db),
                    _record_dict(target),
                    _record_dict(reservation),
                    candidate,
                    candidate_id,
                    consent.generation,
                )
            result = {
                "outcome": outcome,
                "mode": mode,
                "artifact_id": candidate_id,
                "previous_artifact_id": target_id,
                "previous_normalized_version": target["normalized_version"],
                "normalized_version": version,
                "source_commit_sha": candidate["source_commit_sha"],
            }
            if candidate_id != target_id:
                await _withdraw(db, target_id)
            await suppress_review_email(db, {target_id, candidate_id})
            evidence = {
                **result,
                "request_id": request_id,
                "observed_archive_sha256": observed_sha,
                "tree_sha256": tree,
                "previous_archive_sha256": target["archive_sha256"],
            }
            await _audit(
                db,
                target_id,
                consent.actor_id,
                target["review_status"],
                "withdrawn" if candidate_id != target_id else target["review_status"],
                evidence,
                mode=mode,
            )
            if candidate_id != target_id:
                status = (
                    merge_target["review_status"] if merge_target is not None else "quarantined"
                )
                await _audit(
                    db, candidate_id, consent.actor_id, status, status, evidence, mode=mode
                )
            await db.execute(
                """INSERT INTO outbox_events (id,event_type,aggregate_type,aggregate_id,recipient_user_id,payload,dedupe_key)
                   VALUES ($1,'artifact_author_rereview','artifact',$2,$3,$4::jsonb,$5)""",
                new_domain_id("outbox"),
                candidate_id,
                consent.actor_id,
                result,
                request_id,
            )
            await db.execute(
                "UPDATE author_rereview_requests SET state='completed', result=$2::jsonb WHERE id=$1",
                request_id,
                result,
            )
            return result


def _same_review_target(
    same: Mapping[str, Any],
    candidate: Mapping[str, Any],
    stable_id: str | None,
    consent: Consent,
) -> bool:
    same_data = dict(same)
    submitted = same_data.get("submitted_by_snapshot") or {}
    previous = submitted.get("repository_authorization") or {}
    snapshot = submitted.get("review_snapshot") or {}
    if candidate["source_type"] == "upload":
        same_version = (
            same_data.get("normalized_version")
            or snapshot.get("normalized_package_version")
            or candidate["normalized_version"]
        )
        snapshot_generation = snapshot.get("cdn_generation")
        return (
            same_data.get("submitted_by") == consent.actor_id
            and same_data.get("source_type") == "upload"
            and same_data.get("source_repo") == candidate["source_repo"]
            and same_data.get("archive_sha256") == candidate["archive_sha256"]
            and same_data.get("size_bytes") == candidate["size_bytes"]
            and not str(same_data.get("source_commit_sha") or "")
            and not str(same_data.get("source_ref") or "")
            and not submitted.get("github_release")
            and (
                not same_data.get("base_artifact_id")
                or same_data.get("base_artifact_id") == stable_id
            )
            and snapshot.get("source_target") is None
            and snapshot_generation in (None, consent.generation)
            and same_version == candidate["normalized_version"]
            and snapshot.get("archive_sha256") in (None, same_data.get("archive_sha256"))
            and (
                not previous
                or previous.get("plugin_owner_user_id")
                in (None, str(consent.owner_user_id or consent.actor_id))
            )
        )
    return (
        same_data["submitted_by"] == consent.actor_id
        and same_data["source_type"] == candidate["source_type"]
        and same_data["source_repo"] == candidate["source_repo"]
        and same_data["archive_sha256"] == candidate["archive_sha256"]
        and same_data["size_bytes"] == candidate["size_bytes"]
        and same_data["source_commit_sha"] == candidate["source_commit_sha"]
        and same_data["source_ref"] == candidate["source_ref"]
        and not submitted.get("github_release")
        and (not same_data["base_artifact_id"] or same_data["base_artifact_id"] == stable_id)
        and snapshot.get("source_target")
        == candidate["submitted_by_snapshot"]["review_snapshot"]["source_target"]
        and snapshot.get("cdn_generation") == consent.generation
        and snapshot.get("normalized_package_version") == candidate["normalized_version"]
        and snapshot.get("archive_sha256") == same_data["archive_sha256"]
        and all(
            previous.get(key)
            == candidate["submitted_by_snapshot"]["repository_authorization"].get(key)
            for key in (
                "provider",
                "id",
                "owner_id",
                "user_id",
                "plugin_owner_user_id",
                "binding_generation",
                "verification_method",
                "installation_id",
                "github_user_id",
                "provider_user_id",
            )
        )
    )


async def _review_in_progress(db: ConnectionLike, row: asyncpg.Record) -> bool:
    if row["review_status"] == "pending_review":
        return True
    if row["review_status"] not in {"quarantined", "prechecking", "scanning"}:
        return False
    return bool(
        await db.fetchval(
            """SELECT EXISTS(SELECT 1 FROM artifact_jobs WHERE artifact_id=$1 AND type=ANY($2::text[])
                        AND status IN ('queued','running') AND superseded_at IS NULL
                        AND stage_name IS DISTINCT FROM 'runtime:shadow')
                   OR EXISTS(SELECT 1 FROM external_review_requests
                             WHERE artifact_id=$1 AND request_state='active')
                   OR EXISTS(SELECT 1 FROM runtime_dispatches d JOIN review_runs r ON r.id=d.run_id
                             WHERE d.artifact_id=$1 AND d.status IN ('queued','running') AND r.tool_name <> 'runtime-shadow')""",
            row["id"],
            list(REVIEW_JOB_TYPES),
        )
    )


async def _withdraw(db: ConnectionLike, target_id: str) -> None:
    await db.execute(
        "UPDATE plugin_artifacts SET review_status='withdrawn', updated_at=now() WHERE id=$1",
        target_id,
    )
    await db.execute(
        """UPDATE artifact_jobs SET status='cancelled', completed_at=now(), updated_at=now(), lease_owner=NULL,
                  lease_expires_at=NULL WHERE artifact_id=$1 AND status IN ('queued','running')
                  AND (type=ANY($2::text[]) OR type='publish')""",
        target_id,
        list(REVIEW_JOB_TYPES),
    )
    await db.execute(
        """UPDATE external_review_requests
              SET request_state='cancelled', phase='cancelled', terminal_status='cancelled',
                  terminal_reason='superseded_by_author_rereview', finished_at=now(), updated_at=now()
            WHERE artifact_id=$1 AND request_state='active'""",
        target_id,
    )
    await db.execute(
        """UPDATE review_runs SET status='cancelled', completed_at=now(), error_code='author_rereview'
            WHERE artifact_id=$1 AND status IN ('queued','running')""",
        target_id,
    )
    await db.execute(
        """UPDATE runtime_dispatches SET status='cancelled', completed_at=now(), error_code='author_rereview',
                  lease_owner=NULL, lease_expires_at=NULL WHERE artifact_id=$1 AND status IN ('queued','running')""",
        target_id,
    )
    await db.execute(
        "UPDATE review_comments SET locked_at=now() WHERE artifact_id=$1 AND locked_at IS NULL",
        target_id,
    )


async def _audit(
    db: ConnectionLike,
    artifact_id: str,
    actor_id: str,
    before: str,
    after: str,
    evidence: Mapping[str, Any],
    *,
    mode: str = "git_refresh",
) -> None:
    reasons = {
        "git_refresh": "所有者从登记仓库默认分支重新拉取源码",
        "reuse_existing": "所有者复用现有隔离包重新发起审查",
        "upload_new": "所有者上传新 ZIP 重新发起审查",
    }
    await db.execute(
        """INSERT INTO review_decisions (id, artifact_id, reviewer_user_id, action, from_status, to_status,
                   reason, reviewer_nickname, source, idempotency_key, metadata, policy_version_id, policy_version)
           SELECT $1,a.id,$2,'author_rereview',$3,$4,$8,
                  '插件所有者','system',$5,$6::jsonb,a.policy_version_id,COALESCE(p.version,'p1')
             FROM plugin_artifacts a LEFT JOIN review_policies p ON p.id=a.policy_version_id WHERE a.id=$7""",
        new_domain_id("decision"),
        actor_id,
        before,
        after,
        f"{evidence['request_id']}:{artifact_id}",
        evidence,
        artifact_id,
        reasons.get(mode, reasons["git_refresh"]),
    )
