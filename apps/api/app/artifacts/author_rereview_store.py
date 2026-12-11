"""PostgreSQL admission and atomic replacement of an owner's review target."""

from __future__ import annotations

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
from .author_rereview_mail import suppress_review_email
from .author_rereview_observation import accept_observation
from .manual_review import REVIEW_JOB_TYPES
from .models import new_domain_id
from .repository import PgArtifactRepository
from .whitelist import matches_authorized_repository, precheck_job

WINDOW_LIMIT = 5
FETCH_SECONDS = 240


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
        plugin,
        user_id: str,
        subscription,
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
    db: asyncpg.Connection,
    target_id: str,
    consent: Consent,
    *,
    actor_proof: Mapping[str, Any] | None = None,
) -> asyncpg.Record:
    row = await db.fetchrow(
        """SELECT a.*, p.name AS plugin_name, p.owner_user_id, p.repo, p.repo_external_id,
                  p.repo_provider, p.normalized_repo,
                  p.current_artifact_id, p.metadata AS cdn, p.repo_version, p.version_updated_at
             FROM plugin_artifacts a JOIN market_plugins p ON p.id=a.plugin_id
            WHERE a.id=$1 FOR NO KEY UPDATE OF a,p""",
        target_id,
    )
    owner_id = consent.owner_user_id or consent.actor_id
    if not row or row["plugin_id"] != consent.plugin_id or row["owner_user_id"] != owner_id:
        raise cdn_error("plugin_owner_required", "插件所有者已变化", 403)
    sub = await db.fetchrow(
        'SELECT generation, state, "authorization" '
        "FROM plugin_cdn_subscriptions WHERE plugin_id=$1 FOR UPDATE",
        consent.plugin_id,
    )
    plugin = {**row["cdn"], **dict(row), "id": row["plugin_id"]}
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


async def _require_replaceable(db: asyncpg.Connection, row: asyncpg.Record) -> None:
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
    db: asyncpg.Connection, actor_id: str, at: datetime | None = None
) -> int | None:
    return await db.fetchval(
        """SELECT ceil(extract(epoch FROM min(started_at) + interval '3600 seconds'
                      - COALESCE($2::timestamptz, statement_timestamp())))::int
              FROM author_rereview_requests WHERE actor_id=$1
               AND started_at > COALESCE($2::timestamptz, statement_timestamp()) - interval '3600 seconds'
            HAVING count(*) >= $3""",
        actor_id,
        at,
        WINDOW_LIMIT,
    )


