"""Author rereview entrypoints for Git default-branch refresh and ZIP rereview modes."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import re
import tempfile
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, Mapping
from contextlib import aclosing
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import HTTPException, Request

from ..auth import PluginManagementAccess, resolve_plugin_management_access
from ..cdn import (
    CdnSubscriptions,
    _same_cdn_repo,
    cdn_error,
    cdn_generation,
    store_call,
    verify_subscription,
)
from ..github_app_recheck import runtime_github_app_settings, uses_installation
from ..github_authorization import _adapter_for_app, require_repository_access
from ..oauth_identities import is_developer_tier, list_active_oauth_identities, resolve_account_tier
from ..plugin_grant_store import require_active_delegated_grant
from ..git_sources.base import BaseGitProviderAdapter
from ..git_sources.models import RepositoryRef, ResolvedGitArchiveSource
from ..plugin_name import plugin_name_key
from .archive import ArchivePrechecker, PrecheckError
from .author_rereview_store import (
    FETCH_SECONDS,
    AuthorRereviewStore,
    Consent,
    rereview_request_digest,
)
from .github_source import ResolvedGithubSource
from .models import new_domain_id
from .quarantine_cleanup import cleanup_failed_quarantine_object
from .zip_precheck import build_upload_precheck_options, inspect_zip_upload
from .repository import PgArtifactRepository
from .service import ArtifactService, public_artifact
from .storage import build_quarantine_key

_ZIP_FILENAME_PATTERN = re.compile(r"\.zip$", re.IGNORECASE)


def _zip_consent(plugin: Mapping[str, Any], user_id: str, grant_id: str = "") -> Consent:
    return Consent(
        plugin_id=str(plugin["id"]),
        actor_id=str(user_id),
        ref=RepositoryRef("zip", "", "", "", "", "", ""),
        generation=cdn_generation(plugin),
        authorization={},
        owner_user_id=str(plugin.get("owner_user_id") or ""),
        grant_id=grant_id,
    )


async def _authorize(
    request: Request,
    user: Mapping[str, Any],
    plugin: Mapping[str, Any],
    subscription: Mapping[str, Any],
    consent: Consent,
    access: PluginManagementAccess,
) -> tuple[dict[str, Any], BaseGitProviderAdapter | None]:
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
    identities = [
        identity
        for identity in await list_active_oauth_identities(store, user["id"])
        if identity["provider"] == consent.ref.provider
        and identity["instance_url"] == consent.ref.instance_url
    ]
    if not identities:
        raise cdn_error("oauth_binding_required", "请先绑定 CDN 授权对应的平台账号", 403)
    proof = await require_repository_access(
        request,
        dict(user),
        consent.ref.repo_url,
        expected_repository_id=str(consent.authorization["id"]),
        allow_github_app=False,
    )
    provider_user_id = str(proof.get("github_user_id") or proof.get("provider_user_id") or "")
    if not any(identity["provider_user_id"] == provider_user_id for identity in identities):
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
    adapter: BaseGitProviderAdapter | None = (
        _adapter_for_app(request.app, settings, consent.ref.provider)
        if consent.ref.provider != "github"
        else None
    )
    return snapshot, adapter


def _static_authorization_snapshot(
    user: Mapping[str, Any],
    plugin: Mapping[str, Any],
    consent: Consent,
    access: PluginManagementAccess,
) -> dict[str, Any]:
    snapshot = {
        **dict(consent.authorization),
        "plugin_owner_user_id": str(plugin["owner_user_id"]),
        "acting_user_id": str(user["id"]),
    }
    if plugin.get("hosting_mode") == "zip":
        snapshot.update(mode="zip", user_id=str(user["id"]))
    if access.role == "collaborator" and access.grant:
        snapshot["management_grant_id"] = str(access.grant["id"])
    return snapshot


async def _head_archive(
    service: ArtifactService,
    consent: Consent,
    adapter: BaseGitProviderAdapter | None,
) -> tuple[ResolvedGithubSource | ResolvedGitArchiveSource, AsyncIterator[bytes]]:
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
    if adapter is None:
        raise RuntimeError("Git provider adapter is unavailable")
    source = await adapter.resolve_archive_source(consent.ref)
    if (
        source.provider != consent.ref.provider
        or source.repo_url != consent.ref.repo_url
        or source.repo_external_id != str(consent.authorization["id"])
    ):
        raise cdn_error("git_repository_changed", "取包仓库与授权不符")
    return source, adapter.stream_archive(source)


async def _download(stream: AsyncIterable[bytes], path: Path, limit: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("xb") as archive:
            async for chunk in stream:
                if not chunk:
                    continue
                size += len(chunk)
                if size > limit:
                    raise cdn_error("archive_too_large", "源码 ZIP 超过大小限制", 413)
                digest.update(chunk)
                archive.write(chunk)
    finally:
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            close_result = aclose()
            if inspect.isawaitable(close_result):
                await close_result
    return digest.hexdigest(), size


async def _chunks(path: Path) -> AsyncGenerator[bytes, None]:
    with path.open("rb") as source:
        while chunk := await asyncio.to_thread(source.read, 1024 * 1024):
            yield chunk


def _verify_quarantine(path: Path, expected_sha: str, size: int) -> None:
    if path.stat().st_size != size:
        raise PrecheckError("size_mismatch", "隔离包大小与本次 ZIP 不符")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected_sha:
            raise PrecheckError("sha256_mismatch", "隔离包摘要与本次 ZIP 不符")


def _error_code_from_exception(exc: BaseException) -> str:
    code = getattr(exc, "code", "rereview_failed")
    if isinstance(exc, HTTPException) and isinstance(exc.detail, dict):
        code = str(exc.detail.get("code") or code)
    elif isinstance(exc, TimeoutError):
        code = "rereview_timeout"
    elif isinstance(exc, (asyncpg.DeadlockDetectedError, asyncpg.LockNotAvailableError)):
        code = "rereview_source_changed"
    return str(code)


def _resolve_rereview_mode(
    target: Mapping[str, Any],
    mode: Literal["git_refresh", "reuse_existing"] | None,
) -> Literal["git_refresh", "reuse_existing"]:
    source_type = str(target.get("source_type") or "")
    if source_type in {"github", "git"}:
        if mode is None or mode == "git_refresh":
            return "git_refresh"
        raise cdn_error("invalid_rereview_mode", "Git 来源版本仅支持 git_refresh 模式", 400)
    if source_type == "upload":
        if mode != "reuse_existing":
            raise cdn_error(
                "invalid_rereview_mode",
                "手工上传 ZIP 版本必须显式传入 mode=reuse_existing",
                400,
            )
        if str(target.get("source_commit_sha") or ""):
            raise cdn_error("invalid_rereview_mode", "ZIP 重审目标不能包含 Git 提交哈希", 400)
        return "reuse_existing"
    raise cdn_error("invalid_rereview_mode", "不支持的目标来源类型", 400)


async def request_author_rereview(
    request: Request,
    service: ArtifactService,
    user: Mapping[str, Any],
    target_id: str,
    key: UUID,
    *,
    mode: Literal["git_refresh", "reuse_existing"] | None = None,
    max_plugin_tags: int = 8,
) -> dict[str, Any]:
    store = request.app.state.store
    target = await service.repository.get_artifact(target_id)
    if not target:
        raise cdn_error("artifact_not_found", "审查记录不存在", 404)
    plugin = await store_call(store, "get_plugin", target["plugin_id"])
    if not plugin:
        raise cdn_error("plugin_not_found", "插件不存在", 404)
    access = await resolve_plugin_management_access(store, user, plugin, allow_admin=False)
    if access.role == "none":
        raise cdn_error("plugin_owner_required", "只能重新审查自己名下或协管的插件", 403)
    if access.role == "owner" and not is_developer_tier(await resolve_account_tier(store, user)):
        raise cdn_error("developer_required", "仅开发者及以上身份可重新拉取源码", 403)
    if plugin.get("hosting_mode") == "zip" and mode == "git_refresh":
        raise cdn_error("zip_plugin_git_unsupported", "纯 ZIP 插件不支持 Git 重审", 400)
    resolved_mode = _resolve_rereview_mode(target, mode)
    grant_id = str(access.grant["id"]) if access.role == "collaborator" and access.grant else ""
    subscription: Mapping[str, Any] | None = None
    if plugin.get("hosting_mode") == "zip":
        consent = _zip_consent(plugin, str(user["id"]), grant_id)
    else:
        subscription = await CdnSubscriptions(store).get(plugin["id"])
        if subscription is None:
            raise cdn_error("cdn_disabled_or_changed", "请先核对并开启此插件的 CDN 授权")
        consent = Consent.from_plugin(
            plugin,
            user["id"],
            subscription,
            owner_user_id=str(plugin["owner_user_id"]),
            grant_id=grant_id,
        )
        await require_active_delegated_grant(store, plugin, subscription["authorization"])
    if not isinstance(service.repository, PgArtifactRepository):
        raise cdn_error("rereview_store_required", "作者重审需要 PostgreSQL 审查存储", 503)
    ledger = AuthorRereviewStore(service.repository)

    if resolved_mode == "reuse_existing":
        result = await _reuse_existing_rereview(
            request=request,
            service=service,
            ledger=ledger,
            user=user,
            plugin=plugin,
            target=target,
            target_id=target_id,
            key=key,
            consent=consent,
            access=access,
            max_plugin_tags=max_plugin_tags,
        )
    else:
        if subscription is None:
            raise cdn_error("cdn_disabled_or_changed", "请先核对并开启此插件的 CDN 授权")
        result = await _git_refresh_rereview(
            request=request,
            service=service,
            ledger=ledger,
            user=user,
            plugin=plugin,
            subscription=subscription,
            target_id=target_id,
            key=key,
            consent=consent,
            access=access,
            max_plugin_tags=max_plugin_tags,
        )

    from ..main import invalidate_plugin_document_caches
    from ..seo_render import invalidate_seo_caches

    invalidate_seo_caches(request.app)
    await invalidate_plugin_document_caches(store, plugin)
    return result


async def _git_refresh_rereview(
    *,
    request: Request,
    service: ArtifactService,
    ledger: AuthorRereviewStore,
    user: Mapping[str, Any],
    plugin: Mapping[str, Any],
    subscription: Mapping[str, Any],
    target_id: str,
    key: UUID,
    consent: Consent,
    access: PluginManagementAccess,
    max_plugin_tags: int,
) -> dict[str, Any]:
    proof, adapter = await _authorize(request, user, plugin, subscription, consent, access)
    request_sha256 = rereview_request_digest(
        mode="git_refresh",
        target_id=target_id,
        plugin_id=plugin["id"],
        repo=consent.ref.normalized_repo,
        generation=consent.generation,
    )
    request_id, replay = await ledger.reserve(
        consent,
        target_id,
        key,
        mode="git_refresh",
        request_sha256=request_sha256,
        actor_proof=proof,
    )
    if replay is not None:
        return replay

    staged_key: str | None = None
    staged_sha256 = ""
    try:
        async with asyncio.timeout(FETCH_SECONDS):
            checker = ArchivePrechecker(request.app.state.artifact_runtime.config)
            source, stream = await _head_archive(service, consent, adapter)
            with tempfile.TemporaryDirectory(prefix="author-rereview-") as tmp:
                path = Path(tmp) / "head.zip"
                digest, size = await _download(stream, path, service.max_upload_bytes)
                options = build_upload_precheck_options(
                    plugin, source_type="git", max_plugin_tags=max_plugin_tags
                )
                # Git refresh reports name changes through its own error contract.
                options.pop("expected_name")
                checked = await asyncio.to_thread(checker.inspect, path, **options)
                if plugin_name_key(checked.metadata["name"]) != plugin_name_key(plugin["name"]):
                    raise PrecheckError("plugin_name_changed", "源码中的插件名与登记名称不符")
                artifact_id = new_domain_id("artifact")
                reuse = await ledger.find_source(
                    plugin["id"],
                    digest,
                    size,
                    source.commit_sha,
                    source.requested_ref,
                    source_type="github" if consent.ref.provider == "github" else "git",
                )
                reuse_data: dict[str, Any] | None = dict(reuse) if reuse is not None else None
                if reuse_data:
                    quarantine_key = str(reuse_data["quarantine_key"])
                else:
                    staged_key = build_quarantine_key(artifact_id)
                    staged_sha256 = digest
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
                            "mode": "git_refresh",
                            "tree_sha256": checked.tree_sha256,
                            "observed_archive_sha256": digest,
                            "plugin_name": plugin["name"],
                        },
                    },
                }
                return await ledger.finish(
                    consent,
                    target_id,
                    request_id,
                    candidate,
                    checked.tree_sha256,
                    reuse_data,
                    mode="git_refresh",
                    actor_proof=proof,
                )
    except (Exception, asyncio.CancelledError) as exc:
        code = _error_code_from_exception(exc)
        await ledger.fail(request_id, code)
        if staged_key:
            await cleanup_failed_quarantine_object(
                repository=service.repository,
                storage=service.storage,
                quarantine_key=staged_key,
                expected_sha256=staged_sha256,
                exclude_rereview_request_id=request_id,
            )
        if code == "rereview_timeout":
            raise cdn_error(code, "拉取源码超时，请稍后重试", 503) from exc
        if isinstance(exc, (asyncpg.DeadlockDetectedError, asyncpg.LockNotAvailableError)):
            raise cdn_error(code, "审查记录正在变更，请刷新工作台") from exc
        raise


async def _reuse_existing_rereview(
    *,
    request: Request,
    service: ArtifactService,
    ledger: AuthorRereviewStore,
    user: Mapping[str, Any],
    plugin: Mapping[str, Any],
    target: Mapping[str, Any],
    target_id: str,
    key: UUID,
    consent: Consent,
    access: PluginManagementAccess,
    max_plugin_tags: int,
) -> dict[str, Any]:
    proof = _static_authorization_snapshot(user, plugin, consent, access)
    target_sha = str(target.get("archive_sha256") or "")
    target_size = int(target.get("size_bytes") or 0)
    target_quarantine_key = str(target.get("quarantine_key") or "")
    request_sha256 = rereview_request_digest(
        mode="reuse_existing",
        target_id=target_id,
        archive_sha256=target_sha,
        size_bytes=target_size,
        quarantine_key=target_quarantine_key,
    )
    request_id, replay = await ledger.reserve(
        consent,
        target_id,
        key,
        mode="reuse_existing",
        request_sha256=request_sha256,
        actor_proof=proof,
    )
    if replay is not None:
        return replay

    try:
        async with asyncio.timeout(FETCH_SECONDS):
            with tempfile.TemporaryDirectory(prefix="author-reuse-rereview-") as tmp:
                stored_path = Path(tmp) / "quarantine.zip"
                await service.storage.download_quarantine(target_quarantine_key, stored_path)
                await asyncio.to_thread(_verify_quarantine, stored_path, target_sha, target_size)
                report = await inspect_zip_upload(
                    stored_path,
                    request.app.state.artifact_runtime.config,
                    plugin=plugin,
                    max_plugin_tags=max_plugin_tags,
                )
                checked = report.result
                assert checked is not None
                reuse = await ledger.find_source(
                    plugin["id"],
                    target_sha,
                    target_size,
                    source_type="upload",
                )
                reuse_data: dict[str, Any] | None = dict(reuse) if reuse is not None else None
                artifact_id = new_domain_id("artifact")
                candidate = {
                    "id": artifact_id,
                    "plugin_id": plugin["id"],
                    "version": checked.version,
                    "normalized_version": checked.normalized_version,
                    "source_type": "upload",
                    "source_repo": ""
                    if plugin.get("hosting_mode") == "zip"
                    else consent.ref.normalized_repo,
                    "source_ref": "",
                    "source_commit_sha": "",
                    "archive_sha256": target_sha,
                    "size_bytes": target_size,
                    "quarantine_key": target_quarantine_key,
                    "archive_root_id": str(target.get("archive_root_id") or target["id"]),
                    "submitted_by": consent.actor_id,
                    "supersedes_artifact_id": target_id,
                    "submitted_by_snapshot": {
                        "repository_authorization": proof,
                        "review_snapshot": {
                            "observed_version": None,
                            "package_version": checked.version,
                            "normalized_package_version": checked.normalized_version,
                            "source_repo": ""
                            if plugin.get("hosting_mode") == "zip"
                            else consent.ref.normalized_repo,
                            "source_ref": "",
                            "source_commit_sha": "",
                            "source_target": None,
                            "archive_sha256": target_sha,
                            "cdn_generation": consent.generation,
                        },
                        "author_rereview": {
                            "request_id": request_id,
                            "mode": "reuse_existing",
                            "tree_sha256": checked.tree_sha256,
                            "observed_archive_sha256": target_sha,
                            "plugin_name": plugin["name"],
                        },
                    },
                }
                return await ledger.finish(
                    consent,
                    target_id,
                    request_id,
                    candidate,
                    checked.tree_sha256,
                    reuse_data,
                    mode="reuse_existing",
                    actor_proof=proof,
                )
    except (Exception, asyncio.CancelledError) as exc:
        code = _error_code_from_exception(exc)
        await ledger.fail(request_id, code)
        if code == "rereview_timeout":
            raise cdn_error(code, "核验现有隔离包超时，请稍后重试", 503) from exc
        if isinstance(exc, (asyncpg.DeadlockDetectedError, asyncpg.LockNotAvailableError)):
            raise cdn_error(code, "审查记录正在变更，请刷新工作台") from exc
        raise


async def request_author_upload_rereview(
    request: Request,
    service: ArtifactService,
    user: Mapping[str, Any],
    plugin_id: str,
    target_id: str,
    key: UUID,
    *,
    stream: AsyncIterable[bytes],
    filename: str,
    max_plugin_tags: int = 8,
) -> dict[str, Any]:
    store = request.app.state.store
    plugin = await store_call(store, "get_plugin", plugin_id)
    if not plugin:
        raise cdn_error("plugin_not_found", "插件不存在", 404)
    access = await resolve_plugin_management_access(store, user, plugin, allow_admin=False)
    if access.role == "none":
        raise cdn_error("plugin_owner_required", "只能重新审查自己名下或协管的插件", 403)
    if access.role == "owner" and not is_developer_tier(await resolve_account_tier(store, user)):
        raise cdn_error("developer_required", "仅开发者及以上身份可重新审查插件", 403)
    if not filename or not _ZIP_FILENAME_PATTERN.search(filename):
        raise cdn_error("invalid_zip_filename", "仅接受 .zip 插件包", 400)
    target = await service.repository.get_artifact(target_id)
    if not target:
        raise cdn_error("artifact_not_found", "审查记录不存在", 404)
    if str(target.get("plugin_id") or "") != str(plugin["id"]):
        raise cdn_error("rereview_target_changed", "目标版本不属于当前插件", 409)
    if str(target.get("source_type") or "") != "upload" or str(
        target.get("source_commit_sha") or ""
    ):
        raise cdn_error("invalid_rereview_mode", "Git 来源版本不支持上传 ZIP 重审模式", 400)

    grant_id = str(access.grant["id"]) if access.role == "collaborator" and access.grant else ""
    if plugin.get("hosting_mode") == "zip":
        consent = _zip_consent(plugin, str(user["id"]), grant_id)
    else:
        subscription = await CdnSubscriptions(store).get(plugin["id"])
        if subscription is None:
            raise cdn_error("cdn_disabled_or_changed", "请先核对并开启此插件的 CDN 授权")
        consent = Consent.from_plugin(
            plugin,
            user["id"],
            subscription,
            owner_user_id=str(plugin["owner_user_id"]),
            grant_id=grant_id,
        )
        await require_active_delegated_grant(store, plugin, subscription["authorization"])
    if not isinstance(service.repository, PgArtifactRepository):
        raise cdn_error("rereview_store_required", "作者重审需要 PostgreSQL 审查存储", 503)
    proof = _static_authorization_snapshot(user, plugin, consent, access)
    ledger = AuthorRereviewStore(service.repository)

    with tempfile.TemporaryDirectory(prefix="author-upload-rereview-") as tmp:
        path = Path(tmp) / "upload.zip"
        digest, size = await _download(stream, path, service.max_upload_bytes)
        report = await inspect_zip_upload(
            path,
            request.app.state.artifact_runtime.config,
            plugin=plugin,
            max_plugin_tags=max_plugin_tags,
        )
        checked = report.result
        assert checked is not None
        request_sha256 = rereview_request_digest(
            mode="upload_new",
            target_id=target_id,
            archive_sha256=digest,
            size_bytes=size,
        )
        request_id, replay = await ledger.reserve(
            consent,
            target_id,
            key,
            mode="upload_new",
            request_sha256=request_sha256,
            actor_proof=proof,
        )
        if replay is not None:
            artifact_row = await service.repository.get_artifact(str(replay["artifact_id"]))
            return {
                **replay,
                "mode": "upload_new",
                "artifact": public_artifact(artifact_row) if artifact_row else None,
            }

        staged_key: str | None = None
        try:
            async with asyncio.timeout(FETCH_SECONDS):
                artifact_id = new_domain_id("artifact")
                reuse = await ledger.find_source(
                    plugin["id"],
                    digest,
                    size,
                    source_type="upload",
                )
                reuse_data: dict[str, Any] | None = dict(reuse) if reuse is not None else None
                if reuse_data:
                    quarantine_key = str(reuse_data["quarantine_key"])
                else:
                    staged_key = build_quarantine_key(artifact_id)
                    async with aclosing(_chunks(path)) as chunks:
                        stored = await service.storage.put_quarantine(
                            chunks, staged_key, service.max_upload_bytes, expected_sha256=digest
                        )
                    if stored.sha256 != digest or stored.size_bytes != size:
                        raise PrecheckError("sha256_mismatch", "隔离包与上传的 ZIP 不一致")
                    quarantine_key = staged_key
                stored_path = Path(tmp) / "quarantine.zip"
                await service.storage.download_quarantine(quarantine_key, stored_path)
                await asyncio.to_thread(_verify_quarantine, stored_path, digest, size)
                candidate = {
                    "id": artifact_id,
                    "plugin_id": plugin["id"],
                    "version": checked.version,
                    "normalized_version": checked.normalized_version,
                    "source_type": "upload",
                    "source_repo": ""
                    if plugin.get("hosting_mode") == "zip"
                    else consent.ref.normalized_repo,
                    "source_ref": "",
                    "source_commit_sha": "",
                    "archive_sha256": digest,
                    "size_bytes": size,
                    "quarantine_key": quarantine_key,
                    "submitted_by": consent.actor_id,
                    "supersedes_artifact_id": target_id,
                    "submitted_by_snapshot": {
                        "repository_authorization": proof,
                        "review_snapshot": {
                            "observed_version": None,
                            "package_version": checked.version,
                            "normalized_package_version": checked.normalized_version,
                            "source_repo": ""
                            if plugin.get("hosting_mode") == "zip"
                            else consent.ref.normalized_repo,
                            "source_ref": "",
                            "source_commit_sha": "",
                            "source_target": None,
                            "archive_sha256": digest,
                            "cdn_generation": consent.generation,
                        },
                        "author_rereview": {
                            "request_id": request_id,
                            "mode": "upload_new",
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
                    reuse_data,
                    mode="upload_new",
                    actor_proof=proof,
                )
        except (Exception, asyncio.CancelledError) as exc:
            code = _error_code_from_exception(exc)
            await ledger.fail(request_id, code)
            if staged_key:
                await cleanup_failed_quarantine_object(
                    repository=service.repository,
                    storage=service.storage,
                    quarantine_key=staged_key,
                    expected_sha256=digest,
                    exclude_rereview_request_id=request_id,
                )
            if code == "rereview_timeout":
                raise cdn_error(code, "处理上传 ZIP 超时，请稍后重试", 503) from exc
            if isinstance(exc, (asyncpg.DeadlockDetectedError, asyncpg.LockNotAvailableError)):
                raise cdn_error(code, "审查记录正在变更，请刷新工作台") from exc
            raise

    from ..main import invalidate_plugin_document_caches
    from ..seo_render import invalidate_seo_caches

    invalidate_seo_caches(request.app)
    await invalidate_plugin_document_caches(store, plugin)
    artifact_row = await service.repository.get_artifact(str(result["artifact_id"]))
    return {
        **result,
        "artifact": public_artifact(artifact_row) if artifact_row else None,
    }


__all__ = ["request_author_rereview", "request_author_upload_rereview"]
