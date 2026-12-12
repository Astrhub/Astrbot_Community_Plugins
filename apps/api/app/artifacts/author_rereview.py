"""Fetch the verified default-branch archive and submit it for a fresh owner review."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import Any
from uuid import UUID

import asyncpg
from fastapi import HTTPException, Request

from ..auth import PluginManagementAccess, resolve_plugin_management_access
from ..cdn import CdnSubscriptions, _same_cdn_repo, cdn_error, store_call, verify_subscription
from ..github_authorization import _adapter_for_app, require_repository_access
from ..github_app_recheck import runtime_github_app_settings, uses_installation
from ..oauth_identities import is_developer_tier, list_active_oauth_identities, resolve_account_tier
from ..plugin_grant_store import require_active_delegated_grant
from .archive import ArchivePrechecker, PrecheckError
from .author_rereview_store import FETCH_SECONDS, AuthorRereviewStore, Consent
from .models import new_domain_id
from .repository import PgArtifactRepository
from .service import ArtifactService
from .storage import build_quarantine_key


async def _authorize(
    request: Request,
    user: dict,
    plugin: dict,
    subscription: dict,
    consent: Consent,
    access: PluginManagementAccess,
):
    store = request.app.state.store
    settings = await runtime_github_app_settings(request.app)
    if uses_installation(consent.authorization):
        await verify_subscription(
            store,
            plugin,
            subscription,
            None,
            settings=settings,
            github_app_transport=getattr(request.app.state, "github_app_transport", None),
        )
        return {**consent.authorization, "acting_user_id": str(user["id"])}, None
    proof = await require_repository_access(
        request,
        user,
        consent.ref.repo_url,
        expected_repository_id=str(consent.authorization["id"]),
        allow_github_app=False,
    )
    provider_user_id = str(proof.get("github_user_id") or proof.get("provider_user_id") or "")
    identities = await list_active_oauth_identities(store, user["id"])
    if not any(
        identity["provider"] == consent.ref.provider
        and identity["instance_url"] == consent.ref.instance_url
        and identity["provider_user_id"] == provider_user_id
        for identity in identities
    ):
        raise cdn_error("oauth_binding_required", "请先绑定 CDN 授权对应的平台账号", 403)
    if (
        str(proof.get("id") or "") != str(consent.authorization["id"])
        or str(proof.get("owner_id") or "") != str(consent.authorization["owner_id"])
        or not _same_cdn_repo(proof.get("repo"), consent.ref.repo_url)
        or str(proof.get("user_id") or "") != str(user["id"])
        or not provider_user_id
    ):
        raise cdn_error("cdn_repository_changed", "当前 OAuth 身份或仓库归属与 CDN 授权不符", 403)
    snapshot = {
        **proof,
        "provider": consent.ref.provider,
        "plugin_owner_user_id": str(plugin["owner_user_id"]),
        "acting_user_id": str(user["id"]),
    }
    if access.role == "collaborator" and access.grant:
        snapshot["management_grant_id"] = access.grant["id"]
    if (
        "binding_generation" not in snapshot
        and consent.authorization.get("binding_generation") is not None
    ):
        snapshot["binding_generation"] = consent.authorization["binding_generation"]
    adapter = (
        _adapter_for_app(request.app, settings, consent.ref.provider)
        if consent.ref.provider != "github"
        else None
    )
    return snapshot, adapter


async def _head_archive(service: ArtifactService, consent: Consent, adapter):
    if consent.ref.provider == "github":
        source = await service.github.resolve(
            consent.ref.repo_url,
            default_branch_only=True,
            expected_identity=(
                str(consent.authorization["id"]),
                str(consent.authorization["owner_id"]),
            ),
        )
        return source, service.github.stream_archive(source)
    source = await adapter.resolve_archive_source(consent.ref)
    if (
        source.provider != consent.ref.provider
        or source.repo_url != consent.ref.repo_url
        or source.repo_external_id != str(consent.authorization["id"])
    ):
        raise cdn_error("git_repository_changed", "取包仓库与授权不符")
    return source, adapter.stream_archive(source)


async def _download(stream, path: Path, limit: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    async with aclosing(stream):
        with path.open("xb") as archive:
            async for chunk in stream:
                size += len(chunk)
                if size > limit:
                    raise cdn_error("archive_too_large", "源码 ZIP 超过大小限制", 413)
                digest.update(chunk)
                archive.write(chunk)
    return digest.hexdigest(), size


async def _chunks(path: Path) -> AsyncIterator[bytes]:
    with path.open("rb") as source:
        while chunk := await asyncio.to_thread(source.read, 1024 * 1024):
            yield chunk


def _verify_quarantine(path: Path, expected_sha: str, size: int) -> None:
    if path.stat().st_size != size:
        raise PrecheckError("size_mismatch", "隔离包大小与本次 ZIP 不符")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected_sha:
            raise PrecheckError("sha256_mismatch", "隔离包摘要与本次 ZIP 不符")


async def request_author_rereview(
    request: Request, service: ArtifactService, user: dict, target_id: str, key: UUID
) -> dict[str, Any]:
    store = request.app.state.store
    target = await service.repository.get_artifact(target_id)
    if not target:
        raise cdn_error("artifact_not_found", "审查记录不存在", 404)
    plugin = await store_call(store, "get_plugin", target["plugin_id"])
    if not plugin:
        raise cdn_error("plugin_not_found", "插件不存在", 404)
    access = await resolve_plugin_management_access(store, user, plugin)
    if access.role == "none":
        raise cdn_error("plugin_owner_required", "只能重新审查自己名下或协管的插件", 403)
    if access.role == "owner" and not is_developer_tier(await resolve_account_tier(store, user)):
        raise cdn_error("developer_required", "仅开发者及以上身份可重新拉取源码", 403)
    subscription = await CdnSubscriptions(store).get(plugin["id"])
    consent = Consent.from_plugin(
        plugin,
        user["id"],
        subscription,
        owner_user_id=str(plugin["owner_user_id"]),
        grant_id=str(access.grant["id"]) if access.role == "collaborator" and access.grant else "",
    )
    await require_active_delegated_grant(store, plugin, subscription["authorization"])
    if not isinstance(service.repository, PgArtifactRepository):
        raise cdn_error("rereview_store_required", "作者重审需要 PostgreSQL 审查存储", 503)
    proof, adapter = await _authorize(request, user, plugin, subscription, consent, access)
    ledger = AuthorRereviewStore(service.repository)
    request_id, replay = await ledger.reserve(consent, target_id, key, actor_proof=proof)
    if replay is not None:
        return replay

    staged_key = None
    try:
        async with asyncio.timeout(FETCH_SECONDS):
            checker = ArchivePrechecker(request.app.state.artifact_runtime.config)
            source, stream = await _head_archive(service, consent, adapter)
            with tempfile.TemporaryDirectory(prefix="author-rereview-") as tmp:
                path = Path(tmp) / "head.zip"
                digest, size = await _download(stream, path, service.max_upload_bytes)
                checked = await asyncio.to_thread(
                    checker.inspect, path, expected_repo=consent.ref.repo_url
                )
                if str(checked.metadata["name"]).strip() != plugin["name"]:
                    raise PrecheckError("plugin_name_changed", "源码中的插件名与登记名称不符")
                artifact_id = new_domain_id("artifact")
                reuse = await ledger.find_source(
                    plugin["id"], digest, size, source.commit_sha, source.requested_ref
                )
                if reuse:
                    quarantine_key = reuse["quarantine_key"]
                else:
                    staged_key = build_quarantine_key(artifact_id)
                    async with aclosing(_chunks(path)) as chunks:
                        stored = await service.storage.put_quarantine(
                            chunks, staged_key, service.max_upload_bytes, expected_sha256=digest
                        )
                    if stored.sha256 != digest or stored.size_bytes != size:
                        raise PrecheckError("sha256_mismatch", "隔离包与拉取的源码不一致")
                    quarantine_key = staged_key
                stored_path = Path(tmp) / "quarantine.zip"
                await service.storage.download_quarantine(quarantine_key, stored_path)
                await asyncio.to_thread(_verify_quarantine, stored_path, digest, size)
                candidate = {
                    "id": artifact_id,
                    "plugin_id": plugin["id"],
                    "version": checked.version,
                    "normalized_version": checked.normalized_version,
                    "source_type": "github" if consent.ref.provider == "github" else "git",
                    "source_repo": consent.ref.normalized_repo,
                    "source_ref": source.requested_ref,
                    "source_commit_sha": source.commit_sha,
                    "archive_sha256": digest,
                    "size_bytes": size,
                    "quarantine_key": quarantine_key,
                    "submitted_by": consent.actor_id,
                    "supersedes_artifact_id": target_id,
                    "submitted_by_snapshot": {
                        "repository_authorization": proof,
                        "review_snapshot": {
                            "observed_version": checked.version,
                            "package_version": checked.version,
                            "normalized_package_version": checked.normalized_version,
                            "source_repo": consent.ref.normalized_repo,
                            "source_ref": source.requested_ref,
                            "source_commit_sha": source.commit_sha,
                            "source_target": {
                                "repo": source.repo_url,
                                "kind": "default_branch",
                                "ref": source.requested_ref,
                                "commit_sha": source.commit_sha,
                                "asset_id": 0,
                                "asset_name": "",
                                "asset_sha256": "",
                                "repo_external_id": str(consent.authorization["id"]),
                            },
                            "archive_sha256": digest,
                            "cdn_generation": consent.generation,
                        },
                        "author_rereview": {
                            "request_id": request_id,
                            "tree_sha256": checked.tree_sha256,
                            "observed_archive_sha256": digest,
                            "plugin_name": plugin["name"],
                        },
                    },
                }
                result = await ledger.finish(
                    consent,
                    target_id,
                    request_id,
                    candidate,
                    checked.tree_sha256,
                    reuse,
                    actor_proof=proof,
                )
    except (Exception, asyncio.CancelledError) as exc:
        code = getattr(exc, "code", "rereview_failed")
        if isinstance(exc, HTTPException) and isinstance(exc.detail, dict):
            code = exc.detail["code"]
        elif isinstance(exc, TimeoutError):
            code = "rereview_timeout"
        elif isinstance(exc, (asyncpg.DeadlockDetectedError, asyncpg.LockNotAvailableError)):
            code = "rereview_source_changed"
        await ledger.fail(request_id, code)
        if staged_key and not await ledger.pool.fetchval(
            "SELECT EXISTS(SELECT 1 FROM plugin_artifacts WHERE quarantine_key=$1)", staged_key
        ):
            await service.storage.delete_quarantine(staged_key)
        if code == "rereview_timeout":
            raise cdn_error(code, "拉取源码超时，请稍后重试", 503) from exc
        if isinstance(exc, (asyncpg.DeadlockDetectedError, asyncpg.LockNotAvailableError)):
            raise cdn_error(code, "审查记录正在变更，请刷新工作台") from exc
        raise

    from ..main import invalidate_plugin_document_caches
    from ..seo_render import invalidate_seo_caches

    invalidate_seo_caches(request.app)
    await invalidate_plugin_document_caches(store, plugin)
    return result