class AuthorRereviewStore:
    def __init__(self, repository: PgArtifactRepository) -> None:
        self.repository = repository
        self.pool = repository.store._pool()

    async def reserve(
        self,
        consent: Consent,
        target_id: str,
        key: UUID,
        *,
        actor_proof: Mapping[str, Any] | None = None,
    ) -> tuple[str, dict | None]:
        async with self.pool.acquire() as db, db.transaction():
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                f"author_rereview:{consent.actor_id}",
            )
            target = await _locked_target(db, target_id, consent, actor_proof=actor_proof)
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
                if prior["target_id"] != target_id:
                    raise cdn_error("idempotency_key_conflict", "请求标识已用于其他版本")
                if prior["state"] == "completed":
                    return prior["id"], prior["result"]
                if prior["state"] == "failed":
                    raise cdn_error(prior["result"]["code"], "上次请求未完成，请发起新的重审请求")
                raise cdn_error("rereview_in_progress", "这个请求正在拉取源码，请稍后刷新")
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
                raise cdn_error("rereview_in_progress", "这个插件正在拉取源码，请稍后刷新")
            request_id = new_domain_id("rereview")
            await db.execute(
                """INSERT INTO author_rereview_requests (
                       id, actor_id, request_key, plugin_id, target_id, state,
                       listing_version, listing_version_updated_at, listing_fetched_at
                   ) VALUES ($1,$2,$3,$4,$5,'fetching',$6,$7,$8)""",
                request_id,
                consent.actor_id,
                key,
                consent.plugin_id,
                target_id,
                target["repo_version"],
                target["version_updated_at"],
                target["cdn"].get("github_sync_fetched_at"),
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
        self, plugin_id: str, digest: str, size: int, commit: str, branch: str, *, db=None
    ) -> asyncpg.Record | None:
        return await (db or self.pool).fetchrow(
            """SELECT a.* FROM plugin_artifacts a WHERE plugin_id=$1
                  AND archive_sha256=$2 AND size_bytes=$3
                ORDER BY (source_commit_sha=$4 AND source_ref=$5) DESC,
                         (review_status IN ('quarantined','prechecking','scanning','pending_review')) DESC,
                         created_at DESC, id DESC LIMIT 1"""
            + (" FOR NO KEY UPDATE NOWAIT" if db else ""),
            plugin_id,
            digest,
            size,
            commit,
            branch,
        )

    async def finish(
        self,
        consent: Consent,
        target_id: str,
        request_id: str,
        candidate: dict,
        tree: str,
        reuse: Mapping | None,
        *,
        actor_proof: Mapping[str, Any] | None = None,
    ) -> dict:
        observed_sha = candidate["archive_sha256"]
        async with self.pool.acquire() as db, db.transaction():
            target = await _locked_target(db, target_id, consent, actor_proof=actor_proof)
            reservation = await db.fetchrow(
                """SELECT * FROM author_rereview_requests WHERE id=$1 AND target_id=$2 AND state='fetching'
                    AND started_at > statement_timestamp() - $3 * interval '1 second' FOR UPDATE""",
                request_id,
                target_id,
                FETCH_SECONDS,
            )
            if not reservation:
                raise cdn_error("rereview_expired", "取包请求已过期，请重新拉取源码")
            await _require_replaceable(db, target)
            if (
                target["plugin_name"]
                != candidate["submitted_by_snapshot"]["author_rereview"]["plugin_name"]
            ):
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
                db=db,
            )
            if (same and same["id"]) != (reuse and reuse["id"]):
                raise cdn_error("rereview_source_changed", "相同源码已有新的审查记录，请刷新工作台")
            if same and (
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
            in_progress = same and await _review_in_progress(db, same)
            merge = in_progress and _same_review_target(same, candidate, stable_id, consent)
            if merge:
                candidate_id = same["id"]
                outcome = "merged"
            else:
                candidate_id = candidate["id"]
                outcome = "rescanned" if same else "new_candidate"
                if same:
                    candidate.update(
                        archive_root_id=same["archive_root_id"] or same["id"],
                        quarantine_key=same["quarantine_key"],
                    )
                candidate["base_artifact_id"] = stable_id
                inserted = await self.repository._insert_artifact(db, candidate_id, candidate)
                if not inserted:
                    raise cdn_error("rereview_source_changed", "相同源码刚刚进入审查，请刷新工作台")
                await self.repository._insert_initial_job(db, precheck_job(candidate_id), None)
            await accept_observation(
                db, target, reservation, candidate, candidate_id, consent.generation
            )
            result = {
                "outcome": outcome,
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
            )
            if candidate_id != target_id:
                status = same["review_status"] if merge else "quarantined"
                await _audit(db, candidate_id, consent.actor_id, status, status, evidence)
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
    same: Mapping, candidate: Mapping, stable_id: str | None, consent: Consent
) -> bool:
    submitted = same["submitted_by_snapshot"]
    previous = submitted.get("repository_authorization") or {}
    snapshot = submitted.get("review_snapshot") or {}
    return (
        same["submitted_by"] == consent.actor_id
        and same["source_type"] == candidate["source_type"]
        and same["source_repo"] == candidate["source_repo"]
        and same["archive_sha256"] == candidate["archive_sha256"]
        and same["size_bytes"] == candidate["size_bytes"]
        and same["source_commit_sha"] == candidate["source_commit_sha"]
        and same["source_ref"] == candidate["source_ref"]
        and not submitted.get("github_release")
        and (not same["base_artifact_id"] or same["base_artifact_id"] == stable_id)
        and snapshot.get("source_target")
        == candidate["submitted_by_snapshot"]["review_snapshot"]["source_target"]
        and snapshot.get("cdn_generation") == consent.generation
        and snapshot.get("normalized_package_version") == candidate["normalized_version"]
        and snapshot.get("archive_sha256") == same["archive_sha256"]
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


async def _review_in_progress(db, row) -> bool:
    if row["review_status"] == "pending_review":
        return True
    if row["review_status"] not in {"quarantined", "prechecking", "scanning"}:
        return False
    return await db.fetchval(
        """SELECT EXISTS(SELECT 1 FROM artifact_jobs WHERE artifact_id=$1 AND type=ANY($2::text[])
                    AND status IN ('queued','running') AND superseded_at IS NULL
                    AND stage_name IS DISTINCT FROM 'runtime:shadow')
               OR EXISTS(SELECT 1 FROM runtime_dispatches d JOIN review_runs r ON r.id=d.run_id
                         WHERE d.artifact_id=$1 AND d.status IN ('queued','running') AND r.tool_name <> 'runtime-shadow')""",
        row["id"],
        list(REVIEW_JOB_TYPES),
    )


async def _withdraw(db, target_id: str) -> None:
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
    db, artifact_id: str, actor_id: str, before: str, after: str, evidence: dict
) -> None:
    await db.execute(
        """INSERT INTO review_decisions (id, artifact_id, reviewer_user_id, action, from_status, to_status,
                   reason, reviewer_nickname, source, idempotency_key, metadata, policy_version_id, policy_version)
           SELECT $1,a.id,$2,'author_rereview',$3,$4,'所有者从登记仓库默认分支重新拉取源码',
                  '插件所有者','system',$5,$6::jsonb,a.policy_version_id,COALESCE(p.version,'p1')
             FROM plugin_artifacts a LEFT JOIN review_policies p ON p.id=a.policy_version_id WHERE a.id=$7""",
        new_domain_id("decision"),
        actor_id,
        before,
        after,
        f"{evidence['request_id']}:{artifact_id}",
        evidence,
        artifact_id,
    )
