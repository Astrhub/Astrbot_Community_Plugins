from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from types import SimpleNamespace
from functools import partial
from pathlib import Path
from typing import Any, Literal
from dataclasses import replace
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

import aiosmtplib
import httpx
import asyncpg
from fastapi import (
    BackgroundTasks,
    FastAPI,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from redis.exceptions import RedisError

from .announcement_upload import (
    MAX_ANNOUNCEMENT_IMAGE_BYTES,
    AnnouncementImageUploadMiddleware,
)
from .artifacts import build_artifact_runtime
from .artifacts.archive import PrecheckError, parse_plugin_metadata_bytes, resolved_github_repo_url
from .artifacts.maintenance import require_review_intake, review_maintenance_enabled
from .artifacts.policy import (
    PluginCategory,
    resolve_plugin_category,
)
from .artifacts.routes import build_artifact_router
from .downloads import normalize_publication_download_url
from .cdn import (
    CdnObservation,
    CdnSubscriptions,
    cdn_enabled,
    cdn_generation,
    cdn_whitelist,
    process_cdn_reviews,
    version_key,
)
from .artifacts.github_source import COMMIT_PATTERN, GithubSourceError, ResolvedGithubSource
from .artifacts.review_source import ReviewSource, github_version_target
from .auth import (
    PluginManagementAccess,
    Role,
    authenticate_api_key,
    can_issue_write_api_key,
    can_manage_admins,
    can_manage_plugin_submission_async,
    can_moderate_community,
    can_moderate_plugins,
    can_publish_announcement,
    hash_password,
    is_admin,
    is_core_admin,
    normalize_role,
    require_api_key,
    resolve_plugin_management_access,
    verify_password,
)
from .config import (
    ApiKey,
    DEFAULT_EMAIL_FROM_NAME,
    Settings,
    load_settings,
    normalize_review_mode,
    resolve_market_review_settings,
    normalize_smtp_auth_method,
    normalize_smtp_encryption,
    plugin_tag_limit,
)
from .email_account_routes import build_email_account_router
from .sessions import (
    extract_request_client_ip,
    extract_request_user_agent,
    hash_session_token,
    public_session_info,
    session_ttl_for,
    verify_trusted_mutation_origin,
)
from .email_challenges import (
    EmailChallengeError,
    record_site_email_sent,
    release_rate_limit_reservation,
    reserve_site_email_daily_limit,
)
from .env_file import write_env_file
from .git_sources.base import (
    MAX_RELEASES_LIMIT,
    match_changelog_filename,
    normalize_release_entry,
)
from .git_sources.credentials import require_oauth_credential_key
from .git_sources.models import (
    ATOMGIT_DEFAULT_API_BASE,
    PROVIDER_LABELS,
    THIRD_PARTY_PROVIDERS,
    GitSourceError,
    RepositoryRef,
    normalize_atomgit_api_base,
    parse_repository_ref,
)
from .git_sources.registry import (
    ensure_valid_provider_token,
    get_provider_adapter,
    public_oauth_providers_config,
)
from .git_sources.routes import build_git_provider_router, normalize_oauth_return_path
from .github_app_routes import build_github_app_router
from .plugin_grant_routes import build_plugin_grant_router
from .github_read_access import optional_installation_token
from .github_authorization import (
    access_for_request,
    require_plugin_repository_access,
    require_plugin_submission_gate,
    require_repository_access,
    save_authorization,
    verify_publication_access,
)
from .llms_txt import build_llms_txt
from .media_proxy import build_media_proxy_router
from .metadata_version_history import (
    MAX_VERSION_HISTORY_COMMITS,
    METADATA_HISTORY_FILENAMES,
    FileAtCommitResult,
    FileAtCommitStatus,
    VersionTimestampLookup,
    parse_git_commit_entries,
    resolve_version_change_timestamp,
    should_resolve_version_timestamp,
)
from .avatar_routes import build_avatar_router
from .comment_image_routes import build_comment_image_router
from .oauth_identities import (
    GITHUB_INSTANCE_URL,
    GITHUB_PROVIDER,
    author_oauth_profiles,
    can_submit_zip_plugin,
    has_submission_authorization,
    has_bound_oauth_identity,
    is_developer_tier,
    list_active_oauth_identities,
    resolve_account_tier,
    user_tier_context,
)
from .openapi_filter import filter_openapi_by_role, role_for_openapi
from .object_storage import (
    StorageManager,
    build_object_storage_router,
    storage_migration_worker,
)
from .object_storage.models import ObjectStorageError, StoragePurpose
from .media_proxy import detect_safe_image_mime
from .plugin_identity import PluginIdentityConflict, plugin_canonical_path
from .plugin_credits import is_https_url, normalize_plugin_credits
from .plugin_name import PLUGIN_NAME_INVALID_MESSAGE, is_valid_plugin_name
from .plugin_ranking import (
    RANKING_WINDOW_DAYS,
    VIEW_RATE_LIMIT_RPM,
    VIEW_VISITOR_RETENTION_DAYS,
    PluginRankingSignals,
    build_plugin_view_visitor_hash,
    compute_plugin_ranking_scores,
    extract_client_ip,
    is_automated_view_request,
    sort_plugins_by_default_ranking,
)
from .plugin_report_routes import build_plugin_report_router
from .plugin_search import (
    MAX_QUERY_LENGTH,
    PluginSearchIndex,
    compute_plugins_search_fingerprint,
)
from .seo_render import (
    CRAWLER_CACHE_CONTROL,
    HTML_CACHE_CONTROL,
    PLUGIN_CATEGORY_LABELS,
    PRIVATE_ROUTE_TITLES,
    PageSpec,
    SiteSeoContext,
    author_public_path,
    build_author_page,
    build_home_page,
    build_not_found_page,
    build_plugin_detail_page,
    build_private_page,
    build_rest_docs_page,
    build_robots_txt,
    build_site_seo_context,
    build_sitemap_xml,
    build_submit_page,
    build_text_response,
    canonical_author_username,
    get_cached_sitemap_xml,
    get_sitemap_cache_generation,
    invalidate_seo_caches,
    plugin_owner_handle,
    plugin_public_path,
    render_html_document,
    set_cached_sitemap_xml,
)
from .site_links import append_action_line, render_email_html, site_action
from .schemas import (
    MAX_USER_BIO_LENGTH,
    PluginCdnPayload,
    AnnouncementCreate,
    AnnouncementUpdate,
    ApiKeyCreate,
    CommentCreate,
    GithubAppSetupConfig,
    GithubTokenVerifyPayload,
    InternalLoginPayload,
    InternalUserCreate,
    MuteUserPayload,
    NotificationDeletePayload,
    PluginGithubRefreshPayload,
    PluginPatch,
    PluginSubmission,
    PluginSubmissionMetadataPreviewPayload,
    PluginUnlistPayload,
    RoleUpdatePayload,
    SetupConfig,
    SystemSettingsPayload,
    TestEmailPayload,
    UserProfileUpdate,
)
from .store import AnnouncementConflict, GithubIdentityConflict
from .store import InMemoryMarketStore
from .store import LocalFileMarketStore
from .store import PgRedisMarketStore
from .store import UserIdentityConflict

GITHUB_REPO_PATTERN = re.compile(
    r"^https://github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+?)(?:\.git)?/?$"
)
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
MASKED_SECRET = "********"
CLOUDFLARE_EMAIL_SEND_ENDPOINT = (
    "https://api.cloudflare.com/client/v4/accounts/{account_id}/email/sending/send"
)
MARKET_WEB_DIST = Path(__file__).resolve().parents[3] / "apps" / "market-web" / "dist"
DEFAULT_POSTGRES_CONFIG = {
    "host": "127.0.0.1",
    "port": 5432,
    "database": "",
    "username": "",
    "password": "",
    "ssl": False,
}
DEFAULT_REDIS_CONFIG = {
    "host": "127.0.0.1",
    "port": 6379,
    "database": 0,
    "password": "",
    "ssl": False,
}
RESERVED_WEB_PATHS = {
    "v1",
    "health",
    "packages",
    "plugins.json",
    "plugins-md5.json",
    "openapi.json",
    "llms.txt",
    "docs",
    "redoc",
}
RESERVED_WEB_PREFIXES = (
    "v1/",
    "health/",
    "packages/",
    "plugins.json/",
    "plugins-md5.json/",
    "docs/",
    "redoc/",
)
PUBLIC_STATIC_ASSET_EXTENSIONS = (
    ".png",
    ".webp",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".jpg",
    ".jpeg",
    ".gif",
    ".avif",
)
POSTGRES_MAINTENANCE_DATABASE = "postgres"
GITHUB_METADATA_SYNC_BATCH_SIZE = 10
GITHUB_METADATA_SYNC_WORKER_SLEEP_SECONDS = 60
GITHUB_RATE_LIMIT_MESSAGE = (
    "GitHub API rate limit reached. Provide a read-only GitHub token and try again."
)
README_CACHE_TTL_SECONDS = 3600
CHANGELOG_EMPTY_CACHE_TTL_SECONDS = 900
RELEASES_CACHE_TTL_SECONDS = 1800
RELEASES_EMPTY_CACHE_TTL_SECONDS = 900
README_MAX_CONTENT_BYTES = 1_000_000
README_CANDIDATES = ("README.md", "Readme.md", "readme.md", "README.MD", "README")
CHANGELOG_CANDIDATES = (
    "CHANGELOG.md",
    "Changelog.md",
    "changelog.md",
    "CHANGELOG.MD",
    "CHANGELOG",
    "changelog",
)
PLUGIN_I18N_MAX_FILES = 16
PLUGIN_I18N_MAX_BYTES = 1_000_000
PLUGIN_I18N_LOCALE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
PLUGIN_I18N_METADATA_FIELDS = ("display_name", "desc", "short_desc")
ASTRBOT_MARKET_SCHEMA_VERSION = 1
ASTRBOT_MARKET_SPEC_VERSION = "2026-11-25"
GITHUB_APP_OPTION_KEYS = {
    "GITHUB_APP_ENABLED",
    "GITHUB_APP_ID",
    "GITHUB_APP_SLUG",
    "GITHUB_APP_CLIENT_ID",
    "GITHUB_APP_CALLBACK_URL",
}
SYSTEM_OPTION_KEYS = {
    "CLOUDFLARE_EMAIL_ACCOUNT_ID",
    "CLOUDFLARE_EMAIL_API_TOKEN",
    "CLOUDFLARE_EMAIL_FROM",
    "CLOUDFLARE_EMAIL_FROM_NAME",
    "EMAIL_DAILY_LIMIT",
    "EMAIL_PROVIDER",
    "EMAIL_REGISTRATION_ENABLED",
    "EMAIL_VERIFICATION_DAILY_LIMIT_PER_USER",
    "EMAIL_VERIFICATION_REQUIRED",
    "GITHUB_ADMIN_ORG",
    *GITHUB_APP_OPTION_KEYS,
    "GITHUB_API_TOKEN",
    "GITHUB_API_TOKEN_STATUS",
    "GITHUB_CALLBACK_URL",
    "GITHUB_CLIENT_ID",
    "GITHUB_LOGIN_ENABLED",
    "GITHUB_METADATA_SYNC_ENABLED",
    "GITHUB_METADATA_SYNC_INTERVAL_SECONDS",
    "GITHUB_SCOPE",
    "GITLAB_CALLBACK_URL",
    "GITLAB_CLIENT_ID",
    "GITLAB_LOGIN_ENABLED",
    "GITLAB_SCOPE",
    "GITEE_CALLBACK_URL",
    "GITEE_CLIENT_ID",
    "GITEE_LOGIN_ENABLED",
    "GITEE_SCOPE",
    "ATOMGIT_API_BASE_URL",
    "ATOMGIT_CALLBACK_URL",
    "ATOMGIT_CLIENT_ID",
    "ATOMGIT_LOGIN_ENABLED",
    "ATOMGIT_SCOPE",
    "GITEA_CALLBACK_URL",
    "GITEA_CLIENT_ID",
    "GITEA_LOGIN_ENABLED",
    "GITEA_SCOPE",
    "LOGIN_AGREEMENT_ENABLED",
    "LOGIN_AGREEMENT_TEXT",
    "MARKET_COMMENTS_ENABLED",
    "MARKET_LIKES_ENABLED",
    "MARKET_REVIEW_AUTO_APPROVE_ENABLED",
    "MARKET_REVIEW_MODE",
    "MARKET_SUBMISSIONS_ENABLED",
    "MAX_PLUGIN_TAGS",
    "PLUGIN_AUTO_APPROVE_ENABLED",
    "PUBLIC_LOGIN_ENABLED",
    "SERVICE_TERMS_ENABLED",
    "SERVICE_TERMS_TEXT",
    "SITE_CONTACT_EMAIL",
    "SITE_DESCRIPTION",
    "SITE_DOCS_URL",
    "SITE_ICON_URL",
    "SITE_NAME",
    "SITE_SUBTITLE",
    "SMTP_FROM",
    "SMTP_FROM_NAME",
    "SMTP_AUTH_METHOD",
    "SMTP_ENCRYPTION",
    "SMTP_HOST",
    "SMTP_PASSWORD",
    "SMTP_PORT",
    "SMTP_SSL",
    "SMTP_USERNAME",
    "SMTP_VALIDATE_CERTS",
    "WEB_URL",
}
PRIVATE_USER_FIELDS = {"email", "github_email", "notification_email"}
PUBLIC_MARKET_PLUGIN_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "name",
        "display_name",
        "desc",
        "short_desc",
        "author",
        "logo",
        "repo",
        "repo_provider",
        "tags",
        "version",
        "repo_version",
        "published_version",
        "stars",
        "likes",
        "comments_count",
        "category",
        "support_platforms",
        "social_link",
        "astrbot_version",
        "status",
        "download_url",
        "download_count",
        "cdn_enabled",
        "readme_url",
        "changelog_url",
        "i18n",
        "contributors",
        "links",
        "owner_username",
        "owner_github_login",
        "hosting_mode",
        "created_at",
        "updated_at",
        "version_updated_at",
        "listed_at",
    }
)
LOGGER = logging.getLogger(__name__)
SUBMISSION_METADATA_PREVIEW_RPM = 10
RATE_LIMIT_WINDOW_SECONDS = 60
PLUGIN_METADATA_SYNC_FIELDS = (
    "name",
    "display_name",
    "desc",
    "short_desc",
    "author",
    "social_link",
    "tags",
    "version",
    "astrbot_version",
    "category",
    "support_platforms",
)
ALLOWED_PLUGIN_CATEGORIES = {category.value for category in PluginCategory}

PLUGIN_CATEGORY_ENGLISH_LABELS = {
    "utility": "Utilities",
    "ai_context": "AI Context",
    "entertainment": "Entertainment",
    "game": "Games",
    "media": "Media",
    "productivity": "Productivity",
    "integration": "Integrations",
    "platform_adapter": "Platform Adapters",
    "provider_adapter": "Provider Adapters",
    "other": "Other",
}


def create_app(
    settings: Settings | None = None,
    store: InMemoryMarketStore | LocalFileMarketStore | PgRedisMarketStore | None = None,
) -> FastAPI:
    app = FastAPI(
        title="AstrBot Community Plugins API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        openapi_tags=[
            {"name": "plugins", "description": "插件浏览与详情"},
            {"name": "submissions", "description": "插件提交与管理"},
            {"name": "developer", "description": "开发者插件与代码平台"},
            {"name": "artifacts", "description": "插件包与自动审查结果"},
            {"name": "reviews", "description": "插件包人工复核与发布"},
            {"name": "comments", "description": "评论与点赞"},
            {"name": "integration", "description": "AstrBot 插件源"},
            {"name": "auth", "description": "认证与会话"},
            {"name": "user", "description": "个人资料与通知"},
            {"name": "announcements", "description": "公告"},
            {"name": "admin", "description": "管理员操作"},
            {"name": "core-admin", "description": "核心管理员操作"},
            {"name": "system", "description": "系统配置与安装"},
        ],
    )
    initial_settings = settings or load_settings()
    app.state.env_settings = initial_settings
    app.state.settings = initial_settings
    app.state.store = store or create_store(app.state.settings)
    app.state.storage_manager = StorageManager(
        store=app.state.store,
        settings=app.state.settings,
    )
    app.add_middleware(
        AnnouncementImageUploadMiddleware,
        user_loader=require_user,
        role_checker=can_publish_announcement,
        settings_loader=lambda: app.state.settings,
    )
    app.state.artifact_runtime = build_artifact_runtime(
        app.state.settings,
        app.state.store,
        allow_in_memory_artifacts=store is not None,
        object_storage=app.state.storage_manager.service,
        storage_refresh=app.state.storage_manager.refresh,
    )
    if app.state.artifact_runtime.job_runner is not None:
        app.state.artifact_runtime.job_runner.seo_cache_invalidator = lambda: invalidate_seo_caches(
            app
        )
    app.state.email_daily_counter = {"date": "", "count": 0}
    app.state.github_api_token_index = 0
    app.state.artifact_runtime.github_token_loader = partial(github_repository_read_token, app)
    app.state.rate_limit_counters = {}
    app.state._seo_sitemap_cache_generation = 0
    app.state.plugin_search_cache = None

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(app.state.settings.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        expose_headers=["Retry-After"],
        allow_headers=[
            "content-type",
            "authorization",
            "x-dev-github-login",
            "idempotency-key",
        ],
    )

    @app.middleware("http")
    async def add_cache_control(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        if "cache-control" not in response.headers:
            response.headers["Cache-Control"] = cache_control_for_path(
                request.url.path,
                response.headers.get("content-type", ""),
                response.status_code,
            )
        return response

    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(GitSourceError, git_source_error_handler)
    app.add_exception_handler(PluginIdentityConflict, plugin_identity_conflict_handler)
    app.add_exception_handler(GithubIdentityConflict, github_identity_conflict_handler)
    app.add_exception_handler(UserIdentityConflict, user_identity_conflict_handler)

    async def github_list_repositories(
        request: Request, user: dict[str, Any], page: int
    ) -> dict[str, Any]:
        access = await access_for_request(request, user)
        return await access.list_repositories(page)

    register_routes(app)
    app.include_router(build_artifact_router(runtime_settings_for_app=runtime_settings_for_app))
    app.include_router(
        build_github_app_router(
            runtime_settings_for_app=runtime_settings_for_app,
            set_cookie=set_cookie,
            delete_cookie=delete_cookie,
        )
    )
    app.include_router(
        build_email_account_router(
            runtime_settings_for_app=runtime_settings_for_app,
            call_store=call_store,
            require_user=require_user,
            enrich_private_user=enrich_private_user,
            set_cookie=set_cookie,
            is_valid_email=is_valid_email,
            send_email=send_email,
        )
    )
    app.include_router(
        build_plugin_grant_router(
            runtime_settings_for_app=runtime_settings_for_app,
            call_store=call_store,
            require_user=require_user,
        )
    )
    app.include_router(
        build_git_provider_router(
            runtime_settings_for_app=runtime_settings_for_app,
            call_store=call_store,
            current_user=current_user,
            require_user=require_user,
            set_cookie=set_cookie,
            delete_cookie=delete_cookie,
            enforce_user_rpm_limit=enforce_user_rpm_limit,
            github_list_repositories=github_list_repositories,
        )
    )
    app.include_router(
        build_media_proxy_router(
            current_user_fn=current_user,
            runtime_settings_fn=runtime_settings_for_app,
        )
    )
    app.include_router(
        build_avatar_router(
            runtime_settings_for_app=runtime_settings_for_app,
            call_store=call_store,
            require_user=require_user,
            enrich_private_user=enrich_private_user,
        )
    )
    app.include_router(
        build_comment_image_router(
            runtime_settings_for_app=runtime_settings_for_app,
            call_store=call_store,
            require_user=require_user,
            parse_iso_datetime=parse_iso_datetime,
        )
    )
    app.include_router(
        build_plugin_report_router(
            call_store=call_store, require_user=require_user, require_admin=require_admin
        )
    )
    app.include_router(build_object_storage_router(require_core_admin=require_core_admin))
    register_market_web_routes(app)
    return app


async def git_source_error_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, GitSourceError)
    return JSONResponse(
        status_code=exc.status_code, content={"error": exc.message, "code": exc.code}
    )


async def user_identity_conflict_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, UserIdentityConflict)
    return JSONResponse(status_code=409, content={"error": str(exc), "code": exc.code})


async def github_identity_conflict_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, GithubIdentityConflict)
    return JSONResponse(
        status_code=409, content={"error": str(exc), "code": "github_identity_conflict"}
    )


async def plugin_identity_conflict_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, PluginIdentityConflict)
    return JSONResponse(
        status_code=409, content={"error": str(exc), "code": "plugin_identity_conflict"}
    )


async def http_exception_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)
    if isinstance(exc.detail, dict):
        return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=exc.headers)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": str(exc.detail)},
        headers=exc.headers,
    )


def create_store(
    settings: Settings,
) -> InMemoryMarketStore | LocalFileMarketStore | PgRedisMarketStore:
    if settings.is_local_storage():
        return LocalFileMarketStore(
            settings.local_data_path,
            settings.session_max_age_seconds,
        )
    if settings.database_url and settings.redis_url:
        return PgRedisMarketStore(
            settings.database_url,
            settings.redis_url,
            settings.session_max_age_seconds,
        )
    return InMemoryMarketStore(session_ttl_seconds=settings.session_max_age_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    await maybe_call_store_lifecycle(app, "connect")
    github_app_updates = github_app_settings_updates(await load_system_options(app.state.store))
    if github_app_updates:
        app.state.settings = app.state.settings.with_updates(**github_app_updates)
    await app.state.storage_manager.initialize()
    await app.state.artifact_runtime.start(app.state.store)
    await bootstrap_internal_core_admin(app)
    sync_task = asyncio.create_task(github_metadata_sync_worker(app))
    storage_migration_task = asyncio.create_task(
        storage_migration_worker(app.state.storage_manager)
    )
    try:
        yield None
    finally:
        for task in (sync_task, storage_migration_task):
            task.cancel()
        for task in (sync_task, storage_migration_task):
            try:
                await task
            except asyncio.CancelledError:
                # Expected during application shutdown after cancelling background workers.
                pass
        await app.state.artifact_runtime.close()
        await app.state.storage_manager.close()
        await maybe_call_store_lifecycle(app, "close")


async def maybe_call_store_lifecycle(app: FastAPI, method_name: str) -> None:
    method = getattr(app.state.store, method_name, None)
    if not method:
        return
    await resolve_optional_awaitable(method())


async def resolve_optional_awaitable(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def bootstrap_internal_core_admin(app: FastAPI) -> None:
    settings = app.state.settings
    if settings.core_admin_username and settings.core_admin_password_hash:
        await resolve_optional_awaitable(
            app.state.store.create_internal_admin(
                settings.core_admin_username,
                settings.core_admin_password_hash,
            )
        )
        return
    if settings.core_admin_username and settings.core_admin_password:
        existing = await resolve_optional_awaitable(
            app.state.store.get_user_by_internal_username(settings.core_admin_username)
        )
        if (
            existing
            and existing.get("role") == Role.CORE_ADMIN.value
            and verify_password(
                settings.core_admin_password, str(existing.get("password_hash") or "")
            )
        ):
            password_hash = str(existing["password_hash"])
        else:
            password_hash = hash_password(settings.core_admin_password)
            await resolve_optional_awaitable(
                app.state.store.create_internal_admin(
                    settings.core_admin_username,
                    password_hash,
                )
            )
        app.state.settings = settings.with_updates(core_admin_password_hash=password_hash)
        return
    if settings.is_local_storage():
        find_admin = getattr(app.state.store, "get_first_internal_core_admin", None)
        admin = find_admin() if find_admin else None
        if admin:
            app.state.settings = settings.with_updates(
                core_admin_username=str(admin["internal_username"]),
                core_admin_password_hash=str(admin["password_hash"]),
            )


def register_routes(app: FastAPI) -> None:
    @app.api_route("/docs/rest", methods=["GET", "HEAD"], include_in_schema=False)
    async def rest_api_docs(request: Request) -> Response:
        ctx = await site_seo_context_for_request(request)
        return render_market_web_page(request, ctx, build_rest_docs_page(ctx))

    @app.get(
        "/health",
        tags=["system"],
        summary="健康检查",
        description="返回服务状态，包括数据库和 Redis 连接情况。",
    )
    async def health(request: Request) -> dict[str, Any]:
        settings = get_settings(request)
        if settings.is_local_storage():
            database_status = "local"
            redis_status = "local"
        else:
            database_status = "configured" if settings.database_url else "missing"
            redis_status = "configured" if settings.redis_url else "missing"
        return {
            "status": "ok",
            "storage_mode": settings.storage_mode,
            "setup": "required" if settings.is_setup_required() else "complete",
            "database": database_status,
            "redis": redis_status,
            "artifacts": await request.app.state.artifact_runtime.health_status(),
        }

    @app.get(
        "/v1/site",
        tags=["system"],
        summary="获取站点配置",
        description="返回站点名称、图标、描述、初始化状态、认证方式、市场功能开关等公开配置。",
    )
    async def site_config(request: Request, response: Response) -> dict[str, Any]:
        settings = get_settings(request)
        runtime_config = await effective_runtime_config(request)
        setup_required = settings.is_setup_required()
        if setup_required:
            response.headers["Cache-Control"] = "private, no-store"
        payload = {
            **get_site_config(settings, runtime_config),
            "setup_required": setup_required,
            "auth": get_public_auth_config(settings, runtime_config),
            "market": get_public_market_config(settings, runtime_config),
        }
        if settings.is_local_storage():
            payload["storage_mode"] = "local"
        return payload

    @app.get(
        "/v1/admin/settings",
        tags=["core-admin"],
        summary="获取系统设置",
        description="获取完整的系统设置，包括数据库、Redis、OAuth、邮件等。仅核心管理员可用。",
        responses={403: {"description": "需要核心管理员权限"}, 401: {"description": "未登录"}},
    )
    async def admin_settings(request: Request) -> dict[str, Any]:
        user = await require_user(request)
        if not is_core_admin(user):
            raise error(403, "Only core admin can manage system settings")
        settings = get_settings(request)
        runtime_config = await effective_runtime_config(request)
        return build_system_settings(settings, runtime_config, include_secrets=False)

    @app.put(
        "/v1/admin/settings",
        tags=["core-admin"],
        summary="更新系统设置",
        description="更新系统设置。部分修改需要重启服务才能生效。仅核心管理员可用。",
        responses={
            403: {"description": "需要核心管理员权限"},
            400: {"description": "参数校验失败"},
        },
    )
    async def update_admin_settings(
        request: Request,
        payload: SystemSettingsPayload,
    ) -> dict[str, Any]:
        user = await require_user(request)
        if not is_core_admin(user):
            raise error(403, "Only core admin can manage system settings")
        settings = get_settings(request)
        runtime_config = await effective_runtime_config(request)
        validate_system_settings_payload(payload, runtime_config, settings)
        await save_system_options(
            request,
            runtime_values_from_system_settings(payload, runtime_config, settings),
        )
        updated_runtime_config = await effective_runtime_config(request)
        updated = build_system_settings(settings, updated_runtime_config, include_secrets=False)
        request.app.state.settings = settings_from_system_settings(
            settings,
            payload,
            runtime_config,
        )
        request.app.state.storage_manager.update_settings(request.app.state.settings)
        request.app.state.artifact_runtime.update_settings(request.app.state.settings)
        invalidate_seo_caches(request.app)
        return {
            "saved": True,
            "restart_required": settings_restart_required(settings, updated_runtime_config),
            "settings": updated,
        }

    @app.post(
        "/v1/admin/settings/github-tokens/verify",
        tags=["core-admin"],
        summary="重新验证 GitHub API Token",
        description="重新验证 Token 池中的指定 Token，并更新脱敏状态。仅核心管理员可用。",
        responses={
            200: {"description": "验证完成"},
            400: {"description": "Token 索引无效"},
            401: {"description": "未登录"},
            403: {"description": "需要核心管理员权限"},
        },
    )
    async def verify_admin_github_token(
        request: Request,
        payload: GithubTokenVerifyPayload,
    ) -> dict[str, Any]:
        user = await require_user(request)
        if not is_core_admin(user):
            raise error(403, "Only core admin can manage system settings")
        settings = get_settings(request)
        runtime_config = await effective_runtime_config(request)
        market_settings = build_market_settings(settings, runtime_config)
        token_value = str(market_settings.get("api_token") or "")
        tokens = parse_github_api_tokens(token_value)
        if payload.index >= len(tokens):
            raise error(400, "GitHub API token index is out of range")
        await verify_github_api_token(
            get_store(request),
            token_value,
            tokens[payload.index],
        )
        updated_runtime_config = await effective_runtime_config(request)
        return redact_market_settings(build_market_settings(settings, updated_runtime_config))

    @app.post(
        "/v1/admin/settings/email/test",
        tags=["core-admin"],
        summary="测试邮件发送",
        description="用当前邮件配置发送一封测试邮件。仅核心管理员可用。",
        responses={
            403: {"description": "需要核心管理员权限"},
            400: {"description": "收件人邮箱格式无效"},
        },
    )
    async def send_test_email(request: Request, payload: TestEmailPayload) -> dict[str, bool]:
        user = await require_user(request)
        if not is_core_admin(user):
            raise error(403, "Only core admin can test email settings")
        if not is_valid_email(payload.to):
            raise error(400, "Invalid recipient email")
        settings = await runtime_settings_for_app(request.app)
        await send_email(request.app, settings, payload.to, payload.subject, payload.body)
        return {"sent": True}

    @app.get(
        "/v1/admin/setup/status",
        tags=["core-admin"],
        summary="获取安装状态",
        description="返回数据库、Redis 等基础设施的安装状态。仅核心管理员可用。",
        responses={403: {"description": "需要核心管理员权限"}},
    )
    async def admin_setup_status(request: Request) -> dict[str, Any]:
        user = await require_user(request)
        if not is_core_admin(user):
            raise error(403, "Only core admin can view setup status")
        settings = get_settings(request)
        runtime_config = await effective_runtime_config(request)
        return build_setup_status_response(
            settings,
            runtime_config,
            include_saved_setup=True,
            redact_saved_setup=False,
        )

    @app.get(
        "/v1/setup/status",
        tags=["core-admin"],
        summary="获取安装状态（安装阶段）",
        description="仅在首次安装未完成时可用。返回脱敏后的安装状态。",
        responses={404: {"description": "安装已完成，此接口不可用"}},
    )
    async def setup_status(request: Request) -> dict[str, Any]:
        settings = get_settings(request)
        if not settings.is_setup_required():
            raise error(404, "Setup status is unavailable after initial setup")
        return build_setup_status_response(
            settings,
            await effective_runtime_config(request),
            include_saved_setup=True,
            redact_saved_setup=True,
        )

    @app.post(
        "/v1/setup",
        tags=["core-admin"],
        summary="完成首次安装",
        description="配置数据库、Redis、核心管理员等基础设施。仅首次安装未完成时可用。",
        responses={
            200: {"description": "安装成功"},
            404: {"description": "安装已完成"},
            400: {"description": "参数校验失败"},
        },
    )
    async def save_setup(
        request: Request,
        payload: SetupConfig,
    ) -> dict[str, Any]:
        settings = get_settings(request)
        if not settings.is_setup_required():
            raise error(404, "Setup is unavailable after initial setup; update .env instead")
        github_app_options = github_app_option_values(payload.github_app)
        if settings.is_local_storage():
            validate_setup_payload(payload, local_storage=True)
            core_admin_password_hash = hash_password(payload.admin.password)
            store = get_store(request)
            await resolve_optional_awaitable(
                store.create_internal_admin(payload.admin.username, core_admin_password_hash)
            )
            await save_system_options_to_store(
                store,
                {
                    **_market_review_option_values(payload.market),
                    **github_app_options,
                    "SITE_ICON_URL": payload.site.icon_url,
                    "SITE_NAME": payload.site.name,
                    "WEB_URL": payload.site.web_url,
                },
            )
            write_env_file(
                settings.env_file_path,
                local_setup_env_values(settings, payload, core_admin_password_hash),
            )
            request.app.state.settings = settings.with_updates(
                **github_app_settings_updates(github_app_options),
                core_admin_password_hash=core_admin_password_hash,
                core_admin_username=payload.admin.username,
                site_icon_url=payload.site.icon_url,
                site_name=payload.site.name,
                web_url=payload.site.web_url,
            )
            request.app.state.settings = settings_with_runtime_config(
                request.app.state.settings,
                await load_system_options(store),
            )
            request.app.state.storage_manager.update_settings(request.app.state.settings)
            request.app.state.artifact_runtime.update_settings(request.app.state.settings)
            return {
                "saved": True,
                "restart_required": False,
                "activated": True,
                "github_app": build_github_app_settings(request.app.state.settings, {}),
                "message": "Configuration saved and local file storage is active.",
            }
        validate_setup_payload(payload, local_storage=False)
        assert payload.postgres is not None and payload.redis is not None
        database_url = build_postgres_url(payload.postgres.model_dump())
        redis_url = build_redis_url(payload.redis.model_dump())
        core_admin_password_hash = hash_password(payload.admin.password)
        initializer = getattr(
            request.app.state,
            "setup_initializer",
            initialize_setup_infrastructure,
        )
        new_store = await resolve_optional_awaitable(
            initializer(payload, database_url, redis_url, core_admin_password_hash)
        )
        try:
            await save_system_options_to_store(
                new_store,
                {
                    **_market_review_option_values(payload.market),
                    **github_app_options,
                    "SITE_ICON_URL": payload.site.icon_url,
                    "SITE_NAME": payload.site.name,
                    "WEB_URL": payload.site.web_url,
                },
            )
            write_env_file(
                settings.env_file_path,
                setup_env_values(
                    payload,
                    database_url,
                    redis_url,
                    core_admin_password_hash,
                ),
            )
        except Exception:
            await close_setup_store(new_store)
            raise
        request.app.state.settings = settings.with_updates(
            **github_app_settings_updates(github_app_options),
            core_admin_password_hash=core_admin_password_hash,
            core_admin_username=payload.admin.username,
            database_url=database_url,
            redis_url=redis_url,
            site_icon_url=payload.site.icon_url,
            site_name=payload.site.name,
            web_url=payload.site.web_url,
        )
        await activate_setup_store(request.app, new_store)
        request.app.state.settings = settings_with_runtime_config(
            request.app.state.settings,
            await load_system_options(request.app.state.store),
        )
        request.app.state.storage_manager.update_settings(request.app.state.settings)
        request.app.state.artifact_runtime.update_settings(request.app.state.settings)
        return {
            "saved": True,
            "restart_required": False,
            "activated": True,
            "github_app": build_github_app_settings(request.app.state.settings, {}),
            "message": "Configuration saved and PostgreSQL/Redis storage is active.",
        }

    @app.get(
        "/v1/me",
        tags=["user"],
        summary="获取当前用户信息",
        description="返回当前登录用户的公开信息，包括角色、GitHub 信息等。",
        responses={401: {"description": "未登录"}},
    )
    async def me(request: Request) -> dict[str, Any]:
        user = await require_user(request)
        if not is_admin(user) and user.get("github_login"):
            cache = getattr(request.app.state, "_org_admin_check_cache", None)
            if cache is None:
                cache = {}
                request.app.state._org_admin_check_cache = cache
            user_id = str(user["id"])
            now = datetime.now(UTC)
            last_checked = cache.get(user_id)
            if last_checked is None or now - last_checked > timedelta(minutes=10):
                cache[user_id] = now
                try:
                    await promote_org_admin_if_needed(request, user)
                except Exception:
                    logging.getLogger("astrbot_market.auth").exception(
                        "Failed to verify organization admin membership for user %s", user_id
                    )
                user = await call_store(request, "get_user_by_id", user_id) or user
        return await enrich_private_user(request, user)

    @app.patch(
        "/v1/me/profile",
        tags=["user"],
        summary="更新个人资料",
        description="更新当前用户的资料，包括显示名、个人简介、GitHub Token、通知偏好等。",
        responses={
            401: {"description": "未登录"},
            400: {"description": "无更新字段或包含不允许直接修改的字段"},
            404: {"description": "用户不存在"},
        },
    )
    async def update_my_profile(request: Request, payload: UserProfileUpdate) -> dict[str, Any]:
        user = await require_user(request)
        profile = {key: value for key, value in payload.model_dump().items() if value is not None}
        if not profile:
            raise error(400, "No fields to update")
        if "avatar_url" in profile:
            # Uploaded avatars are managed only through POST/DELETE /v1/me/avatar; the OAuth
            # avatar_url column is owned by the login flow and must not be hand-edited.
            raise error(400, "avatar_url cannot be updated directly; use POST /v1/me/avatar")
        if "bio" in profile:
            bio_value = str(profile["bio"])
            if any((ord(ch) < 32 and ch not in {"\n", "\t"}) or ord(ch) == 127 for ch in bio_value):
                raise error(400, "个人简介包含不支持的控制字符")
            if len(bio_value) > MAX_USER_BIO_LENGTH:
                raise error(400, f"个人简介不能超过 {MAX_USER_BIO_LENGTH} 个字符")
        if (
            "notification_email" in profile
            and profile["notification_email"]
            and not is_valid_email(profile["notification_email"])
        ):
            raise error(400, "Notification email is invalid")
        updated = await call_store(request, "update_user_profile", user["id"], profile)
        if not updated:
            raise error(404, "User not found")
        return await enrich_private_user(request, updated)

    @app.get(
        "/v1/me/notifications",
        tags=["user"],
        summary="获取通知列表",
        description="返回当前用户的通知列表，支持分页。",
        responses={401: {"description": "未登录"}},
    )
    async def my_notifications(
        request: Request,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        user = await require_user(request)
        safe_limit = max(1, min(int(limit or 20), 100))
        safe_offset = max(0, int(offset or 0))
        return {
            "items": await call_store(
                request,
                "list_notifications",
                user["id"],
                safe_limit,
                safe_offset,
            ),
            "total": await call_store(request, "count_notifications", user["id"]),
            "unread_count": await call_store(request, "count_unread_notifications", user["id"]),
            "limit": safe_limit,
            "offset": safe_offset,
        }

    @app.get(
        "/v1/me/notifications/unread-count",
        tags=["user"],
        summary="获取未读通知数",
        description="返回当前用户的未读通知数量。",
        responses={401: {"description": "未登录"}},
    )
    async def my_unread_notification_count(request: Request) -> dict[str, int]:
        user = await require_user(request)
        return {"count": await call_store(request, "count_unread_notifications", user["id"])}

    @app.post(
        "/v1/me/notifications/read",
        tags=["user"],
        summary="标记通知已读",
        description="将当前用户的所有通知标记为已读。",
        responses={401: {"description": "未登录"}},
    )
    async def mark_my_notifications_read(request: Request) -> dict[str, int]:
        user = await require_user(request)
        return {"updated": await call_store(request, "mark_notifications_read", user["id"])}

    @app.delete(
        "/v1/me/notifications",
        tags=["user"],
        summary="清空全部通知",
        description="删除当前用户的所有通知。",
        responses={401: {"description": "未登录"}},
    )
    async def clear_my_notifications(request: Request) -> dict[str, int]:
        user = await require_user(request)
        return {"deleted": await call_store(request, "delete_notifications", user["id"], None)}

    @app.delete(
        "/v1/me/notifications/{notification_id}",
        tags=["user"],
        summary="删除单条通知",
        description="删除当前用户的指定通知。",
        responses={401: {"description": "未登录"}},
    )
    async def delete_my_notification(request: Request, notification_id: str) -> dict[str, int]:
        user = await require_user(request)
        return {
            "deleted": await call_store(
                request,
                "delete_notifications",
                user["id"],
                [notification_id],
            )
        }

    @app.post(
        "/v1/me/notifications/delete",
        tags=["user"],
        summary="批量删除通知",
        description="删除当前用户的多条通知。",
        responses={401: {"description": "未登录"}, 400: {"description": "缺少通知 ID"}},
    )
    async def delete_my_notifications(
        request: Request,
        payload: NotificationDeletePayload,
    ) -> dict[str, int]:
        user = await require_user(request)
        if not payload.ids:
            raise error(400, "Notification ids are required")
        return {
            "deleted": await call_store(
                request,
                "delete_notifications",
                user["id"],
                payload.ids,
            )
        }

    @app.get(
        "/v1/me/plugins",
        tags=["developer"],
        summary="获取我提交的插件",
        description="返回本人和协助管理的插件，包括 CDN 送审状态 cdn_state 和最近错误码 last_error_code。",
        responses={401: {"description": "未登录"}, 403: {"description": "需要开发者权限"}},
    )
    async def my_plugins(request: Request) -> dict[str, list[dict[str, Any]]]:
        user = await require_user(request)
        store = get_store(request)
        tier = await resolve_account_tier(store, user)
        is_developer = is_developer_tier(tier)
        if not is_developer and not await call_store(
            request, "has_any_active_incoming_plugin_grant", user["id"]
        ):
            raise HTTPException(
                403,
                {
                    "code": "developer_required",
                    "error": "仅开发者及以上身份可查看自己的插件",
                },
            )
        items = (
            await call_store(
                request,
                "list_user_plugins",
                user["id"],
                user.get("github_login") or "",
            )
            if is_developer
            else []
        )
        delegated = await call_store(request, "list_delegated_plugins_for_user", user["id"])
        plugins = items + delegated
        states = await CdnSubscriptions(store).states_for_plugins([item["id"] for item in plugins])
        for plugin in plugins:
            plugin["cdn_state"], plugin["last_error_code"] = states.get(plugin["id"], ("", ""))
        return {"items": items, "delegated_items": delegated}

    @app.get(
        "/v1/me/api-keys",
        tags=["user"],
        summary="获取我的 API Key",
        description="返回当前用户创建的 API Key 列表（不含 Key 值）。",
        responses={401: {"description": "未登录"}},
    )
    async def my_api_keys(request: Request) -> dict[str, list[dict[str, Any]]]:
        user = await require_user(request)
        keys = await call_store(request, "list_api_keys_for_user", user["id"])
        return {"items": [public_api_key(key) for key in keys]}

    @app.post(
        "/v1/me/api-keys",
        status_code=201,
        tags=["user"],
        summary="创建 API Key",
        description="为当前用户创建一个新的 API Key。注册用户仅可创建只读权限，开发者及以上可创建写入权限。",
        responses={
            401: {"description": "未登录"},
            403: {"description": "权限不足"},
            201: {"description": "创建成功"},
        },
    )
    async def issue_my_api_key(request: Request, payload: ApiKeyCreate) -> dict[str, Any]:
        user = await require_user(request)
        store = get_store(request)
        tier = await resolve_account_tier(store, user)
        has_oauth = await has_bound_oauth_identity(store, user)
        can_write = can_issue_write_api_key(tier, has_oauth)
        scopes = list(payload.scopes)
        if "scopes" not in payload.model_fields_set and not can_write:
            scopes = ["market:read"]
        if "market:write" in scopes and not can_write:
            code = (
                "oauth_binding_required"
                if str(tier) == "developer" and not has_oauth
                else "developer_required"
            )
            raise HTTPException(
                403,
                {
                    "code": code,
                    "error": "仅开发者及以上身份可创建包含写入权限的 API Key，请先绑定 OAuth 账号",
                },
            )
        api_key = await call_store(request, "issue_api_key", payload.name, user["id"], scopes)
        return public_api_key(api_key, include_key=True)

    @app.delete(
        "/v1/me/api-keys/{api_key_id}",
        tags=["user"],
        summary="删除 API Key",
        description="删除当前用户的指定 API Key。",
        responses={401: {"description": "未登录"}},
    )
    async def delete_my_api_key(request: Request, api_key_id: str) -> dict[str, int]:
        user = await require_user(request)
        return {"deleted": await call_store(request, "delete_api_key", user["id"], api_key_id)}

    @app.post(
        "/v1/auth/internal/login",
        tags=["auth"],
        summary="用户名或邮箱密码登录",
        description="使用用户名或邮箱与密码登录。如果站点关闭了公开登录，仅核心管理员可登录。",
        responses={
            200: {"description": "登录成功"},
            401: {"description": "用户名或密码错误"},
            403: {"description": "登录功能已关闭"},
        },
    )
    async def internal_login(request: Request, payload: InternalLoginPayload) -> Response:
        settings = await runtime_settings_for_app(request.app)
        user = await call_store(request, "get_user_by_login_identifier", payload.username)
        if not user or not verify_password(payload.password, user.get("password_hash", "")):
            raise error(401, "Invalid username or password")
        if not settings.public_login_enabled and not is_core_admin(user):
            raise error(403, "Login is closed")
        ttl = session_ttl_for(settings, trusted=payload.trust_device)
        session = await call_store(
            request,
            "create_session",
            user["id"],
            trusted=payload.trust_device,
            ttl_seconds=ttl,
            user_agent=extract_request_user_agent(request),
            ip_address=extract_request_client_ip(request),
        )
        response = JSONResponse(
            {
                "user": await enrich_private_user(request, user),
                "session": public_session_info(session, current_token_hash=session["token_hash"]),
            }
        )
        set_cookie(response, settings.session_cookie_name, session["token"], settings, max_age=ttl)
        return response

    @app.get(
        "/v1/auth/github/login",
        tags=["auth"],
        summary="GitHub OAuth 登录",
        description="重定向到 GitHub OAuth 授权页面。需要在站点设置中配置 GitHub OAuth 应用。",
        responses={
            302: {"description": "重定向到 GitHub"},
            403: {"description": "GitHub 登录已关闭"},
            501: {"description": "GitHub OAuth 未配置"},
        },
    )
    async def github_login(
        request: Request,
        next: str = "",
        trust_device: bool = False,
    ) -> Response:
        settings = await runtime_settings_for_app(request.app)
        if not settings.github_login_enabled:
            return JSONResponse(status_code=403, content={"error": "GitHub login is disabled"})
        if not settings.github_client_id:
            return JSONResponse(
                status_code=501,
                content={
                    "error": "GitHub OAuth is not configured",
                    "next": "Set GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET and GITHUB_CALLBACK_URL",
                },
            )
        require_oauth_credential_key(settings.oauth_credential_key)

        state = str(uuid.uuid4())
        params = urlencode(
            {
                "client_id": settings.github_client_id,
                "redirect_uri": settings.github_callback_url,
                "scope": settings.github_scope,
                "state": state,
            }
        )
        response = RedirectResponse(f"https://github.com/login/oauth/authorize?{params}")
        set_cookie(response, settings.oauth_state_cookie_name, state, settings, max_age=600)
        destination = normalize_oauth_return_path(next) or "/"
        set_cookie(response, "github_oauth_return_to", destination, settings, max_age=600)
        set_cookie(
            response,
            "github_oauth_trust_device",
            "1" if trust_device else "0",
            settings,
            max_age=600,
        )
        return response

    @app.get(
        "/v1/auth/github/callback",
        tags=["auth"],
        summary="GitHub OAuth 回调",
        description="处理 GitHub OAuth 授权回调，创建或更新用户会话。",
        responses={
            302: {"description": "登录成功，重定向到首页"},
            400: {"description": "无效的 OAuth 回调"},
        },
    )
    async def github_callback(
        request: Request, code: str | None = None, state: str | None = None
    ) -> Response:
        settings = await runtime_settings_for_app(request.app)
        require_oauth_credential_key(settings.oauth_credential_key)
        expected_state = request.cookies.get(settings.oauth_state_cookie_name)
        if not code or not state or not expected_state or state != expected_state:
            raise error(400, "Invalid OAuth callback")

        access_token = await exchange_github_code(settings, code)
        profile = await fetch_github_profile(access_token)
        current = await current_user(request)
        profile_payload = github_profile_payload(profile)
        if current:
            user = await link_github_profile_to_user(request, current, profile_payload)
        else:
            user = await call_store(request, "upsert_github_user", profile_payload)
        await promote_org_admin_if_needed(request, user, access_token)

        existing_token = request.cookies.get(settings.session_cookie_name) or ""
        existing_session = (
            await call_store(request, "get_session_by_token", existing_token)
            if (current and existing_token)
            else None
        )
        preserve_existing = bool(
            current
            and existing_session
            and str(existing_session.get("user_id") or "") == str(user["id"])
        )
        if preserve_existing:
            auth_session_token = existing_token
            new_session = None
        else:
            requested_trust = request.cookies.get("github_oauth_trust_device") == "1"
            new_ttl = session_ttl_for(settings, trusted=requested_trust)
            new_session = await call_store(
                request,
                "create_session",
                user["id"],
                trusted=requested_trust,
                ttl_seconds=new_ttl,
                user_agent=extract_request_user_agent(request),
                ip_address=extract_request_client_ip(request),
            )
            auth_session_token = new_session["token"]

        await save_authorization(
            request.app.state.store,
            settings,
            auth_session_token,
            user["id"],
            str(profile["id"]),
            profile["login"],
            access_token,
        )
        destination = (
            normalize_oauth_return_path(request.cookies.get("github_oauth_return_to", "")) or ""
        )
        response = RedirectResponse(settings.web_url.rstrip("/") + destination)
        if new_session is not None:
            set_cookie(
                response,
                settings.session_cookie_name,
                new_session["token"],
                settings,
                max_age=int(new_session["max_age_seconds"]),
            )
        delete_cookie(response, settings.oauth_state_cookie_name, settings)
        delete_cookie(response, "github_oauth_return_to", settings)
        delete_cookie(response, "github_oauth_trust_device", settings)
        return response

    @app.get(
        "/v1/me/github/repositories", tags=["developer"], summary="选择可管理的 GitHub 插件仓库"
    )
    async def github_plugin_repositories(
        request: Request, page: int = Query(1, ge=1, le=10000)
    ) -> dict[str, Any]:
        user = await require_user(request)
        await enforce_user_rpm_limit(request, "github_repositories", user, 60)
        access = await access_for_request(request, user)
        return await access.list_repositories(page)

    @app.post("/v1/internal/artifacts/{artifact_id}/authorize-publication", include_in_schema=False)
    async def authorize_artifact_publication(request: Request, artifact_id: str) -> dict[str, str]:
        expected = request.app.state.settings.artifact_authorization_token
        supplied = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not expected or not secrets.compare_digest(supplied, expected):
            raise error(403, "Forbidden")
        return await verify_publication_access(
            request,
            artifact_id,
            oauth_repository_loader=lambda repo: fetch_publication_repository(request.app, repo),
        )

    @app.post(
        "/v1/auth/logout",
        status_code=204,
        tags=["auth"],
        summary="退出登录",
        description="撤销当前会话并清除登录 Cookie。",
        responses={204: {"description": "退出成功"}},
    )
    async def logout(request: Request, response: Response) -> None:
        settings = await runtime_settings_for_app(request.app)
        session_token = request.cookies.get(settings.session_cookie_name)
        if session_token:
            await call_store(request, "revoke_session", session_token)
        delete_cookie(response, settings.session_cookie_name, settings)

    @app.get(
        "/v1/auth/debug-login",
        tags=["auth"],
        include_in_schema=False,
        summary="开发调试登录",
        description="仅供开发环境使用。通过 GitHub 用户名直接创建会话，无需 OAuth。需要启用开发认证模式。",
        responses={
            200: {"description": "登录成功"},
            403: {"description": "开发认证已关闭"},
            400: {"description": "缺少 login 参数"},
        },
    )
    async def debug_login(
        request: Request,
        login: str = "",
        trust_device: bool = False,
    ) -> Response:
        settings = await runtime_settings_for_app(request.app)
        if not settings.enable_dev_auth:
            raise error(403, "Dev auth is disabled")
        if not login.strip():
            raise error(400, "login is required")
        user = await call_store(
            request, "upsert_github_user", {"login": login.strip(), "name": login.strip()}
        )
        ttl = session_ttl_for(settings, trusted=trust_device)
        session = await call_store(
            request,
            "create_session",
            user["id"],
            trusted=trust_device,
            ttl_seconds=ttl,
            user_agent=extract_request_user_agent(request),
            ip_address=extract_request_client_ip(request),
        )
        response = JSONResponse(
            {
                "user": await enrich_private_user(request, user),
                "session": public_session_info(session, current_token_hash=session["token_hash"]),
            }
        )
        set_cookie(response, settings.session_cookie_name, session["token"], settings, max_age=ttl)
        return response

    @app.get(
        "/v1/auth/session",
        tags=["auth"],
        summary="检查当前会话",
        description="返回当前登录状态和用户信息。",
        responses={200: {"description": "已登录"}, 401: {"description": "未登录"}},
    )
    async def auth_session(request: Request) -> dict[str, Any]:
        user = await require_user(request)
        settings = get_settings(request)
        session_token = request.cookies.get(settings.session_cookie_name) or ""
        active_session = (
            await call_store(request, "get_session_by_token", session_token)
            if session_token
            else None
        )
        payload: dict[str, Any] = {
            "authenticated": True,
            "user": await enrich_private_user(request, user),
        }
        if active_session:
            payload["session"] = public_session_info(
                active_session,
                current_token_hash=hash_session_token(session_token),
            )
        return payload

    @app.get(
        "/v1/me/sessions",
        tags=["user"],
        summary="查看当前账号活跃登录设备",
        description="列出当前账号所有未过期的登录设备与信任设备，不返回明文会话令牌。",
        responses={401: {"description": "未登录"}},
    )
    async def list_my_sessions(request: Request) -> dict[str, Any]:
        user = await require_user(request)
        settings = get_settings(request)
        session_token = request.cookies.get(settings.session_cookie_name) or ""
        current_hash = hash_session_token(session_token) if session_token else ""
        sessions = await call_store(request, "list_user_sessions", user["id"])
        return {
            "items": [
                public_session_info(item, current_token_hash=current_hash) for item in sessions
            ]
        }

    @app.delete(
        "/v1/me/sessions/{session_id}",
        tags=["user"],
        summary="注销指定登录设备",
        description="立即吊销当前账号下指定的登录设备或信任设备；如果目标是当前设备，同时清除本地登录 Cookie。",
        responses={
            401: {"description": "未登录"},
            403: {"description": "请求来源不受信任"},
            404: {"description": "设备记录不存在"},
        },
    )
    async def revoke_my_session(request: Request, session_id: str) -> Response:
        user = await require_user(request)
        settings = await runtime_settings_for_app(request.app)
        verify_trusted_mutation_origin(request, settings)
        session_token = request.cookies.get(settings.session_cookie_name) or ""
        current_hash = hash_session_token(session_token) if session_token else ""
        removed = await call_store(request, "revoke_user_session", user["id"], session_id)
        if not removed:
            raise HTTPException(
                404,
                {"code": "session_not_found", "error": "登录设备记录不存在或已失效"},
            )
        is_current = bool(current_hash and str(removed.get("token_hash") or "") == current_hash)
        response = JSONResponse({"revoked": True, "is_current": is_current})
        if is_current:
            delete_cookie(response, settings.session_cookie_name, settings)
        return response

    @app.post(
        "/v1/me/sessions/revoke-others",
        tags=["user"],
        summary="注销其他所有登录设备",
        description="吊销当前账号除当前设备之外的所有其他活跃会话与信任设备。",
        responses={
            401: {"description": "未登录"},
            403: {"description": "请求来源不受信任"},
        },
    )
    async def revoke_my_other_sessions(request: Request) -> dict[str, int]:
        user = await require_user(request)
        settings = await runtime_settings_for_app(request.app)
        verify_trusted_mutation_origin(request, settings)
        session_token = request.cookies.get(settings.session_cookie_name) or ""
        revoked_count = await call_store(
            request, "revoke_other_user_sessions", user["id"], session_token
        )
        return {"revoked_count": int(revoked_count)}

    @app.get(
        "/v1/admin/check",
        tags=["admin"],
        summary="检查管理员权限",
        description="返回当前用户的管理权限详情。",
        responses={401: {"description": "未登录"}},
    )
    async def admin_check(request: Request) -> dict[str, bool]:
        user = await require_user(request)
        return {
            "core_admin": is_core_admin(user),
            "admin": is_admin(user),
            "can_moderate_plugins": can_moderate_plugins(user),
            "can_moderate_community": can_moderate_community(user),
            "can_manage_admins": can_manage_admins(user),
        }

    @app.get(
        "/v1/permissions",
        tags=["user"],
        summary="获取当前权限",
        description="返回当前用户的五级身份分层与可执行的操作列表。",
        responses={401: {"description": "未登录"}},
    )
    async def permissions(request: Request) -> dict[str, Any]:
        user = await require_user(request)
        settings = await runtime_settings_for_app(request.app)
        tier_ctx = await user_tier_context(get_store(request), user)
        return {
            "account_tier": tier_ctx["account_tier"],
            "is_developer": tier_ctx["is_developer"],
            "has_oauth_binding": tier_ctx["has_oauth_binding"],
            "has_github_app_installation": tier_ctx["has_github_app_installation"],
            "can_submit_plugin": tier_ctx["has_oauth_binding"]
            or tier_ctx["has_github_app_installation"]
            or allow_local_admin_repo_override(settings, user),
            "can_submit_zip_plugin": can_submit_zip_plugin(user, tier_ctx["account_tier"]),
            "can_create_write_api_key": can_issue_write_api_key(
                tier_ctx["account_tier"], tier_ctx["has_oauth_binding"]
            ),
            "can_edit_any_plugin": is_admin(user),
            "can_moderate_plugins": can_moderate_plugins(user),
            "can_moderate_community": can_moderate_community(user),
            "can_publish_announcement": can_publish_announcement(user),
            "can_manage_admins": can_manage_admins(user),
        }

    @app.get(
        "/v1/plugins",
        tags=["plugins"],
        summary="获取已上架插件列表",
        description="返回所有已上架的插件。无需登录。",
        responses={200: {"description": "插件列表"}},
    )
    async def list_plugins(request: Request) -> dict[str, list[dict[str, Any]]]:
        plugins = await list_public_plugins_with_artifacts(request)
        return {"items": [public_market_plugin(plugin) for plugin in plugins]}

    @app.get(
        "/v1/plugins/search",
        tags=["plugins"],
        summary="搜索已上架插件",
        description="使用服务端多字段 BM25 索引检索已上架插件，并结合默认综合分做轻度加权排序。",
        responses={200: {"description": "检索命中列表"}},
    )
    async def search_plugins(
        request: Request,
        q: str = "",
        category: str = "",
    ) -> dict[str, Any]:
        query_text = str(q or "").strip()[:MAX_QUERY_LENGTH]
        if not query_text:
            return {"query": "", "total": 0, "items": []}

        plugins = await call_store(request, "list_public_plugins")
        signals = await load_plugin_ranking_signals(request)
        ranking_scores = compute_plugin_ranking_scores(plugins, signals)
        fingerprint = compute_plugins_search_fingerprint(plugins)
        cached = getattr(request.app.state, "plugin_search_cache", None)
        if cached is not None and cached[0] == fingerprint:
            index = cached[1]
        else:
            index = PluginSearchIndex(plugins)
            request.app.state.plugin_search_cache = (fingerprint, index)

        items = index.search(query_text, category=category, ranking_scores=ranking_scores)
        return {"query": query_text, "total": len(items), "items": items}

    @app.get(
        "/v1/authors",
        tags=["plugins"],
        summary="获取公开作者列表",
        description="返回公开作者名及其是否有已上架插件。无需登录。",
        responses={200: {"description": "作者列表"}},
    )
    async def list_authors(request: Request) -> dict[str, list[dict[str, Any]]]:
        users = await call_store(request, "list_users")
        plugins = await call_store(request, "list_public_plugins")
        listed_owner_ids = {
            str(plugin.get("owner_user_id") or "")
            for plugin in plugins
            if plugin.get("owner_user_id")
        }
        listed_usernames = {
            str(plugin.get("owner_username") or "").strip().lower()
            for plugin in plugins
            if str(plugin.get("owner_username") or "").strip()
        }
        items = []
        for user in users:
            username = str(
                user.get("public_username")
                or user.get("github_login")
                or user.get("internal_username")
                or ""
            ).strip()
            if not username:
                continue
            items.append(
                {
                    "username": username,
                    "has_listed_plugins": str(user.get("id") or "") in listed_owner_ids
                    or username.lower() in listed_usernames,
                }
            )
        return {"items": items}

    @app.get(
        "/v1/authors/{username}/plugins",
        tags=["plugins"],
        summary="获取作者已上架插件",
        description="返回指定作者的公开主页信息及已上架插件列表。无需登录。",
        responses={200: {"description": "插件列表"}, 404: {"description": "作者不存在"}},
    )
    async def list_author_plugins(request: Request, username: str) -> dict[str, Any]:
        author = await _resolve_author_by_username(request, username)
        canonical_username = canonical_author_username(author, fallback=username)
        plugins = await _list_listed_plugins_for_author(request, author, canonical_username)
        plugins = await enrich_plugins_with_artifacts(request, plugins)
        if not author and not plugins:
            raise error(404, "Author not found")
        identities = (
            await list_active_oauth_identities(get_store(request), str(author["id"]))
            if author and author.get("id")
            else []
        )
        oauth_profiles = author_oauth_profiles(identities)
        github_profile = next(
            (item for item in oauth_profiles if item.get("provider") == GITHUB_PROVIDER),
            None,
        )
        github_url = github_profile["url"] if github_profile else ""
        if not github_url and not author:
            fallback_login = next(
                (
                    str(item.get("owner_github_login") or "").strip()
                    for item in plugins
                    if item.get("owner_github_login")
                ),
                "",
            )
            if fallback_login:
                github_url = f"https://github.com/{quote(fallback_login, safe='')}"
        return {
            "username": canonical_username,
            "display_name": user_display_name(author) if author else username,
            "bio": str(author.get("bio") or "") if author else "",
            "avatar_url": effective_avatar_url(author) if author else "",
            "github_url": github_url,
            "oauth_profiles": oauth_profiles,
            "items": [public_market_plugin(plugin) for plugin in plugins],
        }

    @app.get(
        "/plugins.json",
        tags=["integration"],
        summary="AstrBot 插件源",
        description="返回 AstrBot 插件市场的完整插件源数据（Schema Version 1，含 $meta 与 author/name 键）。无需登录。",
        response_model=dict[str, dict[str, Any]],
    )
    async def astrbot_plugin_source(request: Request) -> JSONResponse:
        return JSONResponse(content=await build_astrbot_plugin_source_for_request(request))

    @app.get(
        "/plugins-md5.json",
        tags=["integration"],
        summary="AstrBot 插件源 MD5",
        description="返回插件源数据的 MD5 校验值，用于增量更新检测。无需登录。",
    )
    async def astrbot_plugin_source_md5(request: Request) -> dict[str, str]:
        feed = await build_astrbot_plugin_source_for_request(request)
        return {"md5": digest_plugin_source(feed)}

    @app.get(
        "/v1/astrbot/plugins",
        tags=["integration"],
        summary="AstrBot 插件源 v1",
        response_model=dict[str, dict[str, Any]],
    )
    @app.get(
        "/v1/astrbot/plugins.json",
        tags=["integration"],
        summary="AstrBot 插件源 v1",
        response_model=dict[str, dict[str, Any]],
    )
    async def astrbot_plugin_source_v1(request: Request) -> JSONResponse:
        return JSONResponse(content=await build_astrbot_plugin_source_for_request(request))

    @app.get(
        "/v1/astrbot/plugins-md5.json",
        tags=["integration"],
        summary="AstrBot 插件源 v1 MD5",
        description="返回 v1 插件源数据的 MD5 校验值。",
    )
    async def astrbot_plugin_source_v1_md5(request: Request) -> dict[str, str]:
        feed = await build_astrbot_plugin_source_for_request(request)
        return {"md5": digest_plugin_source(feed)}

    @app.get(
        "/v1/plugins/submissions",
        tags=["submissions"],
        summary="获取待审核提交列表",
        description="获取所有待审核的插件提交。仅管理员可用。",
        responses={401: {"description": "未登录"}, 403: {"description": "需要管理员权限"}},
    )
    async def list_submissions(request: Request) -> dict[str, list[dict[str, Any]]]:
        user = await require_user(request)
        if not is_admin(user):
            raise error(403, "Forbidden")
        return {"items": await call_store(request, "list_submissions")}

    @app.post(
        "/v1/plugins/submissions/metadata-preview",
        tags=["submissions"],
        summary="预取插件提交元数据",
        description="根据 GitHub 仓库地址预取可用于插件提交表单的元数据。需要登录并验证仓库归属。",
        responses={
            200: {"description": "预取成功"},
            401: {"description": "未登录"},
            403: {"description": "插件提交已关闭或无仓库权限"},
            400: {"description": "参数校验失败"},
            429: {"description": "GitHub API 速率限制"},
        },
    )
    async def preview_submission_metadata(
        request: Request,
        payload: PluginSubmissionMetadataPreviewPayload,
    ) -> dict[str, Any]:
        user = await require_user(request)
        await enforce_user_rpm_limit(
            request,
            "submission_metadata_preview",
            user,
            SUBMISSION_METADATA_PREVIEW_RPM,
        )
        settings = await runtime_settings_for_app(request.app)
        if not settings.market_submissions_enabled:
            raise error(403, "Plugin submissions are closed")
        target_owner, delegated_access = await resolve_submission_owner(
            request, user, payload.owner_user_id
        )
        local_override = allow_local_admin_repo_override(settings, user) and not delegated_access
        if delegated_access:
            await require_plugin_submission_gate(
                get_store(request), user, target_owner["id"], allow_override=local_override
            )
            proof = await require_plugin_repository_access(
                request,
                user,
                {"id": "", "owner_user_id": target_owner["id"], "repo": payload.repo},
                delegated_access,
                expected_repository_id=payload.repository_id,
            )
        else:
            await require_submission_oauth_gate(request, user, allow_override=local_override)
            proof = await require_repository_access(
                request,
                user,
                payload.repo,
                admin_override=local_override,
                expected_repository_id=payload.repository_id,
            )
        try:
            return await fetch_plugin_submission_metadata_preview(
                proof["repo"],
                settings,
                user,
                store=request.app.state.store,
                strict=bool(payload.strict),
                app=request.app,
            )
        except GithubMetadataError as exc:
            raise error(exc.status_code, exc.message) from exc

    @app.post(
        "/v1/plugins/submissions",
        status_code=201,
        tags=["submissions"],
        summary="提交新插件",
        description="验证 GitHub 仓库归属后提交。默认不使用 CDN，按站点自动通过设置上架；选择 CDN 后每次新版本均需包审查。",
        responses={
            201: {"description": "提交成功"},
            401: {"description": "未登录"},
            403: {"description": "插件提交已关闭或缺少仓库授权"},
            400: {"description": "参数校验失败"},
        },
    )
    async def submit_plugin(request: Request, payload: PluginSubmission) -> dict[str, Any]:
        user = await require_user(request)
        muted_until = parse_iso_datetime(user.get("muted_until"))
        if muted_until and muted_until > datetime.now(UTC):
            raise error(403, "Muted users cannot submit plugin versions")
        settings = await runtime_settings_for_app(request.app)
        if not settings.market_submissions_enabled:
            raise error(403, "Plugin submissions are closed")
        data = payload.model_dump(exclude={"cdn_whitelist", "owner_user_id"})
        target_owner, delegated_access = await resolve_submission_owner(
            request, user, payload.owner_user_id
        )
        cdn_whitelist_flag = (
            payload.cdn_whitelist if "cdn_whitelist" in payload.model_fields_set else None
        )
        if cdn_whitelist_flag and (delegated_access or not is_admin(user)):
            raise HTTPException(
                403,
                {"code": "cdn_whitelist_admin_only", "error": "CDN 白名单直发仅限管理员使用"},
            )
        validate_plugin_submission(data, settings)
        artifact_runtime = request.app.state.artifact_runtime
        review_settings = resolve_market_review_settings(settings)
        direct_cdn_release = review_settings.explicit and review_settings.mode == "off"
        auto_publish_git = (review_settings.explicit and review_settings.mode == "off") or (
            not review_settings.explicit and settings.plugin_auto_approve_enabled
        )
        if data["cdn_enabled"]:
            require_review_intake(artifact_runtime)
        explicit_category_submitted = "category" in payload.model_fields_set and bool(
            data.get("category")
        )
        data["category_explicit"] = explicit_category_submitted
        if explicit_category_submitted:
            data["category_source"] = (
                "reviewer" if is_admin(user) and not delegated_access else "user"
            )
        local_admin_override = (
            allow_local_admin_repo_override(
                settings,
                user,
                cdn_enabled_flag=data["cdn_enabled"],
            )
            and not delegated_access
        )
        if delegated_access:
            await require_plugin_submission_gate(
                get_store(request), user, target_owner["id"], allow_override=local_admin_override
            )
            proof = await require_plugin_repository_access(
                request,
                user,
                {"id": "", "owner_user_id": target_owner["id"], "repo": data["repo"]},
                delegated_access,
                expected_repository_id=data.pop("repository_id", ""),
            )
        else:
            await require_submission_oauth_gate(request, user, allow_override=local_admin_override)
            proof = await require_repository_access(
                request,
                user,
                data["repo"],
                admin_override=local_admin_override,
                expected_repository_id=data.pop("repository_id", ""),
            )
        data["repo"] = proof["repo"]
        data["repo_provider"] = str(
            proof.get("provider") or parse_repository_ref(proof["repo"]).provider
        )
        data["repo_external_id"] = str(proof.get("repo_external_id") or proof.get("id") or "")
        data["normalized_repo"] = str(
            proof.get("normalized_repo") or parse_repository_ref(proof["repo"]).normalized_repo
        )
        existing = await call_store(
            request, "get_owned_plugin_by_name", target_owner["id"], data["name"]
        )
        if existing:
            existing_access = await resolve_plugin_management_access(
                get_store(request), user, existing
            )
            if existing_access.role == "none":
                raise error(403, "Plugin is already owned by another user")
            current_proof = await require_plugin_repository_access(
                request,
                user,
                existing,
                existing_access,
                admin_override=local_admin_override,
            )
            if not local_admin_override and current_proof.get("id") != proof.get("id"):
                raise error(409, "插件已关联其他仓库，请先在个人设置中更新仓库")
            user["_repository_authorization"] = proof
        fetched_metadata = await safe_fetch_plugin_github_metadata(
            data["repo"],
            settings,
            user,
            store=request.app.state.store,
            app=request.app,
            capture_source=data["cdn_enabled"],
            resolve_version_timestamp=True,
            require_metadata_response=(not data["cdn_enabled"] or direct_cdn_release),
        )
        has_root_main_py = fetched_metadata.pop("_has_root_main_py", None)
        if (
            not data["cdn_enabled"] or direct_cdn_release
        ) and settings.github_metadata_sync_enabled:
            try:
                _require_root_main_py(has_root_main_py)
            except GithubMetadataError as exc:
                raise error(exc.status_code, exc.message) from exc
        if explicit_category_submitted:
            fetched_metadata.pop("category", None)
        elif existing and has_market_category_override(existing):
            fetched_metadata.pop("category", None)
            data["category"] = existing["category"]
            data["category_source"] = existing.get("category_source", "user")
            data["category_explicit"] = existing.get("category_explicit", True)
        elif "category" in fetched_metadata:
            fetched_metadata["category_source"] = "user"
            fetched_metadata["category_explicit"] = False
        data.update(fetched_metadata)
        source_target = data.pop("_review_source", None)
        if data["cdn_enabled"]:
            if not artifact_runtime.available or artifact_runtime.service is None:
                raise HTTPException(
                    503,
                    {
                        "code": "cdn_unavailable",
                        "error": "CDN 审查服务暂不可用，请稍后再试或取消 CDN",
                    },
                )
            plugin = await call_store(request, "register_plugin", target_owner, data)
            if existing:
                metadata = {
                    key: value
                    for key, value in data.items()
                    if key not in {"cdn_enabled", "cdn_whitelist"}
                }
                metadata["repo_version"] = data.get("version") or plugin.get("repo_version") or ""
                plugin = await call_store(request, "update_plugin_metadata", plugin["id"], metadata)
                invalidate_seo_caches(request.app)
            plugin = await CdnSubscriptions(request.app.state.store).configure(
                plugin["id"],
                enabled=True,
                actor=user,
                authorization=proof,
                source_target=source_target,
                observed_version=str(data.get("version") or ""),
                whitelist=cdn_whitelist_flag,
                queue_review=True,
            )
            queued = await CdnSubscriptions(request.app.state.store).get(plugin["id"])
            if direct_cdn_release:
                return {
                    **plugin,
                    "cdn_review_pending": False,
                    "cdn_release_queued": bool(queued and queued.get("state") == "queued"),
                }
            assert queued is not None
            return {**plugin, "cdn_review_pending": queued["state"] != "submitted"}
        plugin = await call_store(
            request, "submit_plugin", target_owner, data, submitted_by=user["id"]
        )
        plugin = await CdnSubscriptions(request.app.state.store).configure(
            plugin["id"],
            enabled=False,
            actor=user,
            whitelist=False,
        )
        if auto_publish_git:
            listed = await call_store(
                request, "update_plugin_status", plugin["id"], "listed", user["id"]
            )
            invalidate_seo_caches(request.app)
            if listed:
                await notify_plugin_review(request, listed, user, auto_approved=True)
            return listed or plugin
        await notify_pending_plugin_review(request, plugin, user)
        return plugin

    @app.patch("/v1/plugins/{plugin_id}/cdn", tags=["submissions"], summary="设置插件 CDN")
    async def update_plugin_cdn(
        request: Request, plugin_id: str, payload: PluginCdnPayload
    ) -> dict[str, Any]:
        user = await require_user(request)
        plugin = await get_plugin_or_404(request, plugin_id)
        store = get_store(request)
        is_owner = plugin.get("owner_user_id") == user.get("id")
        access = await resolve_plugin_management_access(store, user, plugin)
        if not (is_core_admin(user) or is_owner):
            grant = await call_store(
                request,
                "find_active_plugin_management_grant",
                user["id"],
                owner_user_id=plugin["owner_user_id"],
                plugin_id=plugin["id"],
            )
            if not grant:
                raise error(403, "Forbidden")
            access = PluginManagementAccess("collaborator", grant)
        if plugin.get("hosting_mode") == "zip":
            if not payload.enabled:
                raise HTTPException(
                    409,
                    {"code": "zip_plugin_cdn_required", "message": "纯 ZIP 插件必须保持 CDN 开启"},
                )
            if payload.whitelist is True:
                raise HTTPException(
                    400,
                    {
                        "code": "zip_plugin_whitelist_unsupported",
                        "message": "纯 ZIP 插件不支持白名单直发",
                    },
                )
            return plugin
        subscriptions = CdnSubscriptions(store)
        existing_sub = await subscriptions.get(plugin_id)
        whitelist_unchanged = payload.whitelist is None or bool(payload.whitelist) == cdn_whitelist(
            plugin
        )
        if cdn_enabled(plugin) == payload.enabled and existing_sub and whitelist_unchanged:
            return plugin
        if payload.enabled:
            require_review_intake(request.app.state.artifact_runtime)
        if payload.whitelist is True:
            if access.role == "collaborator" or not is_admin(user):
                raise HTTPException(
                    403,
                    {"code": "cdn_whitelist_admin_only", "error": "CDN 白名单直发仅限管理员使用"},
                )
            owner_id = str(plugin.get("owner_user_id") or "")
            owner = await call_store(request, "get_user_by_id", owner_id) if owner_id else None
            if not owner or not is_admin(owner):
                raise HTTPException(
                    403,
                    {
                        "code": "cdn_whitelist_admin_owner_required",
                        "error": "CDN 白名单直发仅支持管理员本人名下的插件",
                    },
                )
        proof = None
        if payload.enabled and (not cdn_enabled(plugin) or not existing_sub):
            await require_plugin_submission_gate(
                store, user, plugin["owner_user_id"], allow_override=is_core_admin(user)
            )
            runtime = request.app.state.artifact_runtime
            if not runtime.available or runtime.service is None:
                raise HTTPException(
                    503, {"code": "cdn_unavailable", "error": "CDN 审查服务暂不可用"}
                )
            proof = await require_plugin_repository_access(request, user, plugin, access)
        configured = await subscriptions.configure(
            plugin_id,
            enabled=payload.enabled,
            actor=user,
            authorization=proof,
            whitelist=payload.whitelist,
        )
        if proof:
            await refresh_plugin_github_metadata_for_plugin(request.app, configured, user)
            return await get_plugin_or_404(request, plugin_id)
        return configured

    @app.get(
        "/v1/plugins/by-author/{username}/{name}",
        tags=["plugins"],
        summary="按用户名和插件名获取详情",
    )
    async def plugin_detail_by_author(request: Request, username: str, name: str) -> dict[str, Any]:
        plugin = await call_store(request, "get_plugin_by_author", username, name)
        if plugin:
            plugin = (await enrich_plugins_with_artifacts(request, [plugin]))[0]
        if not plugin or plugin.get("status") != "listed":
            raise error(404, "Plugin not found")
        return await plugin_with_interaction_state(request, plugin, await current_user(request))

    @app.get(
        "/v1/plugins/{plugin_id}",
        tags=["plugins"],
        summary="获取插件详情",
        description="返回指定插件的详细信息，包括描述、作者、版本、交互状态等。无需登录。",
        responses={200: {"description": "插件详情"}, 404: {"description": "插件不存在"}},
    )
    async def plugin_detail(request: Request, plugin_id: str) -> dict[str, Any]:
        plugin = await get_plugin_or_404(request, plugin_id)
        plugin = (await enrich_plugins_with_artifacts(request, [plugin]))[0]
        user = await current_user(request)
        return await plugin_with_interaction_state(request, plugin, user)

    @app.get(
        "/v1/plugins/{plugin_id}/readme",
        tags=["plugins"],
        summary="获取插件 README",
        description="读取 Git 仓库文档或已发布的 ZIP 根目录 README。未上架的 ZIP 文档仅供管理者读取。",
        responses={
            200: {"description": "README 内容"},
            304: {"description": "ZIP README 内容未变更"},
            400: {"description": "仓库路径无效"},
            404: {"description": "插件或 README 不存在"},
        },
    )
    async def plugin_readme(
        request: Request,
        response: Response,
        plugin_id: str,
        path: str = "",
    ) -> Any:
        plugin = await get_plugin_or_404(request, plugin_id)
        return await plugin_readme_response(request, plugin, path, refresh=False, response=response)

    @app.post(
        "/v1/plugins/{plugin_id}/readme/refresh",
        response_model=None,
        tags=["plugins"],
        summary="刷新插件 README 缓存",
        description="绕过服务端缓存重新获取插件 README/仓库内 Markdown 文件。无需登录。",
        responses={
            200: {"description": "README 内容"},
            400: {"description": "仓库路径无效"},
            404: {"description": "插件或 README 不存在"},
        },
    )
    async def refresh_plugin_readme(
        request: Request,
        plugin_id: str,
        path: str = "",
    ) -> dict[str, Any] | Response:
        plugin = await get_plugin_or_404(request, plugin_id)
        if plugin.get("hosting_mode") == "zip":
            raise HTTPException(
                400,
                {
                    "code": "zip_plugin_git_unsupported",
                    "message": "纯 ZIP 插件不支持刷新 Git README",
                },
            )
        return await plugin_readme_response(request, plugin, path, refresh=True)

    @app.get(
        "/v1/plugins/{plugin_id}/changelog",
        tags=["plugins"],
        summary="获取插件更新日志",
        description="获取插件仓库的 CHANGELOG 文档，若不存在则回退至上游 Releases 说明。无需登录。",
        responses={
            200: {"description": "更新日志内容"},
            404: {"description": "插件不存在"},
        },
    )
    async def plugin_changelog(request: Request, plugin_id: str) -> dict[str, Any]:
        plugin = await get_plugin_or_404(request, plugin_id)
        return await plugin_changelog_response(request, plugin, refresh=False)

    @app.post(
        "/v1/plugins/{plugin_id}/changelog/refresh",
        tags=["plugins"],
        summary="刷新插件更新日志缓存",
        description="绕过服务端缓存重新获取插件更新日志。无需登录。",
        responses={
            200: {"description": "更新日志内容"},
            404: {"description": "插件不存在"},
        },
    )
    async def refresh_plugin_changelog(request: Request, plugin_id: str) -> dict[str, Any]:
        plugin = await get_plugin_or_404(request, plugin_id)
        return await plugin_changelog_response(request, plugin, refresh=True)

    @app.get(
        "/v1/plugins/{plugin_id}/versions",
        tags=["plugins"],
        summary="获取插件版本与兼容信息",
        description="返回插件当前版本、兼容信息、已发布 CDN 版本与上游 Releases 列表。无需登录。",
        responses={
            200: {"description": "插件版本列表"},
            404: {"description": "插件不存在"},
        },
    )
    async def plugin_versions(request: Request, plugin_id: str) -> dict[str, Any]:
        plugin = await get_plugin_or_404(request, plugin_id)
        return await plugin_versions_response(request, plugin, refresh=False)

    @app.post(
        "/v1/plugins/{plugin_id}/versions/refresh",
        tags=["plugins"],
        summary="刷新插件版本缓存",
        description="绕过服务端缓存重新获取插件版本与上游 Releases 列表。无需登录。",
        responses={
            200: {"description": "插件版本列表"},
            404: {"description": "插件不存在"},
        },
    )
    async def refresh_plugin_versions(request: Request, plugin_id: str) -> dict[str, Any]:
        plugin = await get_plugin_or_404(request, plugin_id)
        return await plugin_versions_response(request, plugin, refresh=True)

    @app.patch(
        "/v1/plugins/{plugin_id}",
        tags=["submissions"],
        summary="更新插件信息",
        description="更新插件信息。仅插件作者或管理员可操作。",
        responses={
            200: {"description": "更新成功"},
            401: {"description": "未登录"},
            403: {"description": "无权编辑此插件"},
            404: {"description": "插件不存在"},
        },
    )
    async def update_plugin(
        request: Request, plugin_id: str, payload: PluginPatch
    ) -> dict[str, Any]:
        user = await require_user(request)
        plugin = await get_plugin_or_404(request, plugin_id)
        store = get_store(request)
        access = await resolve_plugin_management_access(store, user, plugin)
        is_zip_plugin = plugin.get("hosting_mode") == "zip"
        if is_zip_plugin and "repo" in payload.model_fields_set:
            raise HTTPException(
                400,
                {"code": "zip_plugin_git_unsupported", "message": "纯 ZIP 插件不支持 Git 仓库操作"},
            )
        if access.role == "none":
            raise error(403, "Forbidden")
        patch = payload.model_dump(exclude_unset=True)
        if access.role == "collaborator" and "repo" in patch:
            raise HTTPException(
                403,
                {
                    "code": "collaborator_repo_change_forbidden",
                    "error": "协作者无权修改插件仓库地址",
                },
            )
        category_in_patch = "category" in patch
        requested_category = patch.get("category")
        if "repo" in patch:
            await require_submission_oauth_gate(request, user, allow_override=is_admin(user))

        if not is_zip_plugin and access.role != "collaborator":
            await require_repository_access(request, user, plugin["repo"], admin_override=True)
        if is_zip_plugin:
            for field in ("name", "author"):
                value = patch.get(field)
                if value and str(value) != str(plugin.get(field) or ""):
                    raise HTTPException(
                        400,
                        {
                            "code": "zip_plugin_identity_immutable",
                            "message": f"纯 ZIP 插件的 {field} 不能修改",
                        },
                    )
        if "name" in patch:
            validate_plugin_name(patch["name"])
        if "author" in patch:
            patch["author"] = validate_plugin_author(patch["author"])
        if "repo" in patch:
            validate_git_repo(patch["repo"])
            proof = await require_repository_access(
                request, user, patch["repo"], admin_override=True
            )
            patch["repo"] = proof["repo"]
            patch["repo_provider"] = str(
                proof.get("provider") or parse_repository_ref(proof["repo"]).provider
            )
            patch["repo_external_id"] = str(proof.get("repo_external_id") or proof.get("id") or "")
            patch["normalized_repo"] = str(
                proof.get("normalized_repo") or parse_repository_ref(proof["repo"]).normalized_repo
            )
            repo_changed = (
                patch["normalized_repo"].lower() != str(plugin.get("normalized_repo") or "").lower()
            )
            fetched_metadata = await safe_fetch_plugin_github_metadata(
                patch["repo"],
                await runtime_settings_for_app(request.app),
                user,
                store=request.app.state.store,
                app=request.app,
                previous_version="" if repo_changed else str(plugin.get("repo_version") or ""),
                calibrated_version=(
                    ""
                    if repo_changed
                    else str(plugin.get("version_updated_at_calibrated_version") or "")
                ),
                resolve_version_timestamp=repo_changed,
            )
            fetched_metadata.pop("_has_root_main_py", None)
            if category_in_patch or has_market_category_override(plugin):
                fetched_metadata.pop("category", None)
            elif "category" in fetched_metadata:
                fetched_metadata["category_source"] = "user"
                fetched_metadata["category_explicit"] = False
            patch.update(fetched_metadata)
        if "tags" in payload.model_fields_set:
            validate_plugin_tag_count(
                payload.tags or [],
                await runtime_settings_for_app(request.app),
            )
        if category_in_patch:
            normalized_category = validate_plugin_category(requested_category or "")
            if not normalized_category:
                raise error(400, "Plugin category is invalid")
            patch["category"] = normalized_category
            patch["category_source"] = "reviewer" if is_admin(user) else "user"
            patch["category_explicit"] = True
        updated = await call_store(
            request,
            "update_plugin_metadata",
            plugin_id,
            {
                **patch,
                "owner_user_id": plugin["owner_user_id"],
                "owner_github_login": plugin["owner_github_login"],
                "owner_username": plugin.get("owner_username")
                or plugin.get("owner_github_login")
                or "",
            },
        )
        invalidate_seo_caches(request.app)
        return updated or {}

    @app.post(
        "/v1/plugins/{plugin_id}/request-list",
        tags=["submissions"],
        summary="申请上架",
        description="插件作者申请将插件上架。如果插件已上架则直接返回。",
        responses={
            200: {"description": "已申请上架或已上架"},
            401: {"description": "未登录"},
            403: {"description": "无权操作"},
            404: {"description": "插件不存在"},
        },
    )
    async def request_plugin_list(request: Request, plugin_id: str) -> dict[str, Any]:
        user = await require_user(request)
        plugin = await get_plugin_or_404(request, plugin_id)
        store = get_store(request)
        access = await resolve_plugin_management_access(store, user, plugin)
        if access.role == "none":
            raise error(403, "Forbidden")
        if plugin.get("hosting_mode") != "zip":
            await require_plugin_submission_gate(
                store, user, plugin["owner_user_id"], allow_override=is_admin(user)
            )
            await require_plugin_repository_access(
                request, user, plugin, access, admin_override=True
            )
        if plugin.get("status") == "listed":
            return plugin
        updated = await call_store(request, "request_plugin_listing", plugin_id, user["id"])
        if not updated:
            raise error(404, "Plugin not found")
        return updated

    @app.post(
        "/v1/plugins/{plugin_id}/unlist",
        tags=["submissions"],
        summary="作者下架插件",
        description="插件作者下架自己的插件。可附下架原因，无需有效 OAuth 会话。",
        responses={
            200: {"description": "下架成功"},
            401: {"description": "未登录"},
            403: {"description": "无权操作"},
            404: {"description": "插件不存在"},
        },
    )
    async def unlist_own_plugin(
        request: Request,
        plugin_id: str,
        payload: PluginUnlistPayload | None = None,
    ) -> dict[str, Any]:
        user = await require_user(request)
        plugin = await get_plugin_or_404(request, plugin_id)
        access = await resolve_plugin_management_access(get_store(request), user, plugin)
        if access.role == "none":
            raise error(403, "Forbidden")
        default_reason = "协作者主动下架" if access.role == "collaborator" else "作者主动下架"
        reason = (payload.reason if payload else "").strip() or default_reason
        updated = await unlist_plugin_with_artifacts(request, plugin_id, user["id"], reason)
        if not updated:
            raise error(404, "Plugin not found")
        invalidate_seo_caches(request.app)
        return updated

    @app.post(
        "/v1/plugins/{plugin_id}/refresh-github",
        tags=["submissions"],
        summary="刷新插件 GitHub 元数据",
        description="手动触发刷新插件的 GitHub 元数据（stars、描述、README 等）。",
        responses={
            200: {"description": "刷新成功"},
            401: {"description": "未登录"},
            403: {"description": "无权操作"},
        },
    )
    async def refresh_own_plugin_github_metadata(
        request: Request,
        plugin_id: str,
        payload: PluginGithubRefreshPayload | None = None,
    ) -> dict[str, Any]:
        user = await require_user(request)
        plugin = await get_plugin_or_404(request, plugin_id)
        access = await resolve_plugin_management_access(get_store(request), user, plugin)
        if plugin.get("hosting_mode") == "zip":
            raise HTTPException(
                400,
                {
                    "code": "zip_plugin_git_unsupported",
                    "message": "纯 ZIP 插件不支持 Git 元数据刷新",
                },
            )
        if access.role == "none":
            raise error(403, "Forbidden")
        await require_plugin_repository_access(request, user, plugin, access, admin_override=True)
        if plugin.get("cdn_enabled") is True:
            require_review_intake(request.app.state.artifact_runtime)
        refresh_payload = payload or PluginGithubRefreshPayload()
        updated = await refresh_plugin_github_metadata(
            request,
            plugin_id,
            user,
            token=refresh_payload.github_token,
            save_token=refresh_payload.save_token,
            refresh_interval_seconds=refresh_payload.refresh_interval_seconds,
            raise_errors=True,
        )
        return updated or plugin

    @app.post(
        "/v1/plugins/{plugin_id}/view",
        status_code=204,
        include_in_schema=False,
    )
    async def record_plugin_view_beacon(request: Request, plugin_id: str) -> Response:
        if not is_automated_view_request(request):
            user = await current_user(request)
            user_id = str(user.get("id") or "") if user else ""
            subject = user_id or extract_client_ip(request)
            if await within_plugin_view_rate_limit(request, subject):
                today = datetime.now(UTC).date()
                salt = (
                    request.app.state.settings.oauth_credential_key
                    or request.app.state.settings.github_client_secret
                    or ""
                )
                visitor_hash = build_plugin_view_visitor_hash(
                    request,
                    view_date=today,
                    user_id=user_id or None,
                    salt=salt,
                )
                method = getattr(request.app.state.store, "record_plugin_view", None)
                if callable(method):
                    await resolve_optional_awaitable(
                        method(plugin_id, visitor_hash, view_date=today)
                    )
        return Response(status_code=204)

    @app.post(
        "/v1/plugins/{plugin_id}/like",
        tags=["comments"],
        summary="点赞插件",
        description="为指定插件点赞。需要登录。",
        responses={
            200: {"description": "点赞成功"},
            401: {"description": "未登录"},
            403: {"description": "点赞功能已关闭"},
            404: {"description": "插件不存在"},
        },
    )
    async def like_plugin(request: Request, plugin_id: str) -> dict[str, Any]:
        if not (await runtime_settings_for_app(request.app)).market_likes_enabled:
            raise error(403, "Plugin likes are closed")
        user = await require_user(request)
        original_plugin = await get_plugin_or_404(request, plugin_id)
        original_likes = int(original_plugin.get("likes") or 0)
        plugin = await call_store(request, "like_plugin", plugin_id, user["id"])
        if plugin and int(plugin.get("likes") or 0) > original_likes:
            await notify_plugin_like(request, original_plugin, user)
        return await plugin_with_interaction_state(request, plugin, user)

    @app.post(
        "/v1/plugins/{plugin_id}/unlike",
        tags=["comments"],
        summary="取消点赞插件",
        description="取消对指定插件的点赞。需要登录。",
        responses={
            200: {"description": "取消成功"},
            401: {"description": "未登录"},
            403: {"description": "点赞功能已关闭"},
        },
    )
    async def unlike_plugin(request: Request, plugin_id: str) -> dict[str, Any]:
        if not (await runtime_settings_for_app(request.app)).market_likes_enabled:
            raise error(403, "Plugin likes are closed")
        user = await require_user(request)
        await get_plugin_or_404(request, plugin_id)
        plugin = await call_store(request, "unlike_plugin", plugin_id, user["id"])
        return await plugin_with_interaction_state(request, plugin, user)

    @app.post(
        "/v1/plugins/{plugin_id}/comments",
        status_code=201,
        tags=["comments"],
        summary="发表评论",
        description="在指定插件下发表评论，支持回复（传 parent_id）。被禁言用户无法评论。",
        responses={
            201: {"description": "评论成功"},
            401: {"description": "未登录"},
            403: {"description": "评论功能已关闭或用户被禁言"},
            400: {"description": "评论内容为空或父评论无效"},
        },
    )
    async def add_comment(
        request: Request, plugin_id: str, payload: CommentCreate
    ) -> dict[str, Any]:
        if not (await runtime_settings_for_app(request.app)).market_comments_enabled:
            raise error(403, "Plugin comments are closed")
        user = await require_user(request)
        plugin = await get_plugin_or_404(request, plugin_id)
        if not payload.body:
            raise error(400, "Comment body is required")
        parent_comment = None
        if payload.parent_id:
            parent_comment = await call_store(request, "get_comment", payload.parent_id)
            if (
                not parent_comment
                or parent_comment.get("deleted")
                or parent_comment.get("plugin_id") != plugin_id
            ):
                raise error(400, "Parent comment is invalid")
        muted_until = parse_iso_datetime(user.get("muted_until"))
        if muted_until and muted_until > datetime.now(UTC):
            raise error(403, "User is muted")
        comment = await call_store(
            request, "add_comment", plugin_id, user["id"], payload.body, payload.parent_id
        )
        if parent_comment:
            await notify_comment_reply(request, plugin, parent_comment, comment, user)
        else:
            await notify_plugin_comment(request, plugin, comment, user)
        return comment

    @app.post(
        "/v1/comments/{comment_id}/like",
        tags=["comments"],
        summary="点赞评论",
        description="为指定评论点赞。需要登录。",
        responses={
            200: {"description": "点赞成功"},
            401: {"description": "未登录"},
            403: {"description": "点赞功能已关闭"},
            404: {"description": "评论不存在"},
        },
    )
    async def like_comment(request: Request, comment_id: str) -> dict[str, Any]:
        if not (await runtime_settings_for_app(request.app)).market_likes_enabled:
            raise error(403, "Comment likes are closed")
        user = await require_user(request)
        original_comment = await call_store(request, "get_comment", comment_id)
        if not original_comment:
            raise error(404, "Comment not found")
        original_likes = int(original_comment.get("likes") or 0)
        comment = await call_store(request, "like_comment", comment_id, user["id"])
        if not comment:
            raise error(404, "Comment not found")
        if int(comment.get("likes") or 0) > original_likes:
            plugin = await call_store(request, "get_plugin", comment.get("plugin_id"))
            await notify_comment_like(request, plugin, original_comment, user)
        return with_comment_permissions(comment, user, liked=bool(comment.get("liked", True)))

    @app.post(
        "/v1/comments/{comment_id}/unlike",
        tags=["comments"],
        summary="取消点赞评论",
        description="取消对指定评论的点赞。需要登录。",
        responses={
            200: {"description": "取消成功"},
            401: {"description": "未登录"},
            403: {"description": "点赞功能已关闭"},
            404: {"description": "评论不存在"},
        },
    )
    async def unlike_comment(request: Request, comment_id: str) -> dict[str, Any]:
        if not (await runtime_settings_for_app(request.app)).market_likes_enabled:
            raise error(403, "Comment likes are closed")
        user = await require_user(request)
        comment = await call_store(request, "unlike_comment", comment_id, user["id"])
        if not comment:
            raise error(404, "Comment not found")
        return with_comment_permissions(comment, user, liked=bool(comment.get("liked", False)))

    @app.delete(
        "/v1/comments/{comment_id}",
        tags=["comments"],
        summary="删除评论",
        description="删除指定评论。仅评论作者或管理员可操作。",
        responses={
            200: {"description": "删除成功"},
            401: {"description": "未登录"},
            403: {"description": "无权删除"},
            404: {"description": "评论不存在"},
        },
    )
    async def delete_own_comment(request: Request, comment_id: str) -> dict[str, Any]:
        user = await require_user(request)
        return await delete_comment_by_user(request, comment_id, user)

    @app.post(
        "/v1/plugins/{plugin_id}/reindex",
        tags=["submissions"],
        summary="重新索引插件",
        description="触发重新索引插件搜索数据。仅插件作者或管理员可操作。",
        responses={
            200: {"description": "索引完成"},
            401: {"description": "未登录"},
            403: {"description": "无权操作"},
        },
    )
    async def reindex_plugin(request: Request, plugin_id: str) -> dict[str, bool]:
        user = await require_user(request)
        plugin = await get_plugin_or_404(request, plugin_id)
        if not await can_manage_plugin_submission_async(get_store(request), user, plugin):
            raise error(403, "Forbidden")
        return {"ok": True}

    @app.get(
        "/v1/admin/users",
        tags=["admin"],
        summary="获取所有用户",
        description="返回所有用户的管理视图信息（含五级分层与邮箱验证状态）。仅管理员可用。",
        responses={401: {"description": "未登录"}, 403: {"description": "需要管理员权限"}},
    )
    async def admin_users(request: Request) -> dict[str, list[dict[str, Any]]]:
        await require_admin(request)
        users = await call_store(request, "list_users")
        return {"items": [await enrich_admin_user(request, user) for user in users]}

    @app.get(
        "/v1/admin/plugins",
        tags=["admin"],
        summary="获取所有插件",
        description="返回所有插件（含未上架）。仅管理员可用。",
        responses={401: {"description": "未登录"}, 403: {"description": "需要管理员权限"}},
    )
    async def admin_plugins(request: Request) -> dict[str, list[dict[str, Any]]]:
        await require_admin(request)
        return {"items": await call_store(request, "list_plugins")}

    @app.get(
        "/v1/admin/summary",
        tags=["admin"],
        summary="获取后台统计摘要",
        description="返回后台统计数据，包括用户数、插件数、评论数等。仅管理员可用。",
        responses={401: {"description": "未登录"}, 403: {"description": "需要管理员权限"}},
    )
    async def admin_summary(request: Request) -> dict[str, Any]:
        user = await require_admin(request)
        summary = await call_store(request, "summary")
        return {**summary, "role": user["role"]}

    @app.post(
        "/v1/admin/plugins/{plugin_id}/list",
        tags=["admin"],
        summary="审核上架插件",
        description="将指定插件的状态改为已上架。会通知插件作者。仅管理员可用。",
        responses={
            200: {"description": "上架成功"},
            401: {"description": "未登录"},
            403: {"description": "需要管理员权限"},
            404: {"description": "插件不存在"},
        },
    )
    async def list_plugin(
        request: Request,
        plugin_id: str,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        user = await require_user(request)
        if not can_moderate_plugins(user):
            raise error(403, "Forbidden")
        plugin = await get_plugin_or_404(request, plugin_id)
        previous_status = plugin.get("status")
        updated = await call_store(request, "update_plugin_status", plugin_id, "listed", user["id"])
        if not updated:
            raise error(404, "Plugin not found")
        invalidate_seo_caches(request.app)
        queue_plugin_github_metadata_refresh(background_tasks, request.app, updated, user)
        if previous_status != "listed" and updated.get("owner_user_id"):
            await notify_plugin_review(request, updated, user)
        return updated

    @app.post(
        "/v1/admin/plugins/{plugin_id}/refresh-github",
        status_code=202,
        tags=["admin"],
        summary="管理员刷新 GitHub 元数据",
        description="管理员触发刷新指定插件的 GitHub 元数据。异步执行。",
        responses={
            202: {"description": "已接受，异步处理中"},
            401: {"description": "未登录"},
            403: {"description": "需要管理员权限"},
        },
    )
    async def refresh_admin_plugin_github_metadata(
        request: Request,
        plugin_id: str,
        background_tasks: BackgroundTasks,
        payload: PluginGithubRefreshPayload | None = None,
    ) -> dict[str, Any]:
        user = await require_user(request)
        if not can_moderate_plugins(user):
            raise error(403, "Forbidden")
        plugin = await get_plugin_or_404(request, plugin_id)
        if plugin.get("hosting_mode") == "zip":
            raise error(400, "zip_plugin_git_unsupported")
        if plugin.get("cdn_enabled") is True:
            require_review_intake(request.app.state.artifact_runtime)
        refresh_payload = payload or PluginGithubRefreshPayload()
        user = await update_user_github_sync_preferences(
            request,
            user,
            refresh_payload.github_token,
            refresh_payload.save_token,
            refresh_payload.refresh_interval_seconds,
        )
        queue_plugin_github_metadata_refresh(
            background_tasks,
            request.app,
            plugin,
            user,
            token=refresh_payload.github_token,
        )
        return {"accepted": True, "plugin_id": plugin_id}

    @app.post(
        "/v1/admin/plugins/{plugin_id}/unlist",
        tags=["admin"],
        summary="管理员下架插件",
        description="管理员下架指定插件。必须提供下架原因。会通知插件作者。",
        responses={
            200: {"description": "下架成功"},
            401: {"description": "未登录"},
            403: {"description": "需要管理员权限"},
            400: {"description": "缺少下架原因"},
            404: {"description": "插件不存在"},
        },
    )
    async def unlist_plugin(
        request: Request,
        plugin_id: str,
        payload: PluginUnlistPayload,
    ) -> dict[str, Any]:
        user = await require_user(request)
        if not can_moderate_plugins(user):
            raise error(403, "Forbidden")
        if not payload.reason:
            raise error(400, "Unlist reason is required")
        plugin = await get_plugin_or_404(request, plugin_id)
        updated = await unlist_plugin_with_artifacts(request, plugin_id, user["id"], payload.reason)
        if not updated:
            raise error(404, "Plugin not found")
        invalidate_seo_caches(request.app)
        if plugin.get("owner_user_id"):
            await notify_plugin_unlisted(request, updated, user, payload.reason)
        return updated

    @app.delete(
        "/v1/admin/comments/{comment_id}",
        tags=["admin"],
        summary="删除评论（管理员）",
        description="管理员删除任意评论。",
        responses={
            200: {"description": "删除成功"},
            401: {"description": "未登录"},
            403: {"description": "需要管理员权限"},
            404: {"description": "评论不存在"},
        },
    )
    async def delete_comment(request: Request, comment_id: str) -> dict[str, Any]:
        user = await require_user(request)
        if not can_moderate_community(user):
            raise error(403, "Forbidden")
        return await delete_comment_by_user(request, comment_id, user)

    @app.post(
        "/v1/admin/users/{user_id}/mute",
        tags=["admin"],
        summary="禁言用户",
        description="禁言指定用户，可设置禁言到期时间和原因。仅管理员可用。",
        responses={
            200: {"description": "禁言成功"},
            401: {"description": "未登录"},
            403: {"description": "需要管理员权限"},
            404: {"description": "用户不存在"},
        },
    )
    async def mute_user(request: Request, user_id: str, payload: MuteUserPayload) -> dict[str, Any]:
        user = await require_user(request)
        if not can_moderate_community(user):
            raise error(403, "Forbidden")
        muted_until = payload.muted_until or (datetime.now(UTC) + timedelta(days=1)).isoformat()
        muted = await call_store(
            request,
            "mute_user",
            user_id,
            muted_until,
            user["id"],
            payload.reason or "",
        )
        if not muted:
            raise error(404, "User not found")
        return await enrich_admin_user(request, muted)

    @app.post(
        "/v1/admin/users/{user_id}/unmute",
        tags=["admin"],
        summary="解除禁言",
        description="解除指定用户的禁言状态。仅管理员可用。",
        responses={
            200: {"description": "解除成功"},
            401: {"description": "未登录"},
            403: {"description": "需要管理员权限"},
            404: {"description": "用户不存在"},
        },
    )
    async def unmute_user(request: Request, user_id: str) -> dict[str, Any]:
        user = await require_user(request)
        if not can_moderate_community(user):
            raise error(403, "Forbidden")
        unmuted = await call_store(request, "unmute_user", user_id)
        if not unmuted:
            raise error(404, "User not found")
        return await enrich_admin_user(request, unmuted)

    @app.post(
        "/v1/core/users",
        status_code=201,
        tags=["core-admin"],
        summary="创建本地用户",
        description="创建一个新的本地账号（可选绑定邮箱）。仅核心管理员可用。",
        responses={
            201: {"description": "创建成功"},
            401: {"description": "未登录"},
            403: {"description": "需要核心管理员权限"},
            400: {"description": "参数校验失败"},
            409: {"description": "用户名或邮箱已存在"},
        },
    )
    async def create_internal_user(
        request: Request,
        payload: InternalUserCreate,
    ) -> dict[str, Any]:
        user = await require_user(request)
        if not can_manage_admins(user):
            raise error(403, "Forbidden")
        username = payload.username.strip()
        password = payload.password
        email = payload.email.strip()
        role = normalize_role(payload.role)
        if role == Role.CORE_ADMIN:
            raise error(400, "Cannot create core admin from user management")
        if len(username) < 3:
            raise error(400, "Username must be at least 3 characters")
        if "@" in username or "/" in username:
            raise error(400, "Username cannot contain '@' or '/'")
        if len(password) < 8:
            raise error(400, "Password must be at least 8 characters")
        if email and not is_valid_email(email):
            raise error(400, "Invalid email address")
        if await call_store(request, "get_user_by_internal_username", username) or await call_store(
            request, "get_user_by_public_username", username
        ):
            raise error(409, "Username already exists")
        if email and await call_store(request, "get_user_by_email", email):
            raise error(409, "Email already exists")
        created = await call_store(
            request,
            "create_internal_user",
            username,
            hash_password(password),
            role.value,
            email,
        )
        return await enrich_admin_user(request, created)

    @app.delete(
        "/v1/core/users/{user_id}",
        tags=["core-admin"],
        summary="删除用户",
        description="删除指定用户账号。不能删除自己或核心管理员。仅核心管理员可用。",
        responses={
            200: {"description": "删除成功"},
            401: {"description": "未登录"},
            403: {"description": "需要核心管理员权限"},
            400: {"description": "不能删除自己或核心管理员"},
            404: {"description": "用户不存在"},
        },
    )
    async def delete_user(request: Request, user_id: str) -> dict[str, Any]:
        user = await require_user(request)
        if not can_manage_admins(user):
            raise error(403, "Forbidden")
        if user_id == user["id"]:
            raise error(400, "Cannot delete yourself")
        target = await call_store(request, "get_user_by_id", user_id)
        if not target:
            raise error(404, "User not found")
        if normalize_role(target.get("role")) == Role.CORE_ADMIN:
            raise error(400, "Cannot delete core admin")
        deleted = await call_store(request, "delete_user", user_id, user["id"])
        return {"deleted": bool(deleted)}

    @app.post(
        "/v1/core/admins/{user_id}",
        tags=["core-admin"],
        summary="修改管理员角色",
        description="设置或取消用户的管理员角色。不能修改核心管理员角色。仅核心管理员可用。",
        responses={
            200: {"description": "修改成功"},
            401: {"description": "未登录"},
            403: {"description": "需要核心管理员权限"},
            400: {"description": "不能修改核心管理员角色"},
            404: {"description": "用户不存在"},
        },
    )
    async def update_admin(
        request: Request, user_id: str, payload: RoleUpdatePayload
    ) -> dict[str, Any]:
        user = await require_user(request)
        if not can_manage_admins(user):
            raise error(403, "Forbidden")
        target = await call_store(request, "get_user_by_id", user_id)
        if not target:
            raise error(404, "User not found")
        if normalize_role(target.get("role")) == Role.CORE_ADMIN:
            raise error(400, "Cannot change core admin role")
        updated = await call_store(
            request, "update_user_role", user_id, "admin" if payload.role == "admin" else "user"
        )
        return await enrich_admin_user(request, updated) if updated else {}

    @app.post(
        "/v1/core/announcements",
        status_code=201,
        tags=["core-admin"],
        summary="发布公告",
        description="发布一条全站公告。仅核心管理员可用。",
        responses={
            201: {"description": "发布成功"},
            401: {"description": "未登录"},
            403: {"description": "需要核心管理员权限"},
            400: {"description": "标题和内容不能为空"},
        },
    )
    async def create_announcement(request: Request, payload: AnnouncementCreate) -> dict[str, Any]:
        user = await require_user(request)
        if not can_publish_announcement(user):
            raise error(403, "Forbidden")
        if not payload.title or not payload.body:
            raise error(400, "Announcement title and body are required")
        return await call_store(
            request, "publish_announcement", payload.title, payload.body, user["id"]
        )

    @app.patch(
        "/v1/core/announcements/{announcement_id}",
        tags=["core-admin"],
        summary="编辑公告",
        description="更新公告标题或正文。仅核心管理员可用。",
        responses={404: {"description": "公告不存在"}, 403: {"description": "需要核心管理员权限"}},
    )
    async def update_announcement(
        request: Request,
        announcement_id: str,
        payload: AnnouncementUpdate,
    ) -> dict[str, Any]:
        user = await require_user(request)
        if not can_publish_announcement(user):
            raise error(403, "Forbidden")
        if payload.title is None and payload.body is None:
            raise error(400, "至少提供标题或正文")
        if payload.title == "" or payload.body == "":
            raise error(400, "公告标题和正文不能为空")
        try:
            updated = await call_store(
                request,
                "update_announcement",
                announcement_id,
                title=payload.title,
                body=payload.body,
                expected_updated_at=payload.expected_updated_at,
            )
        except AnnouncementConflict as exc:
            raise error(409, "公告已被其他管理员修改，请刷新后重试") from exc
        if updated is None:
            raise error(404, "Announcement not found")
        return updated

    @app.delete(
        "/v1/core/announcements/{announcement_id}",
        tags=["core-admin"],
        summary="删除公告",
        description="删除一条全站公告。仅核心管理员可用。",
        responses={404: {"description": "公告不存在"}, 403: {"description": "需要核心管理员权限"}},
    )
    async def delete_announcement(request: Request, announcement_id: str) -> dict[str, bool]:
        user = await require_user(request)
        if not can_publish_announcement(user):
            raise error(403, "Forbidden")
        deleted = await call_store(request, "delete_announcement", announcement_id)
        if not deleted:
            raise error(404, "Announcement not found")
        return {"deleted": True}

    @app.post(
        "/v1/core/announcements/images",
        status_code=201,
        tags=["core-admin"],
        summary="上传公告图片",
        description="上传 PNG、JPEG、GIF、WebP 或 AVIF 图片，单张不超过 5 MB。仅核心管理员可用。",
        responses={413: {"description": "图片超过 5 MB"}, 415: {"description": "图片格式不支持"}},
    )
    async def upload_announcement_image(
        request: Request,
        image: UploadFile = File(...),
    ) -> dict[str, Any]:
        user = await require_user(request)
        if not can_publish_announcement(user):
            raise error(403, "Forbidden")
        try:
            content = await image.read(MAX_ANNOUNCEMENT_IMAGE_BYTES + 1)
        finally:
            await image.close()
        if len(content) > MAX_ANNOUNCEMENT_IMAGE_BYTES:
            raise error(413, "图片不能超过 5 MB")
        content_type = detect_safe_image_mime(content)
        if content_type is None:
            raise error(415, "仅支持 PNG、JPEG、GIF、WebP 或 AVIF 图片")

        extension = {
            "image/png": "png",
            "image/jpeg": "jpg",
            "image/gif": "gif",
            "image/webp": "webp",
            "image/avif": "avif",
        }[content_type]
        namespace = "announcements"
        digest = hashlib.sha256(content).hexdigest()
        key = f"{digest}.{extension}"
        manager = request.app.state.storage_manager
        await manager.initialize()
        existing = manager.service.find_active_record_by_purpose_and_key(
            purpose=StoragePurpose.AVATAR,
            namespace=namespace,
            key=key,
        )
        if existing is not None:
            return {
                "url": f"/v1/storage/public/{existing.id}",
                "content_type": existing.content_type,
                "size_bytes": existing.size_bytes,
                "sha256": existing.sha256,
            }
        try:
            stored = await manager.service.put_object(
                purpose=StoragePurpose.AVATAR,
                namespace=namespace,
                key=key,
                data=content,
                content_type=content_type,
                expected_sha256=digest,
                owner_type="announcement_image",
                owner_id=str(user["id"]),
                if_absent=True,
            )
        except ObjectStorageError as exc:
            try:
                await manager.service.discard_failed_object(
                    purpose=StoragePurpose.AVATAR,
                    namespace=namespace,
                    key=key,
                )
            except Exception:
                LOGGER.exception("Failed to clean up announcement image %s/%s", namespace, key)
            raise HTTPException(
                status_code=503,
                detail={"code": exc.code, "error": str(exc)},
            ) from exc
        record = manager.service.find_active_record_by_purpose_and_key(
            purpose=StoragePurpose.AVATAR,
            namespace=namespace,
            key=key,
        )
        if record is None:
            raise error(500, "图片存储记录未生成")
        return {
            "url": f"/v1/storage/public/{record.id}",
            "content_type": stored.content_type,
            "size_bytes": stored.size_bytes,
            "sha256": stored.sha256,
        }

    @app.get(
        "/v1/announcements",
        tags=["announcements"],
        summary="获取公告列表",
        description="返回全站公告列表。无需登录。",
    )
    async def announcements(request: Request) -> dict[str, list[dict[str, Any]]]:
        return {"items": await call_store(request, "list_announcements")}

    @app.post(
        "/v1/api-keys",
        status_code=201,
        tags=["admin"],
        summary="签发 API Key",
        description="签发一个新的 API Key。仅管理员可用。",
        responses={
            201: {"description": "签发成功"},
            401: {"description": "未登录"},
            403: {"description": "需要管理员权限"},
        },
    )
    async def issue_api_key(request: Request, payload: ApiKeyCreate) -> dict[str, Any]:
        user = await require_user(request)
        if not is_admin(user):
            raise error(403, "Forbidden")
        return await call_store(request, "issue_api_key", payload.name, user["id"], payload.scopes)

    @app.get(
        "/v1/api-keys",
        tags=["admin"],
        summary="获取 API Key 列表",
        description="返回所有 API Key 列表。需要携带有效的 API Key。",
        responses={
            200: {"description": "获取成功"},
            401: {"description": "API Key 无效"},
            403: {"description": "权限不足"},
        },
    )
    async def api_keys(request: Request) -> dict[str, list[dict[str, Any]]]:
        keys = await all_api_keys(request)
        ok, status, message = await verify_api_key_access(
            get_store(request),
            request.headers.get("authorization"),
            keys,
            "market:read",
        )
        if not ok:
            raise error(status, message)
        return {"items": [public_api_key(key) for key in keys]}

    @app.get("/openapi.json", include_in_schema=False)
    async def custom_openapi(request: Request) -> JSONResponse:
        user = await current_user(request)
        tier = await resolve_account_tier(get_store(request), user)
        role = role_for_openapi(user, tier.value)
        if not hasattr(request.app.state, "_openapi_schema_cache"):
            base = get_openapi(
                title=request.app.title,
                version=request.app.version,
                routes=request.app.routes,
            )
            base["tags"] = request.app.openapi_tags or []
            request.app.state._openapi_schema_cache = base
        base_schema = request.app.state._openapi_schema_cache
        filtered = filter_openapi_by_role(base_schema, role)
        return JSONResponse(filtered)

    @app.get("/llms.txt", include_in_schema=False)
    async def llms_txt(request: Request) -> PlainTextResponse:
        user = await current_user(request)
        tier = await resolve_account_tier(get_store(request), user)
        role = role_for_openapi(user, tier.value)
        return PlainTextResponse(build_llms_txt(role), media_type="text/plain; charset=utf-8")


async def site_seo_context_for_request(request: Request) -> SiteSeoContext:
    settings = get_settings(request)
    try:
        runtime_config = await effective_runtime_config(request)
    except Exception:
        LOGGER.exception(
            "Failed to load persisted runtime site config for %s %s; "
            "falling back to environment settings",
            request.method,
            request.url.path,
        )
        env_settings = getattr(request.app.state, "env_settings", settings)
        return build_site_seo_context(env_settings)
    return build_site_seo_context(settings, runtime_config)


def _require_market_web_index() -> Path:
    index_file = MARKET_WEB_DIST / "index.html"
    if not index_file.is_file():
        raise error(404, "Market web build is missing. Run npm run build:web first.")
    return index_file


def render_market_web_page(
    request: Request,
    ctx: SiteSeoContext,
    page: PageSpec,
    *,
    status_code: int = 200,
) -> Response:
    index_file = _require_market_web_index()
    document = render_html_document(index_file, ctx, page)
    return build_text_response(
        request,
        document,
        media_type="text/html; charset=utf-8",
        status_code=status_code,
        cache_control=HTML_CACHE_CONTROL,
        enable_etag=status_code == 200,
    )


async def _resolve_listed_plugin_for_web(
    request: Request,
    owner_segment: str,
    name_segment: str,
) -> dict[str, Any] | None:
    plugin = await call_store(request, "get_plugin_by_author", owner_segment, name_segment)
    if not plugin:
        alias_user = await call_store(request, "get_user_by_github_login", owner_segment)
        if alias_user and alias_user.get("id"):
            plugin = await call_store(
                request,
                "get_owned_plugin_by_name",
                alias_user["id"],
                name_segment,
            )
    if not plugin:
        listed = await call_store(request, "list_public_plugins")
        target_owner = owner_segment.strip().lower()
        target_name = name_segment.strip().lower()
        plugin = next(
            (
                item
                for item in listed
                if str(item.get("owner_github_login") or "").strip().lower() == target_owner
                and str(item.get("name") or "").strip().lower() == target_name
            ),
            None,
        )
    if not plugin or plugin.get("status") != "listed":
        return None
    return plugin


async def _resolve_author_by_username(request: Request, username: str) -> dict[str, Any] | None:
    author = await call_store(request, "get_user_by_public_username", username)
    if not author:
        author = await call_store(request, "get_user_by_github_login", username)
    if not author:
        internal = await call_store(request, "get_user_by_internal_username", username)
        if (
            internal
            and not str(internal.get("public_username") or "").strip()
            and not str(internal.get("github_login") or "").strip()
        ):
            author = internal
    return author


async def _list_listed_plugins_for_author(
    request: Request,
    author: dict[str, Any] | None,
    canonical_username: str,
) -> list[dict[str, Any]]:
    plugins = list(await call_store(request, "list_author_plugins", canonical_username) or [])
    if not author:
        return plugins
    author_id = str(author.get("id") or "").strip()
    if not author_id:
        return []
    plugins = [
        plugin for plugin in plugins if str(plugin.get("owner_user_id") or "").strip() == author_id
    ]
    github_login = str(author.get("github_login") or "").strip()
    if not github_login or github_login.lower() == canonical_username.lower():
        return plugins
    legacy_plugins = list(await call_store(request, "list_author_plugins", github_login) or [])
    if not legacy_plugins:
        return plugins
    merged: dict[str, dict[str, Any]] = {}
    for plugin in plugins:
        plugin_id = str(plugin.get("id") or "")
        if plugin_id:
            merged[plugin_id] = plugin
    for plugin in legacy_plugins:
        plugin_id = str(plugin.get("id") or "")
        if not plugin_id or plugin_id in merged:
            continue
        plugin_owner_id = str(plugin.get("owner_user_id") or "").strip()
        if plugin_owner_id != author_id:
            continue
        merged[plugin_id] = plugin
    return sorted(
        merged.values(),
        key=lambda item: (
            str(item.get("updated_at") or item.get("created_at") or ""),
            str(item.get("id") or ""),
        ),
        reverse=True,
    )


def register_market_web_routes(app: FastAPI) -> None:
    @app.api_route("/sitemap.xml", methods=["GET", "HEAD"], include_in_schema=False)
    async def dynamic_sitemap(request: Request) -> Response:
        generation = get_sitemap_cache_generation(request.app)
        ctx = await site_seo_context_for_request(request)
        xml = get_cached_sitemap_xml(request.app, ctx.origin)
        if xml is None:
            plugins = await call_store(request, "list_public_plugins")
            xml = build_sitemap_xml(ctx.origin, plugins)
            if get_sitemap_cache_generation(request.app) == generation:
                set_cached_sitemap_xml(
                    request.app,
                    ctx.origin,
                    xml,
                    expected_generation=generation,
                )
        return build_text_response(
            request,
            xml,
            media_type="application/xml; charset=utf-8",
            cache_control=CRAWLER_CACHE_CONTROL,
            enable_etag=True,
        )

    @app.api_route("/robots.txt", methods=["GET", "HEAD"], include_in_schema=False)
    async def dynamic_robots(request: Request) -> Response:
        ctx = await site_seo_context_for_request(request)
        return build_text_response(
            request,
            build_robots_txt(ctx.origin),
            media_type="text/plain; charset=utf-8",
            cache_control=CRAWLER_CACHE_CONTROL,
            enable_etag=True,
        )

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def market_web_index(request: Request) -> Response:
        _require_market_web_index()
        ctx = await site_seo_context_for_request(request)
        plugins = await call_store(request, "list_public_plugins")
        signals = await load_plugin_ranking_signals(request)
        return render_market_web_page(
            request, ctx, build_home_page(ctx, plugins, ranking_signals=signals)
        )

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def market_web_fallback(request: Request, full_path: str) -> Response:
        if is_reserved_api_path(full_path):
            raise error(404, "Not found")

        requested_file = resolve_market_web_file(full_path)
        if requested_file:
            return FileResponse(requested_file)

        _require_market_web_index()
        ctx = await site_seo_context_for_request(request)
        clean = full_path.strip("/")

        if clean == "submit":
            return render_market_web_page(request, ctx, build_submit_page(ctx))

        exact_path = f"/{clean}"
        if exact_path in PRIVATE_ROUTE_TITLES:
            return render_market_web_page(request, ctx, build_private_page(ctx, exact_path))

        if clean == "plugin" or clean.startswith("plugin/"):
            segments = clean.split("/")
            if len(segments) != 3 or not segments[1] or not segments[2]:
                return render_market_web_page(
                    request, ctx, build_not_found_page(ctx), status_code=404
                )
            plugin = await _resolve_listed_plugin_for_web(
                request,
                unquote(segments[1]),
                unquote(segments[2]),
            )
            if not plugin:
                return render_market_web_page(
                    request, ctx, build_not_found_page(ctx), status_code=404
                )
            canonical = plugin_public_path(plugin)
            if not canonical:
                return render_market_web_page(
                    request, ctx, build_not_found_page(ctx), status_code=404
                )
            if f"/{full_path}" != unquote(canonical):
                query = f"?{request.url.query}" if request.url.query else ""
                return RedirectResponse(
                    canonical + query,
                    status_code=301,
                    headers={"Cache-Control": HTML_CACHE_CONTROL},
                )
            return render_market_web_page(request, ctx, build_plugin_detail_page(ctx, plugin))

        if clean == "author" or clean.startswith("author/"):
            segments = clean.split("/")
            if len(segments) != 2 or not segments[1]:
                return render_market_web_page(
                    request, ctx, build_not_found_page(ctx), status_code=404
                )
            username = unquote(segments[1])
            author = await _resolve_author_by_username(request, username)
            canonical_username = canonical_author_username(author, fallback=username)
            plugins = await _list_listed_plugins_for_author(request, author, canonical_username)
            if not author and not plugins:
                return render_market_web_page(
                    request, ctx, build_not_found_page(ctx), status_code=404
                )
            if not author and plugins:
                plugin_owner = plugin_owner_handle(plugins[0])
                if plugin_owner:
                    canonical_username = plugin_owner
            canonical = author_public_path(canonical_username)
            if f"/{full_path}" != unquote(canonical):
                query = f"?{request.url.query}" if request.url.query else ""
                return RedirectResponse(
                    canonical + query,
                    status_code=301,
                    headers={"Cache-Control": HTML_CACHE_CONTROL},
                )
            identities = (
                await list_active_oauth_identities(get_store(request), str(author["id"]))
                if author and author.get("id")
                else []
            )
            oauth_profiles = author_oauth_profiles(identities)
            if not oauth_profiles and not author:
                fallback_login = next(
                    (
                        str(item.get("owner_github_login") or "").strip()
                        for item in plugins
                        if item.get("owner_github_login")
                    ),
                    "",
                )
                if fallback_login:
                    oauth_profiles = [
                        {
                            "provider": GITHUB_PROVIDER,
                            "login": fallback_login,
                            "url": f"https://github.com/{quote(fallback_login, safe='')}",
                        }
                    ]
            author_display = user_display_name(author) if author else canonical_username
            author_bio = str(author.get("bio") or "") if author else ""
            return render_market_web_page(
                request,
                ctx,
                build_author_page(
                    ctx,
                    canonical_username=canonical_username,
                    author_display_name=author_display,
                    author_bio=author_bio,
                    oauth_profiles=oauth_profiles,
                    listed_plugins=plugins,
                ),
            )

        return render_market_web_page(request, ctx, build_not_found_page(ctx), status_code=404)


def resolve_market_web_file(full_path: str) -> Path | None:
    rel = full_path.strip("/")
    if not rel or rel.lower() in {"index.html", "sitemap.xml", "robots.txt"}:
        return None
    dist_dir = MARKET_WEB_DIST.resolve()
    candidate = (dist_dir / rel).resolve()
    try:
        candidate.relative_to(dist_dir)
    except ValueError:
        return None
    if not candidate.is_file() or candidate.name.lower() == "index.html":
        return None
    return candidate


def cache_control_for_path(path: str, content_type: str = "", status_code: int = 200) -> str:
    if status_code >= 400:
        if "text/html" in content_type:
            return "public, max-age=0, must-revalidate"
        return "private, no-store"
    normalized = "/" + path.lstrip("/")
    if normalized.startswith("/assets/"):
        return "public, max-age=31536000, immutable"
    if normalized in {"/plugins.json", "/plugins-md5.json"} or normalized.startswith(
        "/v1/astrbot/"
    ):
        return "public, max-age=300"
    if normalized in {"/sitemap.xml", "/robots.txt", "/llms.txt"}:
        return "public, max-age=3600"
    if normalized in {"/v1/plugins", "/v1/site", "/v1/authors"}:
        return "public, max-age=60"
    if (
        normalized.startswith("/v1/storage/public/")
        or normalized.startswith("/packages/")
        or re.fullmatch(r"/v1/plugins/[^/]+/(?:logo|readme-asset)", normalized)
        or re.fullmatch(r"/v1/authors/[^/]+/avatar", normalized)
    ):
        return "public, max-age=3600"
    if normalized.startswith("/v1/"):
        return "private, no-store"
    if "text/html" in content_type:
        return "public, max-age=0, must-revalidate"
    if normalized.startswith("/font/") or (
        Path(normalized).suffix.lower() in PUBLIC_STATIC_ASSET_EXTENSIONS
    ):
        return "public, max-age=3600"
    return "private, no-store"


def is_reserved_api_path(full_path: str) -> bool:
    path = full_path.strip("/")
    return path in RESERVED_WEB_PATHS or path.startswith(RESERVED_WEB_PREFIXES)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


async def load_system_options(store: Any) -> dict[str, str]:
    method = getattr(store, "list_options", None)
    if not method:
        return {}
    values = await resolve_optional_awaitable(method())
    if not isinstance(values, dict):
        return {}
    return {str(key): str(value) for key, value in values.items() if key in SYSTEM_OPTION_KEYS}


async def runtime_settings_for_app(app: FastAPI) -> Settings:
    settings = app.state.settings
    return settings_with_runtime_config(
        settings,
        await load_system_options(app.state.store),
    )


def settings_with_runtime_config(settings: Settings, runtime_config: dict[str, str]) -> Settings:
    if not runtime_config:
        return settings
    review_settings = resolve_market_review_settings(settings, runtime_config)
    if review_settings.explicit:
        plugin_auto = review_settings.mode == "off"
    else:
        plugin_auto = parse_bool(
            runtime_config.get("PLUGIN_AUTO_APPROVE_ENABLED"),
            settings.plugin_auto_approve_enabled,
        )
    review_mode = (
        review_settings.mode
        if review_settings.explicit or review_settings.mode == "external"
        else settings.market_review_mode
    )
    return settings.with_updates(
        web_url=runtime_config.get("WEB_URL", settings.web_url),
        site_name=runtime_config.get("SITE_NAME", settings.site_name),
        site_icon_url=runtime_config.get("SITE_ICON_URL", settings.site_icon_url),
        site_subtitle=runtime_config.get("SITE_SUBTITLE", settings.site_subtitle),
        site_description=runtime_config.get("SITE_DESCRIPTION", settings.site_description),
        site_contact_email=runtime_config.get(
            "SITE_CONTACT_EMAIL",
            settings.site_contact_email,
        ),
        site_docs_url=runtime_config.get("SITE_DOCS_URL", settings.site_docs_url),
        **github_app_settings_updates(runtime_config),
        github_client_id=runtime_config.get("GITHUB_CLIENT_ID", settings.github_client_id),
        github_client_secret=settings.github_client_secret,
        github_callback_url=runtime_config.get(
            "GITHUB_CALLBACK_URL",
            settings.github_callback_url,
        ),
        github_scope=runtime_config.get("GITHUB_SCOPE", settings.github_scope),
        github_admin_org=runtime_config.get("GITHUB_ADMIN_ORG", settings.github_admin_org),
        github_api_token=runtime_config.get("GITHUB_API_TOKEN", settings.github_api_token),
        github_metadata_sync_enabled=parse_bool(
            runtime_config.get("GITHUB_METADATA_SYNC_ENABLED"),
            settings.github_metadata_sync_enabled,
        ),
        github_metadata_sync_interval_seconds=clamp_sync_interval(
            runtime_config.get(
                "GITHUB_METADATA_SYNC_INTERVAL_SECONDS",
                str(settings.github_metadata_sync_interval_seconds),
            )
        ),
        github_login_enabled=parse_bool(
            runtime_config.get("GITHUB_LOGIN_ENABLED"),
            settings.github_login_enabled,
        ),
        gitlab_login_enabled=parse_bool(
            runtime_config.get("GITLAB_LOGIN_ENABLED"),
            settings.gitlab_login_enabled,
        ),
        gitlab_client_id=runtime_config.get("GITLAB_CLIENT_ID", settings.gitlab_client_id),
        gitlab_client_secret=settings.gitlab_client_secret,
        gitlab_callback_url=runtime_config.get("GITLAB_CALLBACK_URL", settings.gitlab_callback_url),
        gitlab_scope=runtime_config.get("GITLAB_SCOPE", settings.gitlab_scope),
        gitee_login_enabled=parse_bool(
            runtime_config.get("GITEE_LOGIN_ENABLED"),
            settings.gitee_login_enabled,
        ),
        gitee_client_id=runtime_config.get("GITEE_CLIENT_ID", settings.gitee_client_id),
        gitee_client_secret=settings.gitee_client_secret,
        gitee_callback_url=runtime_config.get("GITEE_CALLBACK_URL", settings.gitee_callback_url),
        gitee_scope=runtime_config.get("GITEE_SCOPE", settings.gitee_scope),
        atomgit_login_enabled=parse_bool(
            runtime_config.get("ATOMGIT_LOGIN_ENABLED"),
            settings.atomgit_login_enabled,
        ),
        atomgit_client_id=runtime_config.get("ATOMGIT_CLIENT_ID", settings.atomgit_client_id),
        atomgit_client_secret=settings.atomgit_client_secret,
        atomgit_callback_url=runtime_config.get(
            "ATOMGIT_CALLBACK_URL", settings.atomgit_callback_url
        ),
        atomgit_scope=runtime_config.get("ATOMGIT_SCOPE", settings.atomgit_scope),
        atomgit_api_base_url=runtime_config.get(
            "ATOMGIT_API_BASE_URL", settings.atomgit_api_base_url
        ),
        gitea_login_enabled=parse_bool(
            runtime_config.get("GITEA_LOGIN_ENABLED"),
            settings.gitea_login_enabled,
        ),
        gitea_client_id=runtime_config.get("GITEA_CLIENT_ID", settings.gitea_client_id),
        gitea_client_secret=settings.gitea_client_secret,
        gitea_callback_url=runtime_config.get("GITEA_CALLBACK_URL", settings.gitea_callback_url),
        gitea_scope=runtime_config.get("GITEA_SCOPE", settings.gitea_scope),
        oauth_credential_key=settings.oauth_credential_key,
        public_login_enabled=parse_bool(
            runtime_config.get("PUBLIC_LOGIN_ENABLED"),
            settings.public_login_enabled,
        ),
        email_registration_enabled=parse_bool(
            runtime_config.get("EMAIL_REGISTRATION_ENABLED"),
            settings.email_registration_enabled,
        ),
        email_verification_required=parse_bool(
            runtime_config.get("EMAIL_VERIFICATION_REQUIRED"),
            settings.email_verification_required,
        ),
        login_agreement_enabled=parse_bool(
            runtime_config.get("LOGIN_AGREEMENT_ENABLED"),
            settings.login_agreement_enabled,
        ),
        login_agreement_text=runtime_config.get(
            "LOGIN_AGREEMENT_TEXT",
            settings.login_agreement_text,
        ),
        service_terms_enabled=parse_bool(
            runtime_config.get("SERVICE_TERMS_ENABLED"),
            settings.service_terms_enabled,
        ),
        service_terms_text=runtime_config.get(
            "SERVICE_TERMS_TEXT",
            settings.service_terms_text,
        ),
        market_submissions_enabled=parse_bool(
            runtime_config.get("MARKET_SUBMISSIONS_ENABLED"),
            settings.market_submissions_enabled,
        ),
        market_comments_enabled=parse_bool(
            runtime_config.get("MARKET_COMMENTS_ENABLED"),
            settings.market_comments_enabled,
        ),
        market_likes_enabled=parse_bool(
            runtime_config.get("MARKET_LIKES_ENABLED"),
            settings.market_likes_enabled,
        ),
        market_review_mode=review_mode,
        market_review_mode_explicit=review_settings.explicit,
        market_review_auto_approve_enabled=review_settings.auto_approve_enabled,
        plugin_auto_approve_enabled=plugin_auto,
        max_plugin_tags=plugin_tag_limit(
            runtime_config.get("MAX_PLUGIN_TAGS"), settings.max_plugin_tags
        ),
        email_provider=normalize_email_provider(
            runtime_config.get("EMAIL_PROVIDER", settings.email_provider)
        ),
        smtp_host=runtime_config.get("SMTP_HOST", settings.smtp_host),
        smtp_port=parse_int(runtime_config.get("SMTP_PORT"), settings.smtp_port),
        smtp_username=runtime_config.get("SMTP_USERNAME", settings.smtp_username),
        smtp_password=runtime_config.get("SMTP_PASSWORD", settings.smtp_password),
        smtp_from=runtime_config.get("SMTP_FROM", settings.smtp_from),
        smtp_from_name=sender_name(
            runtime_config.get("SMTP_FROM_NAME", settings.smtp_from_name),
        ),
        smtp_ssl=normalize_smtp_encryption(
            runtime_config.get("SMTP_ENCRYPTION", settings.smtp_encryption)
        )
        == "ssl_tls",
        smtp_encryption=normalize_smtp_encryption(
            runtime_config.get("SMTP_ENCRYPTION", settings.smtp_encryption)
        ),
        smtp_auth_method=normalize_smtp_auth_method(
            runtime_config.get("SMTP_AUTH_METHOD", settings.smtp_auth_method)
        ),
        smtp_validate_certs=parse_bool(
            runtime_config.get("SMTP_VALIDATE_CERTS"),
            settings.smtp_validate_certs,
        ),
        cloudflare_email_account_id=runtime_config.get(
            "CLOUDFLARE_EMAIL_ACCOUNT_ID",
            settings.cloudflare_email_account_id,
        ),
        cloudflare_email_api_token=runtime_config.get(
            "CLOUDFLARE_EMAIL_API_TOKEN",
            settings.cloudflare_email_api_token,
        ),
        cloudflare_email_from=runtime_config.get(
            "CLOUDFLARE_EMAIL_FROM",
            settings.cloudflare_email_from,
        ),
        cloudflare_email_from_name=sender_name(
            runtime_config.get(
                "CLOUDFLARE_EMAIL_FROM_NAME",
                settings.cloudflare_email_from_name,
            ),
        ),
        email_daily_limit=parse_int(
            runtime_config.get("EMAIL_DAILY_LIMIT"),
            settings.email_daily_limit,
        ),
        email_verification_daily_limit_per_user=parse_int(
            runtime_config.get("EMAIL_VERIFICATION_DAILY_LIMIT_PER_USER"),
            settings.email_verification_daily_limit_per_user,
        ),
    )


def get_store(
    request: Request,
) -> InMemoryMarketStore | LocalFileMarketStore | PgRedisMarketStore:
    return request.app.state.store


def allow_local_admin_repo_override(
    settings: Settings,
    user: Mapping[str, Any],
    *,
    cdn_enabled_flag: bool = False,
) -> bool:
    return settings.is_local_storage() and is_admin(user) and not cdn_enabled_flag


async def call_store(request: Request, method_name: str, *args: Any, **kwargs: Any) -> Any:
    method = getattr(get_store(request), method_name)
    result = method(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def unlist_plugin_with_artifacts(
    request: Request, plugin_id: str, by_user_id: str, reason: str
) -> dict[str, Any] | None:
    repository = getattr(request.app.state.artifact_runtime, "repository", None)
    if repository is not None and hasattr(repository, "unlist_plugin"):
        result = repository.unlist_plugin(plugin_id, by_user_id, reason)
        if inspect.isawaitable(result):
            return await result
        return result
    return await call_store(request, "unlist_plugin", plugin_id, by_user_id, reason)


async def effective_runtime_config(request: Request) -> dict[str, str]:
    settings = get_settings(request)
    system_options = await load_system_options(get_store(request))
    return {**settings_config_values(settings), **system_options}


async def save_system_options(request: Request, values: dict[str, str]) -> dict[str, str]:
    return await save_system_options_to_store(get_store(request), values)


async def save_system_options_to_store(store: Any, values: dict[str, str]) -> dict[str, str]:
    system_values = {key: str(value) for key, value in values.items() if key in SYSTEM_OPTION_KEYS}
    method = getattr(store, "upsert_options", None)
    if not method:
        return {}
    return await resolve_optional_awaitable(method(system_values))


async def current_user(request: Request) -> dict[str, Any] | None:
    settings = get_settings(request)
    session_token = request.cookies.get(settings.session_cookie_name)
    if session_token:
        user = await call_store(request, "get_user_by_session", session_token)
        if user:
            return user

    if not settings.enable_dev_auth:
        return None
    dev_login = request.headers.get("x-dev-github-login", "").strip()
    if not dev_login:
        return None
    return await call_store(request, "upsert_github_user", {"login": dev_login, "name": dev_login})


async def require_user(request: Request) -> dict[str, Any]:
    user = await current_user(request)
    if not user:
        raise error(401, "Not authenticated")
    return user


UPLOADED_AVATAR_INTERNAL_FIELDS = frozenset(
    {
        "uploaded_avatar_profile_id",
        "uploaded_avatar_object_id",
        "uploaded_avatar_sha256",
        "uploaded_avatar_updated_at",
    }
)


def effective_avatar_url(user: dict[str, Any]) -> str:
    """Uploaded avatars win over the OAuth provider avatar."""
    return str(user.get("uploaded_avatar_url") or user.get("avatar_url") or "").strip()


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    public_username = str(
        user.get("public_username")
        or user.get("github_login")
        or user.get("internal_username")
        or ""
    ).strip()
    return {
        **{
            key: value
            for key, value in {
                **user,
                "public_username": public_username,
                "bio": str(user.get("bio") or ""),
                "has_github_token": bool(user.get("github_token")),
                "email_verified": bool(user.get("email_verified_at")),
                "has_password": bool(str(user.get("password_hash") or "").strip()),
                "effective_avatar_url": effective_avatar_url(user),
                "avatar_backend": "uploaded" if user.get("uploaded_avatar_url") else "oauth",
            }.items()
            if key
            not in {
                "password_hash",
                "github_token",
                *PRIVATE_USER_FIELDS,
                *UPLOADED_AVATAR_INTERNAL_FIELDS,
            }
        },
    }


def private_user(user: dict[str, Any]) -> dict[str, Any]:
    return {
        **public_user(user),
        "email": user.get("email") or "",
        "email_verified_at": user.get("email_verified_at"),
        "github_email": user.get("github_email") or "",
        "notification_email": user.get("notification_email") or "",
    }


async def enrich_private_user(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    tier_ctx = await user_tier_context(get_store(request), user)
    delegated_all_future = await call_store(
        request,
        "find_active_plugin_management_grant",
        user["id"],
        require_all_future=True,
    )
    has_delegated = bool(delegated_all_future) or await call_store(
        request, "has_any_active_incoming_plugin_grant", user["id"]
    )
    can_submit = (
        tier_ctx["has_oauth_binding"]
        or tier_ctx["has_github_app_installation"]
        or allow_local_admin_repo_override(get_settings(request), user)
        or bool(delegated_all_future)
    )
    return {
        **private_user(user),
        **tier_ctx,
        "can_submit_zip_plugin": can_submit_zip_plugin(user, tier_ctx["account_tier"]),
        "can_submit_plugin": can_submit,
        "has_delegated_plugins": has_delegated,
    }


async def enrich_admin_user(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    tier_ctx = await user_tier_context(get_store(request), user)
    return {
        **public_user(user),
        "email": user.get("email") or "",
        "email_verified_at": user.get("email_verified_at"),
        "account_tier": tier_ctx["account_tier"],
        "is_developer": tier_ctx["is_developer"],
        "has_oauth_binding": tier_ctx["has_oauth_binding"],
        "has_github_app_installation": tier_ctx["has_github_app_installation"],
        "has_active_plugins": tier_ctx["has_active_plugins"],
        "oauth_providers": tier_ctx["oauth_providers"],
    }


async def require_submission_oauth_gate(
    request: Request,
    user: dict[str, Any],
    *,
    allow_override: bool = False,
) -> None:
    if allow_override:
        return
    if await has_submission_authorization(get_store(request), user):
        return
    raise HTTPException(
        403,
        {
            "code": "oauth_binding_required",
            "error": "请先绑定 OAuth 账号或 GitHub App 安装后再提交或上架插件",
        },
    )


async def verify_api_key_access(
    store: Any,
    auth_header: str | None,
    api_keys: list[ApiKey | Mapping[str, Any]],
    scope: str,
) -> tuple[bool, int, str]:
    ok, status, message = require_api_key(auth_header, api_keys, scope)
    if not ok:
        return (ok, status, message)
    if scope != "market:write":
        return (True, 200, "")
    matched = authenticate_api_key(auth_header, api_keys)
    user_id = matched.get("user_id") if isinstance(matched, Mapping) else None
    if not user_id:
        return (True, 200, "")
    owner_lookup = getattr(store, "get_user_by_id", None)
    owner = await resolve_optional_awaitable(owner_lookup(str(user_id))) if owner_lookup else None
    tier = await resolve_account_tier(store, owner)
    has_oauth = await has_bound_oauth_identity(store, owner)
    if not can_issue_write_api_key(tier, has_oauth):
        return (
            False,
            403,
            "API key owner lacks OAuth-backed developer permission for market:write",
        )
    return (True, 200, "")


async def require_admin(request: Request) -> dict[str, Any]:
    user = await require_user(request)
    if not is_admin(user):
        raise error(403, "Forbidden")
    return user


async def require_core_admin(request: Request) -> dict[str, Any]:
    user = await require_user(request)
    if not is_core_admin(user):
        raise error(403, "Only core admin can manage storage")
    return user


async def get_plugin_or_404(request: Request, plugin_id: str) -> dict[str, Any]:
    plugin = await call_store(request, "get_plugin", plugin_id)
    if not plugin:
        raise error(404, "Plugin not found")
    return plugin


async def plugin_readme_response(
    request: Request,
    plugin: dict[str, Any],
    path: str,
    *,
    refresh: bool,
    response: Response | None = None,
) -> dict[str, Any] | Response:
    if plugin.get("hosting_mode") == "zip":
        private_headers = {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        }
        public = plugin.get("status") == "listed"
        if not public:
            access = await resolve_plugin_management_access(
                get_store(request), await current_user(request), plugin
            )
            if access.role == "none":
                raise HTTPException(404, "Plugin not found", headers=private_headers)
        normalized_path = normalize_plugin_readme_path(path)
        readme_name = str(plugin.get("readme_filename") or "readme.md")
        if normalized_path and normalized_path.lower() != readme_name.lower():
            raise HTTPException(404, "Plugin README not found", headers=private_headers)
        content = plugin.get("readme_content")
        if not isinstance(content, str) or not content:
            raise HTTPException(404, "Plugin README not found", headers=private_headers)
        headers = private_headers.copy()
        if public:
            etag = f'"{hashlib.sha256(content.encode()).hexdigest()}"'
            headers.update({"Cache-Control": "public, max-age=3600", "ETag": etag})
            validators = request.headers.get("if-none-match", "").split(",")
            if any(value.strip().removeprefix("W/") in {etag, "*"} for value in validators):
                return Response(status_code=304, headers=headers)
        if response is not None:
            response.headers.update(headers)
        return build_plugin_readme_document(content, source_url="")
    normalized_path = normalize_plugin_readme_path(path)
    cache_key = plugin_readme_cache_key(
        str(plugin.get("id") or ""),
        str(plugin.get("repo") or ""),
        normalized_path,
    )
    if refresh:
        await delete_plugin_readme_cache(request, cache_key)
    else:
        cached = await load_plugin_readme_cache(request, cache_key)
        if cached:
            return cached
    try:
        document = await fetch_plugin_readme_document(request.app, plugin, normalized_path)
    except (GithubMetadataError, httpx.HTTPError, UnicodeError, ValueError) as exc:
        LOGGER.info(
            "Plugin README fetch failed",
            extra={"plugin_id": plugin.get("id"), "path": normalized_path},
        )
        raise error(404, "Plugin README not found") from exc
    if not document or not str(document.get("content") or ""):
        raise error(404, "Plugin README not found")
    await save_plugin_readme_cache(request, cache_key, document)
    return document


def normalize_plugin_readme_path(value: str) -> str:
    path = unquote(str(value or "")).strip().lstrip("/")
    if not path:
        return ""
    if len(path) > 512 or "\\" in path or any(ord(char) < 32 for char in path):
        raise error(400, "Invalid README path")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise error(400, "Invalid README path")
    return "/".join(parts)


def plugin_readme_cache_key(plugin_id: str, repo: str, path: str) -> str:
    digest = hashlib.sha256(f"{plugin_id}\0{repo}\0{path}".encode("utf-8")).hexdigest()
    return f"market:plugin-readme:v1:{digest}"


async def load_plugin_readme_cache(
    request: Request,
    cache_key: str,
) -> dict[str, Any] | None:
    redis_client = getattr(get_store(request), "redis", None)
    if not redis_client:
        return None
    try:
        raw = await redis_client.get(cache_key)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        payload = json.loads(raw) if raw else None
    except (UnicodeError, json.JSONDecodeError, TypeError, OSError, RuntimeError, RedisError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
        return None
    return {**payload, "cached": True}


async def save_plugin_readme_cache(
    request: Request,
    cache_key: str,
    payload: dict[str, Any],
) -> None:
    redis_client = getattr(get_store(request), "redis", None)
    if not redis_client:
        return
    try:
        await redis_client.set(
            cache_key,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            ex=README_CACHE_TTL_SECONDS,
        )
    except (OSError, RuntimeError, TypeError, RedisError):
        return


async def delete_plugin_readme_cache(request: Request, cache_key: str) -> None:
    await delete_store_redis_cache(get_store(request), cache_key)


def plugin_changelog_cache_key(plugin: Mapping[str, Any]) -> str:
    plugin_id = str(plugin.get("id") or "")
    repo = str(plugin.get("repo") or "").strip()
    changelog_url = str(plugin.get("changelog_url") or "").strip()
    digest = hashlib.sha256(f"{plugin_id}\0{repo}\0{changelog_url}".encode("utf-8")).hexdigest()
    return f"market:plugin-changelog:v2:{digest}"


def plugin_releases_cache_key(plugin_id: str, repo: str) -> str:
    digest = hashlib.sha256(f"{plugin_id}\0{repo}".encode("utf-8")).hexdigest()
    return f"market:plugin-releases:v1:{digest}"


async def load_store_json_cache(store: Any, cache_key: str) -> dict[str, Any] | None:
    redis_client = getattr(store, "redis", None)
    if not redis_client:
        return None
    try:
        raw = await redis_client.get(cache_key)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        payload = json.loads(raw) if raw else None
    except (UnicodeError, json.JSONDecodeError, TypeError, OSError, RuntimeError, RedisError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


async def save_store_json_cache(
    store: Any,
    cache_key: str,
    payload: dict[str, Any],
    *,
    ttl_seconds: int,
) -> None:
    redis_client = getattr(store, "redis", None)
    if not redis_client:
        return
    try:
        await redis_client.set(
            cache_key,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            ex=ttl_seconds,
        )
    except (OSError, RuntimeError, TypeError, RedisError):
        return


async def delete_store_redis_cache(store: Any, cache_key: str) -> None:
    redis_client = getattr(store, "redis", None)
    if not redis_client:
        return
    try:
        await redis_client.delete(cache_key)
    except (OSError, RuntimeError, TypeError, RedisError):
        return


async def invalidate_plugin_document_caches(store: Any, plugin: Mapping[str, Any]) -> None:
    plugin_id = str(plugin.get("id") or "")
    repo = str(plugin.get("repo") or "")
    if not plugin_id or not repo:
        return
    await delete_store_redis_cache(store, plugin_changelog_cache_key(plugin))
    await delete_store_redis_cache(store, plugin_releases_cache_key(plugin_id, repo))


def extract_changelog_filename_hint(changelog_url: Any) -> str:
    raw = str(changelog_url or "").strip()
    if not raw:
        return ""
    try:
        path = unquote(urlparse(raw).path)
    except ValueError:
        return ""
    filename = path.rsplit("/", 1)[-1].strip()
    if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename:
        return ""
    if filename in CHANGELOG_CANDIDATES or filename.lower() in {"changelog.md", "changelog"}:
        return filename
    return ""


async def get_cached_plugin_releases(
    request: Request,
    plugin: Mapping[str, Any],
    *,
    refresh: bool,
) -> tuple[list[dict[str, Any]], bool, str, str]:
    store = get_store(request)
    plugin_id = str(plugin.get("id") or "")
    repo = str(plugin.get("repo") or "")
    cache_key = plugin_releases_cache_key(plugin_id, repo)
    if refresh:
        await delete_store_redis_cache(store, cache_key)
    else:
        cached_payload = await load_store_json_cache(store, cache_key)
        if cached_payload is not None and isinstance(cached_payload.get("items"), list):
            return (
                list(cached_payload["items"]),
                True,
                str(cached_payload.get("fetched_at") or ""),
                "",
            )
    fetched_at = isoformat_utc(datetime.now(UTC))
    try:
        items = await fetch_plugin_releases(request.app, plugin, limit=MAX_RELEASES_LIMIT)
    except (GithubMetadataError, GitSourceError, httpx.HTTPError, ValueError) as exc:
        LOGGER.info(
            "Plugin releases fetch failed",
            extra={"plugin_id": plugin_id, "error": str(exc)},
        )
        return [], False, fetched_at, "暂时无法从仓库获取 Release 记录，请稍后重试"
    ttl = RELEASES_CACHE_TTL_SECONDS if items else RELEASES_EMPTY_CACHE_TTL_SECONDS
    await save_store_json_cache(
        store,
        cache_key,
        {"items": items, "fetched_at": fetched_at},
        ttl_seconds=ttl,
    )
    return items, False, fetched_at, ""


async def plugin_changelog_response(
    request: Request,
    plugin: dict[str, Any],
    *,
    refresh: bool,
) -> dict[str, Any]:
    store = get_store(request)
    plugin_id = str(plugin.get("id") or "")
    repo = str(plugin.get("repo") or "").strip()
    cache_key = plugin_changelog_cache_key(plugin)
    releases_cache_key = plugin_releases_cache_key(plugin_id, repo)
    if refresh:
        await delete_store_redis_cache(store, cache_key)
        await delete_store_redis_cache(store, releases_cache_key)
    else:
        cached_payload = await load_store_json_cache(store, cache_key)
        if cached_payload is not None and cached_payload.get("source") in {
            "file",
            "releases",
            "none",
        }:
            return {**cached_payload, "cached": True, "upstream_error": ""}

    fetched_at = isoformat_utc(datetime.now(UTC))
    file_error = ""
    document: dict[str, Any] | None = None
    try:
        document = await fetch_plugin_changelog_file(request.app, plugin)
    except (GithubMetadataError, GitSourceError, httpx.HTTPError, UnicodeError, ValueError) as exc:
        LOGGER.info(
            "Plugin CHANGELOG fetch failed",
            extra={"plugin_id": plugin_id, "error": str(exc)},
        )
        file_error = "暂时无法从仓库获取更新日志，请稍后重试"

    if document and str(document.get("content") or ""):
        payload = {
            "source": "file",
            "content": str(document["content"]),
            "source_url": str(document.get("source_url") or ""),
            "file_path": str(document.get("file_path") or ""),
            "repo_url": repo,
            "fetched_at": str(document.get("fetched_at") or fetched_at),
            "cached": False,
            "releases": [],
            "upstream_error": "",
        }
        await save_store_json_cache(store, cache_key, payload, ttl_seconds=README_CACHE_TTL_SECONDS)
        return payload

    (
        releases,
        releases_cached,
        releases_fetched_at,
        releases_error,
    ) = await get_cached_plugin_releases(request, plugin, refresh=False)
    if releases:
        try:
            ref = parse_repository_ref(repo)
        except GitSourceError:
            ref = None
        if ref is not None and ref.provider == "gitlab":
            releases_page_url = f"{ref.repo_url}/-/releases"
        elif ref is not None:
            releases_page_url = f"{ref.repo_url}/releases"
        else:
            releases_page_url = f"{repo.rstrip('/')}/releases" if repo else ""
        payload = {
            "source": "releases",
            "content": "",
            "source_url": releases_page_url,
            "file_path": "",
            "repo_url": repo,
            "fetched_at": releases_fetched_at or fetched_at,
            "cached": releases_cached,
            "releases": releases,
            "upstream_error": "",
        }
        await save_store_json_cache(
            store, cache_key, payload, ttl_seconds=RELEASES_CACHE_TTL_SECONDS
        )
        return payload

    upstream_error = file_error or releases_error
    empty_payload = {
        "source": "none",
        "content": "",
        "source_url": "",
        "file_path": "",
        "repo_url": repo,
        "fetched_at": releases_fetched_at or fetched_at,
        "cached": False,
        "releases": [],
        "upstream_error": upstream_error,
    }
    if not upstream_error:
        await save_store_json_cache(
            store,
            cache_key,
            empty_payload,
            ttl_seconds=CHANGELOG_EMPTY_CACHE_TTL_SECONDS,
        )
    return empty_payload


async def plugin_versions_response(
    request: Request,
    plugin: dict[str, Any],
    *,
    refresh: bool,
) -> dict[str, Any]:
    enriched = (await enrich_plugins_with_artifacts(request, [plugin]))[0]
    current_version = str(enriched.get("version") or "").strip()
    repo_version = str(enriched.get("repo_version") or current_version).strip()
    published_version = str(enriched.get("published_version") or "").strip()
    is_cdn = cdn_enabled(enriched)
    cdn_synced = bool(
        is_cdn
        and published_version
        and versions_match(repo_version or current_version, published_version)
    )
    raw_support_platforms = enriched.get("support_platforms")
    support_platform_values = (
        raw_support_platforms if isinstance(raw_support_platforms, list) else []
    )
    support_platforms = [str(item).strip() for item in support_platform_values if str(item).strip()]
    current = {
        "version": current_version,
        "repo_version": repo_version,
        "published_version": published_version,
        "cdn_enabled": is_cdn,
        "cdn_synced": cdn_synced,
        "download_url": str(enriched.get("download_url") or "").strip(),
        "version_updated_at": str(
            enriched.get("version_updated_at") or enriched.get("updated_at") or ""
        ).strip(),
        "astrbot_version": str(enriched.get("astrbot_version") or "").strip(),
        "support_platforms": support_platforms,
    }

    cdn_artifacts: list[dict[str, Any]] = []
    runtime = request.app.state.artifact_runtime
    settings = await runtime_settings_for_app(request.app)
    if runtime.config.enabled and runtime.repository is not None and is_cdn:
        raw_artifacts = await runtime.repository.list_published_artifacts(
            str(enriched["id"]), limit=50
        )
        for artifact in raw_artifacts:
            if artifact.get("publication_status") != "published":
                continue
            dl_url = normalize_publication_download_url(
                {**artifact, "plugin_id": enriched["id"]},
                settings.web_url,
            )
            cdn_artifacts.append(
                {
                    "artifact_id": str(artifact.get("id") or ""),
                    "version": str(artifact.get("version") or "").strip(),
                    "normalized_version": str(artifact.get("normalized_version") or "").strip(),
                    "published_at": str(
                        artifact.get("published_at") or artifact.get("created_at") or ""
                    ).strip(),
                    "size_bytes": max(0, parse_int(artifact.get("size_bytes"), 0)),
                    "archive_sha256": str(artifact.get("archive_sha256") or "").strip(),
                    "source_ref": str(artifact.get("source_ref") or "").strip(),
                    "source_commit_sha": str(artifact.get("source_commit_sha") or "").strip(),
                    "download_url": dl_url,
                }
            )

    releases, releases_cached, fetched_at, releases_error = await get_cached_plugin_releases(
        request, enriched, refresh=refresh
    )

    items: list[dict[str, Any]] = []
    used_release_indexes: set[int] = set()
    for cdn_item in cdn_artifacts:
        matched_idx: int | None = None
        for idx, release in enumerate(releases):
            if idx in used_release_indexes:
                continue
            if versions_match(cdn_item["version"], str(release.get("tag_name") or "")):
                matched_idx = idx
                used_release_indexes.add(idx)
                break
        matched_release = releases[matched_idx] if matched_idx is not None else None
        sources = ["cdn", "release"] if matched_release else ["cdn"]
        items.append(
            {
                "version": cdn_item["version"]
                or (str(matched_release.get("tag_name") or "") if matched_release else ""),
                "title": (
                    str(matched_release.get("name") or "")
                    if matched_release
                    else cdn_item["version"]
                ),
                "published_at": cdn_item["published_at"]
                or (str(matched_release.get("published_at") or "") if matched_release else ""),
                "prerelease": bool(matched_release.get("prerelease")) if matched_release else False,
                "is_current": False,
                "sources": sources,
                "cdn": cdn_item,
                "release_notes": str(matched_release.get("body") or "") if matched_release else "",
                "release_url": str(matched_release.get("html_url") or "")
                if matched_release
                else "",
                "commit_sha": cdn_item["source_commit_sha"]
                or (str(matched_release.get("commit_sha") or "") if matched_release else ""),
            }
        )

    for idx, release in enumerate(releases):
        if idx in used_release_indexes:
            continue
        items.append(
            {
                "version": str(release.get("tag_name") or ""),
                "title": str(release.get("name") or release.get("tag_name") or ""),
                "published_at": str(release.get("published_at") or ""),
                "prerelease": bool(release.get("prerelease")),
                "is_current": False,
                "sources": ["release"],
                "cdn": None,
                "release_notes": str(release.get("body") or ""),
                "release_url": str(release.get("html_url") or ""),
                "commit_sha": str(release.get("commit_sha") or ""),
            }
        )

    items.sort(
        key=lambda item: (str(item.get("published_at") or ""), str(item.get("version") or "")),
        reverse=True,
    )

    current_artifact_id = str(enriched.get("current_artifact_id") or "").strip()
    current_marked = False
    if current_artifact_id:
        for item in items:
            cdn_entry = item.get("cdn")
            if isinstance(cdn_entry, dict) and cdn_entry.get("artifact_id") == current_artifact_id:
                item["is_current"] = True
                current_marked = True
                break
    if not current_marked and current_version:
        for item in items:
            if versions_match(str(item.get("version") or ""), current_version):
                item["is_current"] = True
                break

    return {
        "current": current,
        "items": items,
        "total": len(items),
        "cached": releases_cached,
        "fetched_at": fetched_at,
        "releases_error": releases_error,
    }


def notification_preference_enabled(user: dict[str, Any] | None, key: str) -> bool:
    if not user:
        return False
    return user.get(key, True) is not False


def user_display_name(user: dict[str, Any]) -> str:
    return (
        user.get("github_name")
        or user.get("public_username")
        or user.get("github_login")
        or user.get("internal_username")
        or "用户"
    )


def plugin_display_name(plugin: dict[str, Any] | None) -> str:
    if not plugin:
        return "插件"
    return plugin.get("display_name") or plugin.get("name") or plugin.get("id") or "插件"


def notification_excerpt(value: str, limit: int = 80) -> str:
    text = re.sub(r"\s+", " ", value or "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()}..."


def notification_email_address(user: dict[str, Any]) -> str:
    explicit = str(user.get("notification_email") or "").strip()
    if explicit:
        return explicit
    if user.get("email_verified_at") and str(user.get("email") or "").strip():
        return str(user["email"]).strip()
    return str(user.get("github_email") or "").strip()


def notification_email_footer(web_url: str) -> str:
    settings_action = site_action(web_url, "/settings/personal")
    footer = "\n\n如果不想继续接收此类邮件，可到账号设置关闭对应邮件通知。"
    if settings_action is None:
        return footer
    return f"{footer}\n{settings_action.url}"


async def send_preference_email(
    request: Request,
    recipient: dict[str, Any] | None,
    preference_key: str | None,
    subject: str,
    body: str,
) -> None:
    if not preference_key or not notification_preference_enabled(recipient, preference_key):
        return
    receiver = notification_email_address(recipient or {})
    if not receiver or not is_valid_email(receiver):
        return
    try:
        settings = await runtime_settings_for_app(request.app)
        if settings.email_provider == "disabled":
            return
        await send_email(
            request.app,
            settings,
            receiver,
            f"{settings.site_name} - {subject}",
            f"{body}{notification_email_footer(settings.web_url)}",
        )
    except HTTPException as exc:
        LOGGER.warning(
            "Notification email failed for user %s: %s",
            (recipient or {}).get("id"),
            exc.detail,
        )
    except Exception as exc:
        LOGGER.warning(
            "Notification email failed for user %s: %s",
            (recipient or {}).get("id"),
            safe_exception_message(exc),
        )


async def create_preference_notification(
    request: Request,
    recipient_user_id: str | None,
    actor_user_id: str | None,
    preference_key: str,
    title: str,
    body: str,
    notification_type: str,
    metadata: dict[str, Any],
    email_preference_key: str | None = None,
    email_subject: str | None = None,
    email_body: str | None = None,
    skip_self: bool = True,
    action_path: str | None = None,
) -> None:
    if not recipient_user_id:
        return
    if skip_self and actor_user_id and recipient_user_id == actor_user_id:
        return
    recipient = await call_store(request, "get_user_by_id", recipient_user_id)
    if not recipient:
        return
    try:
        settings = await runtime_settings_for_app(request.app)
    except Exception as exc:
        LOGGER.warning(
            "Notification site-link lookup fell back to process settings for user %s: %s",
            recipient_user_id,
            safe_exception_message(exc),
        )
        settings = request.app.state.settings
    action = site_action(settings.web_url, action_path or "")
    stored_metadata = dict(metadata)
    outgoing_email = email_body or body
    if action is not None:
        stored_metadata["action_path"] = action.path
        stored_metadata["action_label"] = action.label
        outgoing_email = append_action_line(outgoing_email, action)
    if notification_preference_enabled(recipient, preference_key):
        await call_store(
            request,
            "create_notification",
            recipient_user_id,
            title,
            body,
            notification_type,
            stored_metadata,
        )
    await send_preference_email(
        request,
        recipient,
        email_preference_key,
        email_subject or title,
        outgoing_email,
    )


async def notify_plugin_review(
    request: Request,
    plugin: dict[str, Any],
    reviewer: dict[str, Any],
    auto_approved: bool = False,
) -> None:
    plugin_name = plugin_display_name(plugin)
    body = (
        f"{plugin_name} 已自动审核通过并上架。"
        if auto_approved
        else f"{plugin_name} 已通过审核并上架。"
    )
    await create_preference_notification(
        request,
        plugin.get("owner_user_id"),
        reviewer.get("id"),
        "notify_plugin_review",
        "插件审核通过",
        body,
        "plugin_listed",
        {
            "plugin_id": plugin.get("id"),
            "plugin_name": plugin.get("name") or plugin.get("id"),
            "moderator_user_id": reviewer.get("id"),
            "auto_approved": auto_approved,
        },
        email_preference_key="email_notify_plugin_review",
        skip_self=False,
        action_path=plugin_canonical_path(plugin),
    )


async def notify_pending_plugin_review(
    request: Request,
    plugin: dict[str, Any],
    submitter: dict[str, Any],
) -> None:
    admins = await call_store(request, "list_users")
    candidates = [
        user
        for user in admins
        if normalize_role(user.get("role")) in {Role.CORE_ADMIN, Role.ADMIN}
        and notification_preference_enabled(user, "email_notify_pending_review")
        and is_valid_email(notification_email_address(user))
    ]
    if not candidates:
        return
    recipient = secrets.choice(candidates)
    settings = await runtime_settings_for_app(request.app)
    pending_action = site_action(settings.web_url, "/plugin-workbench")
    pending_body = (
        f"{user_display_name(submitter)} 提交了 {plugin_display_name(plugin)}"
        f"（{plugin.get('name') or plugin.get('id')}），请进入插件审核处理。"
    )
    if pending_action is not None:
        pending_body = append_action_line(pending_body, pending_action)
    await send_preference_email(
        request,
        recipient,
        "email_notify_pending_review",
        "有新的插件待审查",
        pending_body,
    )


async def notify_plugin_unlisted(
    request: Request,
    plugin: dict[str, Any],
    moderator: dict[str, Any],
    reason: str,
) -> None:
    plugin_name = plugin_display_name(plugin)
    body = f"{plugin_name} 已被管理员下架。原因：{reason}"
    await create_preference_notification(
        request,
        plugin.get("owner_user_id"),
        moderator.get("id"),
        "notify_unlist",
        "插件已下架",
        body,
        "plugin_unlisted",
        {
            "plugin_id": plugin.get("id"),
            "plugin_name": plugin.get("name") or plugin.get("id"),
            "reason": reason,
            "moderator_user_id": moderator.get("id"),
        },
        email_preference_key="email_notify_unlist",
        skip_self=False,
        action_path=plugin_canonical_path(plugin),
    )


async def notify_plugin_comment(
    request: Request,
    plugin: dict[str, Any],
    comment: dict[str, Any],
    actor: dict[str, Any],
) -> None:
    await create_preference_notification(
        request,
        plugin.get("owner_user_id"),
        actor["id"],
        "notify_comments",
        "你的插件有新评论",
        f"{user_display_name(actor)} 评论了 {plugin_display_name(plugin)}："
        f"{notification_excerpt(comment.get('body', ''))}",
        "plugin_comment",
        {
            "plugin_id": plugin.get("id"),
            "plugin_name": plugin.get("name") or plugin.get("id"),
            "comment_id": comment.get("id"),
            "actor_user_id": actor["id"],
        },
        email_preference_key="email_notify_comments",
        action_path=plugin_canonical_path(plugin),
    )


async def notify_comment_reply(
    request: Request,
    plugin: dict[str, Any],
    parent_comment: dict[str, Any] | None,
    comment: dict[str, Any],
    actor: dict[str, Any],
) -> None:
    if not parent_comment:
        return
    await create_preference_notification(
        request,
        parent_comment.get("user_id"),
        actor["id"],
        "notify_replies",
        "你的评论有新回复",
        f"{user_display_name(actor)} 回复了你在 {plugin_display_name(plugin)} 的评论："
        f"{notification_excerpt(comment.get('body', ''))}",
        "comment_reply",
        {
            "plugin_id": plugin.get("id"),
            "plugin_name": plugin.get("name") or plugin.get("id"),
            "comment_id": comment.get("id"),
            "parent_id": parent_comment.get("id"),
            "actor_user_id": actor["id"],
        },
        email_preference_key="email_notify_replies",
        action_path=plugin_canonical_path(plugin),
    )


async def notify_plugin_like(
    request: Request,
    plugin: dict[str, Any],
    actor: dict[str, Any],
) -> None:
    await create_preference_notification(
        request,
        plugin.get("owner_user_id"),
        actor["id"],
        "notify_likes",
        "你的插件收到了点赞",
        f"{user_display_name(actor)} 点赞了 {plugin_display_name(plugin)}。",
        "plugin_like",
        {
            "plugin_id": plugin.get("id"),
            "plugin_name": plugin.get("name") or plugin.get("id"),
            "actor_user_id": actor["id"],
        },
        email_preference_key="email_notify_likes",
        action_path=plugin_canonical_path(plugin),
    )


async def notify_comment_like(
    request: Request,
    plugin: dict[str, Any] | None,
    comment: dict[str, Any],
    actor: dict[str, Any],
) -> None:
    await create_preference_notification(
        request,
        comment.get("user_id"),
        actor["id"],
        "notify_likes",
        "你的评论收到了点赞",
        f"{user_display_name(actor)} 点赞了你在 {plugin_display_name(plugin)} 的评论。",
        "comment_like",
        {
            "plugin_id": comment.get("plugin_id"),
            "plugin_name": (plugin or {}).get("name") or comment.get("plugin_id"),
            "comment_id": comment.get("id"),
            "actor_user_id": actor["id"],
        },
        email_preference_key="email_notify_likes",
        action_path=plugin_canonical_path(plugin or {}),
    )


async def plugin_with_interaction_state(
    request: Request,
    plugin: dict[str, Any] | None,
    user: dict[str, Any] | None,
) -> dict[str, Any]:
    if not plugin:
        raise error(404, "Plugin not found")
    comments = await call_store(request, "list_comments", plugin["id"])
    liked_comment_ids = set()
    plugin_liked = False
    if user:
        plugin_liked = await call_store(request, "has_plugin_like", plugin["id"], user["id"])
        liked_comment_ids = set(
            await call_store(request, "list_liked_comment_ids", plugin["id"], user["id"])
        )
    access = await resolve_plugin_management_access(get_store(request), user, plugin)
    return {
        **public_market_plugin(plugin),
        "can_manage": access.role != "none",
        "management_role": access.role,
        "liked": plugin_liked,
        "comments": [
            with_comment_permissions(
                comment,
                user,
                comment["id"] in liked_comment_ids,
                plugin,
                index + 1,
            )
            for index, comment in enumerate(comments)
        ],
    }


async def delete_comment_by_user(
    request: Request,
    comment_id: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    comment = await call_store(request, "get_comment", comment_id)
    if not comment:
        raise error(404, "Comment not found")
    if comment.get("user_id") != user["id"] and not can_moderate_community(user):
        raise error(403, "Forbidden")
    deleted = await call_store(request, "delete_comment", comment_id, user["id"])
    if not deleted:
        raise error(404, "Comment not found")
    return deleted


def with_comment_permissions(
    comment: dict[str, Any],
    user: dict[str, Any] | None,
    liked: bool,
    plugin: dict[str, Any] | None = None,
    floor: int | None = None,
) -> dict[str, Any]:
    payload = {
        **comment,
        "liked": liked,
        "is_admin": normalize_role(comment.get("role")) in {Role.CORE_ADMIN, Role.ADMIN},
        "can_delete": bool(user)
        and (comment.get("user_id") == user.get("id") or can_moderate_community(user)),
    }
    if floor is not None:
        payload["floor"] = floor
    if plugin is not None:
        payload["is_plugin_author"] = is_plugin_author_comment(comment, plugin)
    return payload


def is_plugin_author_comment(
    comment: dict[str, Any],
    plugin: dict[str, Any] | None,
) -> bool:
    if not plugin:
        return False
    if plugin.get("owner_user_id") and comment.get("user_id") == plugin.get("owner_user_id"):
        return True
    plugin_handle = str(plugin.get("owner_username") or plugin.get("owner_github_login") or "")
    comment_handle = str(comment.get("public_username") or comment.get("github_login") or "")
    if plugin_handle and comment_handle and plugin_handle.lower() == comment_handle.lower():
        return True
    return bool(
        plugin.get("owner_github_login")
        and comment.get("github_login")
        and plugin["owner_github_login"] == comment["github_login"]
    )


async def resolve_submission_owner(
    request: Request, user: dict[str, Any], owner_user_id: str
) -> tuple[dict[str, Any], PluginManagementAccess | None]:
    target_id = str(owner_user_id or "").strip()
    if not target_id or target_id == user["id"]:
        return user, None
    grant = await call_store(
        request,
        "find_active_plugin_management_grant",
        user["id"],
        owner_user_id=target_id,
        require_all_future=True,
    )
    if not grant:
        raise HTTPException(
            403,
            {
                "code": "plugin_delegated_submission_forbidden",
                "error": "仅拥有全部插件管理授权的协作者可代主号提交新插件",
            },
        )
    target_owner = await call_store(request, "get_user_by_id", target_id)
    if not target_owner:
        raise error(404, "Target owner not found")
    return target_owner, PluginManagementAccess("collaborator", grant)


def validate_plugin_submission(payload: dict[str, Any], settings: Settings | None = None) -> None:
    for field in ("name", "repo", "desc", "author"):
        if not payload.get(field):
            raise error(400, "Missing required plugin fields")
    validate_plugin_name(payload["name"])
    payload["author"] = validate_plugin_author(payload["author"])
    validate_git_repo(payload["repo"])
    payload["category"] = validate_plugin_category(payload.get("category", ""))
    validate_plugin_tag_count(payload.get("tags") or [], settings)


def normalize_plugin_category(value: Any) -> str:
    resolved = resolve_plugin_category(value)
    if resolved is not None:
        return resolved.value
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def validate_plugin_category(value: Any) -> str:
    category = normalize_plugin_category(value)
    if category and category not in ALLOWED_PLUGIN_CATEGORIES:
        raise error(400, "Plugin category is invalid")
    return category


def has_market_category_override(plugin: Mapping[str, Any] | None) -> bool:
    if not plugin:
        return False
    category = normalize_plugin_category(plugin.get("category"))
    if category not in ALLOWED_PLUGIN_CATEGORIES:
        return False
    source = str(plugin.get("category_source") or "").strip().lower()
    if source == "reviewer":
        return True
    explicit = plugin.get("category_explicit")
    if explicit is True:
        return True
    if explicit is False:
        return False
    return source == "user" and category != "other"


def clamp_max_plugin_tags(value: int) -> int:
    # Legacy values of 0 or below take effect as 1, the same floor the settings schema enforces.
    return min(max(value, 1), 50)


def effective_max_plugin_tags(settings: Settings | None = None) -> int:
    return clamp_max_plugin_tags(settings.max_plugin_tags if settings else 8)


def validate_plugin_tag_count(tags: list[str], settings: Settings | None = None) -> None:
    max_tags = effective_max_plugin_tags(settings)
    if len(tags) > max_tags:
        raise error(400, f"Plugin can have at most {max_tags} tags")


def has_ascii_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def is_valid_plugin_author(author: Any) -> bool:
    if not isinstance(author, str):
        return False
    text = author.strip()
    return bool(text) and "/" not in text and not has_ascii_control_chars(text)


def validate_plugin_author(author: Any) -> str:
    if not is_valid_plugin_author(author):
        raise error(
            400,
            "Plugin author must be non-empty and cannot contain '/' or control characters",
        )
    return author.strip()


def validate_plugin_name(name: str) -> None:
    if not is_valid_plugin_name(name):
        raise error(400, PLUGIN_NAME_INVALID_MESSAGE)


def validate_git_repo(repo: str) -> RepositoryRef:
    try:
        return parse_repository_ref(repo)
    except GitSourceError as exc:
        raise error(exc.status_code, exc.message) from exc


def validate_github_repo(repo: str) -> re.Match[str]:
    match = GITHUB_REPO_PATTERN.match(repo or "")
    if not match:
        raise error(400, "Plugin repo must be a GitHub URL")
    return match


async def within_plugin_view_rate_limit(request: Request, subject: str) -> bool:
    now = int(datetime.now(UTC).timestamp())
    window = now // RATE_LIMIT_WINDOW_SECONDS
    retry_after = RATE_LIMIT_WINDOW_SECONDS - (now % RATE_LIMIT_WINDOW_SECONDS)
    key = f"rate_limit:plugin_view:{subject}:{window}"
    count = await redis_rate_limit_count(request, key, RATE_LIMIT_WINDOW_SECONDS + 5)
    if count is None:
        count = memory_rate_limit_count(request, key, now + retry_after, now)
    return count <= VIEW_RATE_LIMIT_RPM


async def enforce_user_rpm_limit(
    request: Request,
    scope: str,
    user: dict[str, Any],
    rpm: int,
) -> None:
    if rpm <= 0:
        return
    now = int(datetime.now(UTC).timestamp())
    window = now // RATE_LIMIT_WINDOW_SECONDS
    retry_after = RATE_LIMIT_WINDOW_SECONDS - (now % RATE_LIMIT_WINDOW_SECONDS)
    subject = str(user.get("id") or user.get("github_login") or "unknown")
    key = f"rate_limit:{scope}:{subject}:{window}"
    count = await redis_rate_limit_count(request, key, RATE_LIMIT_WINDOW_SECONDS + 5)
    if count is None:
        count = memory_rate_limit_count(request, key, now + retry_after, now)
    if count > rpm:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded. Try again in {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)},
        )


async def redis_rate_limit_count(request: Request, key: str, ttl_seconds: int) -> int | None:
    redis_client = getattr(getattr(request.app.state, "store", None), "redis", None)
    if not redis_client:
        return None
    try:
        count = int(await redis_client.incr(key))
        if count == 1:
            await redis_client.expire(key, ttl_seconds)
        return count
    except Exception:
        LOGGER.warning("Redis rate limit counter failed; falling back to memory", exc_info=True)
        return None


def memory_rate_limit_count(
    request: Request,
    key: str,
    expires_at: int,
    now: int,
) -> int:
    counters = getattr(request.app.state, "rate_limit_counters", None)
    if not isinstance(counters, dict):
        counters = {}
        request.app.state.rate_limit_counters = counters
    if len(counters) > 1000:
        for counter_key, entry in list(counters.items()):
            if int(entry.get("expires_at") or 0) <= now:
                counters.pop(counter_key, None)
    entry = counters.get(key)
    if not entry or int(entry.get("expires_at") or 0) <= now:
        entry = {"count": 0, "expires_at": expires_at}
        counters[key] = entry
    entry["count"] = int(entry.get("count") or 0) + 1
    return int(entry["count"])


class GithubMetadataError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


async def github_metadata_sync_worker(app: FastAPI) -> None:
    logger = logging.getLogger("astrbot_market.github_sync")
    last_view_prune = 0.0
    while True:
        await asyncio.sleep(GITHUB_METADATA_SYNC_WORKER_SLEEP_SECONDS)
        try:
            synced = await sync_due_github_plugin_metadata_once(
                app, GITHUB_METADATA_SYNC_BATCH_SIZE
            )
            if synced:
                logger.info("github sync worker refreshed %d plugins", synced)
            await process_cdn_reviews(
                app,
                repository_loader=lambda repo: fetch_publication_repository(app, repo),
            )
            now_mono = time.monotonic()
            if now_mono - last_view_prune >= 3600.0:
                prune = getattr(app.state.store, "prune_plugin_view_visitors", None)
                if callable(prune):
                    await resolve_optional_awaitable(prune(VIEW_VISITOR_RETENTION_DAYS))
                last_view_prune = now_mono
        except Exception:
            logger.exception("github sync worker crashed, will retry next cycle")


async def sync_due_github_plugin_metadata_once(app: FastAPI, limit: int) -> int:
    runtime_config = await load_system_options(app.state.store)
    settings = settings_with_runtime_config(app.state.settings, runtime_config)
    if not settings.github_metadata_sync_enabled:
        return 0
    token_statuses = parse_github_api_token_statuses(
        runtime_config.get("GITHUB_API_TOKEN_STATUS", "")
    )
    include_cdn = not review_maintenance_enabled(app.state.artifact_runtime)
    plugins = await list_due_github_sync_plugins(app.state.store, limit, include_cdn=include_cdn)
    for plugin in plugins:
        try:
            owner = await get_plugin_owner_for_sync(app.state.store, plugin)
            token = (
                ""
                if owner and owner.get("github_token")
                else next_system_github_api_token(app, settings, token_statuses)
            )
            await refresh_plugin_github_metadata_for_plugin(app, plugin, owner, token=token)
            token_statuses = parse_github_api_token_statuses(
                (await load_system_options(app.state.store)).get("GITHUB_API_TOKEN_STATUS", "")
            )
        except Exception as exc:
            await update_plugin_github_sync_failure(
                app.state.store,
                plugin,
                settings,
                safe_exception_message(exc),
            )
            token_statuses = parse_github_api_token_statuses(
                (await load_system_options(app.state.store)).get("GITHUB_API_TOKEN_STATUS", "")
            )
    return len(plugins)


async def list_due_github_sync_plugins(
    store: Any, limit: int, *, include_cdn: bool = True
) -> list[dict[str, Any]]:
    method = getattr(store, "list_due_github_sync_plugins", None)
    if method:
        return await resolve_optional_awaitable(method(limit, include_cdn=include_cdn))
    plugins = await resolve_optional_awaitable(store.list_public_plugins())
    due = [
        plugin
        for plugin in plugins
        if is_plugin_due_for_github_sync(plugin)
        and (include_cdn or plugin.get("cdn_enabled") is not True)
    ]
    return due[:limit]


def is_plugin_due_for_github_sync(plugin: dict[str, Any]) -> bool:
    if plugin.get("status") != "listed":
        return False
    next_sync = parse_iso_datetime(plugin.get("github_next_sync_at"))
    return next_sync is None or next_sync <= datetime.now(UTC)


async def get_plugin_owner_for_sync(
    store: Any,
    plugin: dict[str, Any],
) -> dict[str, Any] | None:
    owner_id = plugin.get("owner_user_id")
    if not owner_id:
        return None
    method = getattr(store, "get_user_by_id", None)
    if not method:
        return None
    return await resolve_optional_awaitable(method(owner_id))


def queue_plugin_github_metadata_refresh(
    background_tasks: BackgroundTasks,
    app: FastAPI,
    plugin: dict[str, Any],
    user: dict[str, Any] | None = None,
    *,
    token: str = "",
) -> None:
    background_tasks.add_task(
        refresh_plugin_github_metadata_for_plugin,
        app,
        plugin,
        user,
        token=token,
        raise_errors=False,
    )


async def refresh_plugin_github_metadata(
    request: Request,
    plugin_id: str,
    user: dict[str, Any] | None = None,
    *,
    token: str = "",
    save_token: bool = False,
    refresh_interval_seconds: int | None = None,
    raise_errors: bool = False,
) -> dict[str, Any] | None:
    plugin = await call_store(request, "get_plugin", plugin_id)
    if not plugin:
        return None
    if user:
        user = await update_user_github_sync_preferences(
            request,
            user,
            token,
            save_token,
            refresh_interval_seconds,
        )
    return await refresh_plugin_github_metadata_for_plugin(
        request.app,
        plugin,
        user,
        token=token,
        raise_errors=raise_errors,
    )


async def update_user_github_sync_preferences(
    request: Request,
    user: dict[str, Any],
    token: str,
    save_token: bool,
    refresh_interval_seconds: int | None,
) -> dict[str, Any]:
    profile: dict[str, Any] = {}
    if save_token and token:
        profile["github_token"] = token
    if refresh_interval_seconds is not None and (
        user.get("github_token") or profile.get("github_token")
    ):
        profile["github_refresh_interval_seconds"] = refresh_interval_seconds
    if not profile:
        return user
    return await call_store(request, "update_user_profile", user["id"], profile) or user


async def refresh_plugin_github_metadata_for_plugin(
    app: FastAPI,
    plugin: dict[str, Any],
    user: dict[str, Any] | None = None,
    *,
    token: str = "",
    raise_errors: bool = False,
) -> dict[str, Any] | None:
    fetched_at = isoformat_utc(datetime.now(UTC))
    capture_source = plugin.get("cdn_enabled") is True
    if capture_source and review_maintenance_enabled(app.state.artifact_runtime):
        return plugin
    settings = await runtime_settings_for_app(app)
    try:
        metadata = await fetch_plugin_github_metadata(
            plugin.get("repo") or "",
            settings,
            user,
            token=token,
            store=app.state.store,
            app=app,
            capture_source=capture_source,
            previous_version=str(plugin.get("repo_version") or ""),
            calibrated_version=str(plugin.get("version_updated_at_calibrated_version") or ""),
        )
    except GithubMetadataError as exc:
        await update_plugin_github_sync_failure(
            app.state.store, plugin, settings, exc.message, fetched_at=fetched_at
        )
        if raise_errors:
            raise error(exc.status_code, exc.message) from exc
        return plugin
    if not metadata:
        return plugin
    repo_version = str(metadata.pop("version", "") or "").strip()
    source_target = metadata.pop("_review_source", None)
    metadata.pop("_has_root_main_py", None)
    observation = (
        CdnObservation(plugin["repo"], cdn_generation(plugin), repo_version, source_target)
        if repo_version and capture_source
        else None
    )
    metadata.pop("download_url", None)
    if repo_version:
        metadata["repo_version"] = repo_version
        # 保留旧市场 API 的 version 字段，但发布判断只读取 repo_version。
        metadata["version"] = repo_version
    metadata.update(github_sync_success_metadata(settings, user))
    metadata["github_sync_fetched_at"] = fetched_at
    latest_plugin = (
        await resolve_optional_awaitable(app.state.store.get_plugin(plugin["id"])) or plugin
    )
    if has_market_category_override(latest_plugin):
        metadata.pop("category", None)
    elif "category" in metadata:
        metadata["category_source"] = "user"
        metadata["category_explicit"] = False
    try:
        updated = await resolve_optional_awaitable(
            app.state.store.update_plugin_metadata(
                plugin["id"], metadata, cdn_observation=observation
            )
        )
        if updated:
            invalidate_seo_caches(app)
            await invalidate_plugin_document_caches(app.state.store, updated)
        return updated
    except PluginIdentityConflict as exc:
        await update_plugin_github_sync_failure(
            app.state.store, plugin, settings, str(exc), fetched_at=fetched_at
        )
        if raise_errors:
            raise
        return plugin


async def safe_fetch_plugin_github_metadata(
    repo: str,
    settings: Settings,
    user: dict[str, Any] | None = None,
    *,
    token: str = "",
    store: Any | None = None,
    app: FastAPI | None = None,
    capture_source: bool = False,
    previous_version: str = "",
    calibrated_version: str = "",
    resolve_version_timestamp: bool = False,
    require_metadata_response: bool = False,
) -> dict[str, Any]:
    try:
        return await fetch_plugin_github_metadata(
            repo,
            settings,
            user,
            token=token,
            store=store,
            app=app,
            capture_source=capture_source,
            previous_version=previous_version,
            calibrated_version=calibrated_version,
            resolve_version_timestamp=resolve_version_timestamp,
            require_metadata_response=require_metadata_response,
        )
    except GithubMetadataError:
        return {}


def _git_adapter_for(app: FastAPI | None, settings: Settings, provider: str) -> Any:
    if app is not None:
        factory = getattr(app.state, "git_provider_adapter_factory", None)
        if factory is not None:
            return factory(settings, provider)
    return get_provider_adapter(settings, provider)


async def _optional_provider_access_token(
    store: Any | None,
    settings: Settings,
    user: Mapping[str, Any] | None,
    provider: str,
    adapter: Any,
) -> str:
    if not store or not user or not user.get("id"):
        return ""
    if len(str(settings.oauth_credential_key or "").strip()) < 16:
        return ""
    try:
        _, token_set = await ensure_valid_provider_token(
            store, settings, user, provider, adapter=adapter
        )
        return token_set.access_token
    except HTTPException:
        return ""


async def github_repository_read_token(
    app: FastAPI, repo: str, allow_site_token: bool = True
) -> str:
    options = await load_system_options(app.state.store)
    settings = settings_with_runtime_config(app.state.settings, options)
    installation_token = await optional_installation_token(
        app.state.store, settings, repo, transport=getattr(app.state, "github_app_transport", None)
    )
    if installation_token or not allow_site_token:
        return installation_token
    statuses = parse_github_api_token_statuses(options.get("GITHUB_API_TOKEN_STATUS", ""))
    return next_system_github_api_token(app, settings, statuses)


async def fetch_publication_repository(app: FastAPI, repo: str) -> dict[str, Any]:
    """Load public repository data for an OAuth-backed publication check."""
    return await _fetch_cdn_github_json(app, repo)


async def resolve_cdn_source(
    app: FastAPI,
    repository: Mapping[str, Any],
    observed_version: str = "",
    target: ReviewSource | None = None,
    *,
    default_branch_only: bool = False,
) -> ResolvedGithubSource:
    """Resolve an observed target, or explicitly fetch the current default branch for a new submission."""
    canonical = resolved_github_repo_url(f"https://github.com/{repository.get('full_name') or ''}")
    if canonical is None or (target and resolved_github_repo_url(target.repo) != canonical):
        raise HTTPException(409, {"code": "github_repository_changed", "error": "仓库地址已变化"})
    if default_branch_only and target is not None:
        raise ValueError("a fresh default branch cannot use a previous review target")
    if target is not None:
        return target.github_source()
    branch = ReviewSource(
        canonical,
        "default_branch",
        str(repository.get("default_branch") or ""),
        repo_external_id=str(repository.get("id") or ""),
    )
    release = (
        None
        if default_branch_only
        else await _fetch_cdn_github_json_optional(app, canonical, suffix="/releases/latest")
    )
    target = github_version_target(branch, release, observed_version)
    if not target.ref:
        raise HTTPException(
            409, {"code": "github_default_branch_missing", "error": "仓库缺少默认分支"}
        )
    if not target.commit_sha:
        commit = await _fetch_cdn_github_json(
            app, canonical, suffix="/commits/" + quote(target.ref, safe="")
        )
        sha = str(commit.get("sha") or "")
        if not COMMIT_PATTERN.fullmatch(sha):
            raise HTTPException(
                503, {"code": "github_commit_invalid", "error": "GitHub 未返回有效提交"}
            )
        target = replace(target, commit_sha=sha)
    return target.github_source()


async def _observation_json(
    client: httpx.AsyncClient, repo: str, suffix: str, headers: dict[str, str], store: Any
) -> Mapping[str, Any] | None:
    url = f"https://api.github.com/repos/{repo.removeprefix('https://github.com/')}" + suffix
    response = await github_get(client, url, headers, store=store)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("invalid GitHub observation")
    return payload


async def _observe_github_commit(
    client: httpx.AsyncClient, target: ReviewSource, headers: dict[str, str], store: Any
) -> ReviewSource:
    try:
        commit = await _observation_json(
            client, target.repo, "/commits/" + quote(target.ref, safe=""), headers, store
        )
        sha = str((commit or {}).get("sha") or "")
        if COMMIT_PATTERN.fullmatch(sha):
            return replace(target, commit_sha=sha)
    except (httpx.HTTPError, ValueError) as exc:
        LOGGER.info(
            "Deferring GitHub commit observation for %s at %s: %s",
            target.repo,
            target.ref,
            type(exc).__name__,
        )
        return target
    LOGGER.info("Missing GitHub commit SHA for %s at %s", target.repo, target.ref)
    return target


async def _observe_github_version(
    client: httpx.AsyncClient,
    branch: ReviewSource,
    version: str,
    headers: dict[str, str],
    store: Any,
) -> ReviewSource | None:
    if not branch.commit_sha:
        return None
    try:
        release = await _observation_json(client, branch.repo, "/releases/latest", headers, store)
    except (httpx.HTTPError, ValueError):
        # This observation already read metadata at the branch SHA; never retry against a later Release.
        LOGGER.info(
            "Using observed branch commit for %s version %s: Release lookup unavailable",
            branch.repo,
            version,
        )
        return branch
    try:
        target = github_version_target(branch, release, version)
    except GithubSourceError as exc:
        LOGGER.info("Deferring GitHub Release observation for %s: %s", branch.repo, exc.code)
        return None
    if target.kind == "default_branch":
        return branch
    target = await _observe_github_commit(client, target, headers, store)
    if not target.commit_sha:
        return None
    if target.commit_sha != branch.commit_sha:
        repo = parse_repository_ref(target.repo)
        metadata = await fetch_github_plugin_metadata_files(
            client, repo.owner, repo.repo_name, headers, store=store, ref=target.commit_sha
        )
        if version_key((metadata or {}).get("version")) != version_key(version):
            return None
    return target


async def _fetch_cdn_github_json(app: FastAPI, repo: str, *, suffix: str = "") -> dict[str, Any]:
    data = await _fetch_cdn_github_json_request(app, repo, suffix=suffix, allow_not_found=False)
    assert data is not None
    return data


async def _fetch_cdn_github_json_optional(
    app: FastAPI, repo: str, *, suffix: str
) -> dict[str, Any] | None:
    return await _fetch_cdn_github_json_request(app, repo, suffix=suffix, allow_not_found=True)


async def _fetch_cdn_github_json_request(
    app: FastAPI, repo: str, *, suffix: str = "", allow_not_found: bool = False
) -> dict[str, Any] | None:
    token = await github_repository_read_token(app, repo)
    if not token:
        raise HTTPException(
            503,
            {
                "code": "site_github_authorization_unavailable",
                "error": "站点 GitHub 令牌未配置或均已停用",
            },
        )
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            response = await client.get(
                "https://api.github.com/repos/" + repo.removeprefix("https://github.com/") + suffix,
                headers=github_api_headers(token=token),
            )
    except httpx.HTTPError:
        raise HTTPException(
            503, {"code": "github_unavailable", "error": "暂时无法复核仓库"}
        ) from None
    await record_github_api_token_response(app.state.store, token, response)
    if response.status_code == 404:
        if allow_not_found:
            return None
        raise HTTPException(
            403, {"code": "github_repository_unavailable", "error": "仓库不存在或站点无法访问"}
        )
    if response.is_redirect:
        raise HTTPException(409, {"code": "github_repository_changed", "error": "仓库地址已变化"})
    if response.status_code != 200:
        raise HTTPException(
            503,
            {"code": "site_github_authorization_unavailable", "error": "站点令牌暂时无法复核仓库"},
        )
    try:
        data = response.json()
        if not isinstance(data, dict) or (not suffix and not isinstance(data.get("owner"), dict)):
            raise ValueError("invalid repository")
        return data
    except ValueError:
        raise HTTPException(
            503, {"code": "github_unavailable", "error": "GitHub 仓库响应无效"}
        ) from None


async def fetch_plugin_readme_document(
    app: FastAPI,
    plugin: dict[str, Any],
    path: str,
) -> dict[str, Any] | None:
    raw_repo = str(plugin.get("repo") or "").strip()
    try:
        ref = parse_repository_ref(raw_repo)
    except GitSourceError:
        return None
    settings = await runtime_settings_for_app(app)
    if ref.provider in THIRD_PARTY_PROVIDERS:
        adapter = _git_adapter_for(app, settings, ref.provider)
        try:
            return await adapter.fetch_readme_document(ref, path=path)
        except GitSourceError as exc:
            raise GithubMetadataError(exc.message, exc.status_code) from exc

    match = GITHUB_REPO_PATTERN.fullmatch(ref.repo_url)
    if not match:
        return None
    owner = match.group("owner")
    repo_name = match.group("repo")
    runtime_config = await load_system_options(app.state.store)
    token_statuses = parse_github_api_token_statuses(
        runtime_config.get("GITHUB_API_TOKEN_STATUS", "")
    )
    token = next_system_github_api_token(app, settings, token_statuses)
    headers = github_api_headers(settings=settings, token=token, token_statuses=token_statuses)
    status_store = app.state.store if token else None
    api_path = f"contents/{quote(path, safe='/')}" if path else "readme"
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
        response = await github_get(
            client,
            f"https://api.github.com/repos/{owner}/{repo_name}/{api_path}",
            headers,
            store=status_store,
        )
        raise_for_github_rate_limit(response)
        document = github_content_document(response)
        if document:
            return document

        branches = await github_readme_branches(
            client,
            owner,
            repo_name,
            headers,
            store=status_store,
        )
        candidates = (path,) if path else README_CANDIDATES
        for branch in branches:
            for candidate in candidates:
                raw_url = (
                    "https://raw.githubusercontent.com/"
                    f"{owner}/{repo_name}/{quote(branch, safe='')}/{quote(candidate, safe='/')}"
                )
                raw_response = await client.get(
                    raw_url,
                    headers={"accept": "text/plain", "user-agent": "astrbot-community-plugins"},
                )
                if raw_response.status_code != 200:
                    continue
                content = github_response_text(raw_response)
                if content:
                    return build_plugin_readme_document(content, raw_url)
    return None


def github_content_document(response: Any) -> dict[str, Any] | None:
    if int(getattr(response, "status_code", 0) or 0) != 200:
        return None
    data = response.json()
    if not isinstance(data, dict) or data.get("type") not in {None, "file"}:
        return None
    content = str(data.get("content") or "")
    if content and str(data.get("encoding") or "base64").lower() == "base64":
        try:
            decoded = base64.b64decode(re.sub(r"\s+", "", content)).decode(
                "utf-8",
                errors="replace",
            )
        except (ValueError, TypeError):
            decoded = ""
        if decoded and len(decoded.encode("utf-8")) <= README_MAX_CONTENT_BYTES:
            source_url = str(data.get("download_url") or data.get("html_url") or "")
            return build_plugin_readme_document(decoded, source_url)
    return None


async def github_readme_branches(
    client: httpx.AsyncClient,
    owner: str,
    repo_name: str,
    headers: dict[str, str],
    *,
    store: Any | None,
) -> list[str]:
    response = await github_get(
        client,
        f"https://api.github.com/repos/{owner}/{repo_name}",
        headers,
        store=store,
    )
    raise_for_github_rate_limit(response)
    default_branch = ""
    if response.status_code == 200:
        data = response.json()
        if isinstance(data, dict):
            default_branch = str(data.get("default_branch") or "").strip()
    return list(dict.fromkeys(branch for branch in (default_branch, "main", "master") if branch))


def github_response_text(response: Any) -> str:
    content = bytes(getattr(response, "content", b"") or b"")
    if not content or len(content) > README_MAX_CONTENT_BYTES:
        return ""
    return content.decode("utf-8", errors="replace")


def build_plugin_readme_document(content: str, source_url: str) -> dict[str, Any]:
    return {
        "content": content,
        "source_url": source_url,
        "fetched_at": isoformat_utc(datetime.now(UTC)),
        "cached": False,
    }


async def fetch_plugin_changelog_file(
    app: FastAPI,
    plugin: Mapping[str, Any],
) -> dict[str, Any] | None:
    raw_repo = str(plugin.get("repo") or "").strip()
    try:
        ref = parse_repository_ref(raw_repo)
    except GitSourceError:
        return None
    settings = await runtime_settings_for_app(app)
    hint = extract_changelog_filename_hint(plugin.get("changelog_url"))
    if ref.provider in THIRD_PARTY_PROVIDERS:
        adapter = _git_adapter_for(app, settings, ref.provider)
        try:
            return await adapter.fetch_changelog_document(ref, preferred_path=hint)
        except GitSourceError as exc:
            raise GithubMetadataError(exc.message, exc.status_code) from exc

    match = GITHUB_REPO_PATTERN.fullmatch(ref.repo_url)
    if not match:
        return None
    owner = match.group("owner")
    repo_name = match.group("repo")
    runtime_config = await load_system_options(app.state.store)
    token_statuses = parse_github_api_token_statuses(
        runtime_config.get("GITHUB_API_TOKEN_STATUS", "")
    )
    token = next_system_github_api_token(app, settings, token_statuses)
    headers = github_api_headers(settings=settings, token=token, token_statuses=token_statuses)
    status_store = app.state.store if token else None
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
        filename = hint
        if not filename:
            entries = await fetch_github_repo_directory(
                client,
                owner,
                repo_name,
                "",
                headers,
                store=status_store,
            )
            if entries is None:
                return None
            file_names = [
                str(entry.get("name") or "")
                for entry in entries
                if entry.get("type") == "file" and entry.get("name")
            ]
            filename = match_changelog_filename(file_names) or ""
        if not filename:
            return None

        response = await github_get(
            client,
            f"https://api.github.com/repos/{owner}/{repo_name}/contents/{quote(filename, safe='/')}",
            headers,
            store=status_store,
        )
        raise_for_github_rate_limit(response)
        document = github_content_document(response)
        if document:
            return {**document, "file_path": filename}

        branches = await github_readme_branches(
            client,
            owner,
            repo_name,
            headers,
            store=status_store,
        )
        for branch in branches:
            raw_url = (
                "https://raw.githubusercontent.com/"
                f"{owner}/{repo_name}/{quote(branch, safe='')}/{quote(filename, safe='/')}"
            )
            raw_response = await client.get(
                raw_url,
                headers={"accept": "text/plain", "user-agent": "astrbot-community-plugins"},
            )
            if raw_response.status_code != 200:
                continue
            content = github_response_text(raw_response)
            if content:
                return {
                    **build_plugin_readme_document(content, raw_url),
                    "file_path": filename,
                }
    return None


async def fetch_plugin_releases(
    app: FastAPI,
    plugin: Mapping[str, Any],
    *,
    limit: int = MAX_RELEASES_LIMIT,
) -> list[dict[str, Any]]:
    raw_repo = str(plugin.get("repo") or "").strip()
    try:
        ref = parse_repository_ref(raw_repo)
    except GitSourceError:
        return []
    settings = await runtime_settings_for_app(app)
    clamped = max(1, min(int(limit), MAX_RELEASES_LIMIT))
    if ref.provider in THIRD_PARTY_PROVIDERS:
        adapter = _git_adapter_for(app, settings, ref.provider)
        try:
            return await adapter.fetch_releases(ref, limit=clamped)
        except GitSourceError as exc:
            raise GithubMetadataError(exc.message, exc.status_code) from exc

    match = GITHUB_REPO_PATTERN.fullmatch(ref.repo_url)
    if not match:
        return []
    owner = match.group("owner")
    repo_name = match.group("repo")
    runtime_config = await load_system_options(app.state.store)
    token_statuses = parse_github_api_token_statuses(
        runtime_config.get("GITHUB_API_TOKEN_STATUS", "")
    )
    token = next_system_github_api_token(app, settings, token_statuses)
    headers = github_api_headers(settings=settings, token=token, token_statuses=token_statuses)
    status_store = app.state.store if token else None
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
        response = await github_get(
            client,
            f"https://api.github.com/repos/{owner}/{repo_name}/releases?per_page={clamped}",
            headers,
            store=status_store,
        )
        raise_for_github_rate_limit(response)
        if response.status_code == 404:
            return []
        if response.status_code != 200:
            raise GithubMetadataError("GitHub releases fetch failed", 502)
        payload = response.json()
        if not isinstance(payload, list):
            return []
        items: list[dict[str, Any]] = []
        for entry in payload[:clamped]:
            if not isinstance(entry, dict):
                continue
            tag_name = str(entry.get("tag_name") or "").strip()
            fallback_url = (
                f"https://github.com/{quote(owner, safe='')}/{quote(repo_name, safe='')}"
                f"/releases/tag/{quote(tag_name, safe='')}"
                if tag_name
                else ""
            )
            normalized = normalize_release_entry(
                tag_name=tag_name,
                name=entry.get("name"),
                body=entry.get("body"),
                prerelease=entry.get("prerelease"),
                draft=entry.get("draft"),
                published_at=entry.get("published_at") or entry.get("created_at"),
                html_url=entry.get("html_url"),
                fallback_url=fallback_url,
                commit_sha=entry.get("target_commitish"),
                provider="github",
            )
            if normalized is not None:
                items.append(normalized)
        return items


MISSING_ROOT_MAIN_MESSAGE = "仓库根目录缺少 main.py，请补齐插件入口文件后重试"
ROOT_MAIN_UNAVAILABLE_MESSAGE = "无法校验仓库根目录入口文件 main.py，请稍后重试"


def _require_root_main_py(has_main: bool | None) -> None:
    if has_main is False:
        raise GithubMetadataError(MISSING_ROOT_MAIN_MESSAGE, 400)
    if has_main is not True:
        raise GithubMetadataError(ROOT_MAIN_UNAVAILABLE_MESSAGE, 502)


def _has_root_main_py(entries: list[dict[str, Any]]) -> bool:
    return any(entry.get("type") == "file" and entry.get("name") == "main.py" for entry in entries)


async def fetch_plugin_submission_metadata_preview(
    repo: str,
    settings: Settings,
    user: dict[str, Any],
    store: Any | None = None,
    strict: bool = False,
    app: FastAPI | None = None,
) -> dict[str, Any]:
    ref = validate_git_repo(repo)
    metadata = None
    has_main = None
    if settings.github_metadata_sync_enabled and ref.provider in THIRD_PARTY_PROVIDERS:
        adapter = _git_adapter_for(app, settings, ref.provider)
        access_token = await _optional_provider_access_token(
            store, settings, user, ref.provider, adapter
        )
        try:
            metadata = await adapter.fetch_repository_metadata(ref, access_token=access_token)
        except GitSourceError as exc:
            raise GithubMetadataError(exc.message, exc.status_code) from exc
        except ValueError as exc:
            raise GithubMetadataError("无法读取仓库元数据，请稍后重试", 502) from exc
        has_main = metadata.get("_has_root_main_py")
    elif settings.github_metadata_sync_enabled:
        owner, repo_name = ref.owner, ref.repo_name
        runtime_config = await load_system_options(store) if store else {}
        token_statuses = parse_github_api_token_statuses(
            runtime_config.get("GITHUB_API_TOKEN_STATUS", "")
        )
        installation_token = await optional_installation_token(
            store,
            settings,
            ref.repo_url,
            transport=getattr(app.state, "github_app_transport", None) if app else None,
        )
        headers = github_api_headers(user, settings, installation_token, token_statuses)
        uses_site_token = github_token_from_headers(headers) in parse_github_api_tokens(
            settings.github_api_token
        )
        status_store = store if uses_site_token else None
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
                metadata = await fetch_github_plugin_metadata_files(
                    client, owner, repo_name, headers, store=status_store
                )
                root_entries = None
                # Avoid a second request for incomplete form prefills.
                if strict or all((metadata or {}).get(key) for key in ("name", "author", "desc")):
                    try:
                        root_entries = await fetch_github_repo_directory(
                            client, owner, repo_name, "", headers, store=status_store
                        )
                    except (httpx.HTTPError, GithubMetadataError, ValueError) as exc:
                        LOGGER.info(
                            "GitHub root directory unavailable for %s/%s: %s",
                            owner,
                            repo_name,
                            type(exc).__name__,
                        )
        except (httpx.HTTPError, ValueError) as exc:
            raise GithubMetadataError("GitHub metadata fetch failed", 502) from exc
        if root_entries is not None:
            has_main = _has_root_main_py(root_entries)

    preview = build_plugin_submission_metadata_preview(
        ref.owner, ref.repo_name, metadata=metadata, settings=settings, repo_url=ref.repo_url
    )
    if not strict and isinstance(has_main, bool):
        preview["has_root_main_py"] = has_main
    if strict:
        if settings.github_metadata_sync_enabled:
            _require_root_main_py(has_main)
        required_fields = {
            "name": "插件名",
            "desc": "插件简介",
            "author": "作者",
            "repo": "仓库地址",
        }
        missing = [label for field, label in required_fields.items() if not preview.get(field)]
        if missing:
            raise GithubMetadataError(
                f"元数据缺少必填字段：{'、'.join(missing)}，请完善 metadata.yaml 后重试",
                400,
            )
    return preview


def _apply_version_timestamp_lookup(
    payload: dict[str, Any],
    *,
    lookup: VersionTimestampLookup,
    fetched_version: str,
    previous_version: str,
    force: bool,
) -> None:
    if lookup.timestamp and (
        lookup.definitive or force or fetched_version != previous_version.strip()
    ):
        payload["version_updated_at"] = lookup.timestamp
    if lookup.definitive and fetched_version:
        payload["version_updated_at_calibrated_version"] = fetched_version


async def fetch_plugin_github_metadata(
    repo: str,
    settings: Settings,
    user: dict[str, Any] | None = None,
    *,
    token: str = "",
    store: Any | None = None,
    app: FastAPI | None = None,
    capture_source: bool = False,
    previous_version: str = "",
    calibrated_version: str = "",
    resolve_version_timestamp: bool = False,
    require_metadata_response: bool = False,
) -> dict[str, Any]:
    if not settings.github_metadata_sync_enabled:
        return {}
    ref = validate_git_repo(repo)
    if ref.provider in THIRD_PARTY_PROVIDERS:
        adapter = _git_adapter_for(app, settings, ref.provider)
        access_token = (
            ""
            if capture_source
            else await _optional_provider_access_token(store, settings, user, ref.provider, adapter)
        )
        try:
            target = None
            if capture_source:
                try:
                    source = await adapter.resolve_archive_source(ref)
                    target = ReviewSource.from_git(source)
                except GitSourceError as exc:
                    LOGGER.info(
                        "Deferring %s commit resolution for %s: %s",
                        ref.provider,
                        ref.repo_url,
                        exc.code,
                    )
            raw_meta = await adapter.fetch_repository_metadata(
                ref, access_token=access_token, metadata_ref=target.commit_sha if target else ""
            )
        except GitSourceError as exc:
            raise GithubMetadataError(exc.message, exc.status_code) from exc
        except ValueError as exc:
            raise GithubMetadataError("无法读取仓库元数据，请稍后重试", 502) from exc
        if not raw_meta:
            return {}
        metadata_filename = str(raw_meta.get("_metadata_filename") or "")
        default_branch = str(raw_meta.get("_default_branch") or "")
        metadata_payload: dict[str, Any] = {
            "stars": int(raw_meta.get("stars") or 0),
            "updated_at": str(raw_meta.get("updated_at") or ""),
            "repo_provider": ref.provider,
            "normalized_repo": ref.normalized_repo,
            "_has_root_main_py": raw_meta.get("_has_root_main_py"),
        }
        if target and target.repo_external_id == str(raw_meta.get("repo_external_id") or ""):
            metadata_payload["_review_source"] = target
        if raw_meta.get("repo_external_id"):
            metadata_payload["repo_external_id"] = str(raw_meta["repo_external_id"])
        for field in PLUGIN_METADATA_SYNC_FIELDS:
            value = normalize_plugin_metadata_field(field, raw_meta.get(field))
            if has_metadata_value(value):
                metadata_payload[field] = value
        for extra_key in ("logo", "readme_url", "changelog_url", "i18n"):
            if extra_key in raw_meta:
                metadata_payload[extra_key] = raw_meta[extra_key]
        if metadata_yaml_fields_present(raw_meta):
            metadata_payload.update(normalize_plugin_credits(raw_meta))
        fetched_version = str(metadata_payload.get("version") or "").strip()
        if metadata_filename and should_resolve_version_timestamp(
            fetched_version,
            previous_version=previous_version,
            calibrated_version=calibrated_version,
            force=resolve_version_timestamp,
        ):
            lookup = await adapter.resolve_metadata_version_updated_at(
                ref,
                filename=metadata_filename,
                version=fetched_version,
                target_ref=(target.commit_sha if target else "") or default_branch,
                access_token=access_token,
            )
            _apply_version_timestamp_lookup(
                metadata_payload,
                lookup=lookup,
                fetched_version=fetched_version,
                previous_version=previous_version,
                force=resolve_version_timestamp,
            )
        return metadata_payload

    owner = ref.owner
    repo_name = ref.repo_name
    runtime_config = await load_system_options(store) if store else {}
    token_statuses = parse_github_api_token_statuses(
        runtime_config.get("GITHUB_API_TOKEN_STATUS", "")
    )
    installation_token = await optional_installation_token(
        store,
        settings,
        ref.repo_url,
        transport=getattr(app.state, "github_app_transport", None) if app else None,
    )
    headers = github_api_headers(user, settings, installation_token or token, token_statuses)
    uses_site_token = github_token_from_headers(headers) in parse_github_api_tokens(
        settings.github_api_token
    )
    status_store = store if uses_site_token else None
    source_headers = (
        headers
        if installation_token or uses_site_token
        else github_api_headers(settings=settings, token_statuses=token_statuses)
    )
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            repository = await fetch_github_repository(
                client,
                owner,
                repo_name,
                headers,
                store=status_store,
            )
            if (
                not repository
                or repository.get("private")
                or (installation_token and repository.get("private") is not False)
            ):
                return {}
            default_branch = str(repository.get("default_branch") or "main").strip() or "main"
            branch = ReviewSource(
                ref.normalized_repo,
                "default_branch",
                default_branch,
                repo_external_id=str(repository.get("id") or ""),
            )
            if capture_source:
                branch = await _observe_github_commit(client, branch, source_headers, store)
            metadata_ref = (branch.commit_sha or default_branch) if capture_source else ""
            metadata_files, metadata_filename = await _fetch_github_plugin_metadata_file_with_name(
                client,
                owner,
                repo_name,
                headers,
                store=status_store,
                ref=metadata_ref,
            )
            metadata_ready = metadata_files is not None
            if require_metadata_response and not metadata_ready:
                raise GithubMetadataError("无法读取仓库元数据，请稍后重试", 502)
            metadata = metadata_files or {}
            review_source = None
            if capture_source and metadata.get("version"):
                review_source = await _observe_github_version(
                    client, branch, str(metadata["version"]), source_headers, store
                )
            root_entries = await fetch_github_repo_directory(
                client,
                owner,
                repo_name,
                "",
                headers,
                store=status_store,
            )
            root_updates: dict[str, Any] = {}
            if root_entries is not None:
                root_updates["_has_root_main_py"] = _has_root_main_py(root_entries)
                root_updates["logo"] = github_root_file_raw_url(
                    owner,
                    repo_name,
                    default_branch,
                    root_entries,
                    ("logo.png",),
                )
                root_updates["readme_url"] = github_root_file_raw_url(
                    owner,
                    repo_name,
                    default_branch,
                    root_entries,
                    README_CANDIDATES,
                    fallback_lower_names=("readme.md", "readme"),
                )
                root_updates["changelog_url"] = github_root_file_raw_url(
                    owner,
                    repo_name,
                    default_branch,
                    root_entries,
                    CHANGELOG_CANDIDATES,
                    fallback_lower_names=("changelog.md", "changelog"),
                )
                has_astrbot_plugin_dir = any(
                    entry.get("type") == "dir" and entry.get("name") == ".astrbot-plugin"
                    for entry in root_entries
                )
                i18n = (
                    await fetch_github_plugin_i18n(
                        client,
                        owner,
                        repo_name,
                        headers,
                        store=status_store,
                    )
                    if has_astrbot_plugin_dir
                    else {}
                )
                if i18n is not None:
                    root_updates["i18n"] = i18n
            else:
                fallback_logo = await fetch_github_plugin_logo_url(
                    client,
                    owner,
                    repo_name,
                    default_branch,
                    headers,
                    store=status_store,
                )
                if fallback_logo:
                    root_updates["logo"] = fallback_logo
            fetched_version = str(
                normalize_plugin_metadata_field("version", metadata.get("version")) or ""
            ).strip()
            version_lookup = VersionTimestampLookup()
            if (
                metadata_ready
                and metadata_filename
                and should_resolve_version_timestamp(
                    fetched_version,
                    previous_version=previous_version,
                    calibrated_version=calibrated_version,
                    force=resolve_version_timestamp,
                )
            ):
                version_lookup = await resolve_github_metadata_version_updated_at(
                    client,
                    owner,
                    repo_name,
                    metadata_filename,
                    fetched_version,
                    headers,
                    target_ref=metadata_ref or default_branch,
                    store=status_store,
                )
    except (httpx.HTTPError, ValueError) as exc:
        raise GithubMetadataError("GitHub metadata fetch failed", 502) from exc
    payload: dict[str, Any] = {
        "stars": int(repository.get("stargazers_count") or 0),
        "updated_at": repository.get("updated_at") or "",
    }
    for field in PLUGIN_METADATA_SYNC_FIELDS:
        value = normalize_plugin_metadata_field(field, metadata.get(field))
        if has_metadata_value(value):
            payload[field] = value
    if review_source:
        payload["_review_source"] = review_source
    payload.update(root_updates)
    if metadata_ready:
        payload.update(normalize_plugin_credits(metadata))
    _apply_version_timestamp_lookup(
        payload,
        lookup=version_lookup,
        fetched_version=str(payload.get("version") or "").strip(),
        previous_version=previous_version,
        force=resolve_version_timestamp,
    )
    return payload


async def fetch_github_repository(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    headers: dict[str, str],
    store: Any | None = None,
) -> dict[str, Any]:
    response = await github_get(
        client,
        f"https://api.github.com/repos/{owner}/{repo}",
        headers,
        store=store,
    )
    raise_for_github_rate_limit(response)
    if response.status_code != 200:
        return {}
    data = response.json()
    return data if isinstance(data, dict) else {}


async def github_get(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    store: Any | None = None,
) -> httpx.Response:
    response = await client.get(url, headers=headers)
    token = github_token_from_headers(headers)
    if store and token:
        await record_github_api_token_response(store, token, response)
    if github_response_allows_public_fallback(response) and token:
        return await client.get(url, headers=github_public_headers())
    return response


def github_token_from_headers(headers: dict[str, str]) -> str:
    authorization = str(headers.get("authorization") or "")
    if not authorization.lower().startswith("bearer "):
        return ""
    return authorization.split(" ", 1)[1].strip()


def github_response_allows_public_fallback(response: Any) -> bool:
    return response.status_code in {401, 403}


def github_api_token_status_from_response(response: Any) -> dict[str, Any] | None:
    status_code = int(getattr(response, "status_code", 0) or 0)
    if status_code not in {401, 403, 429}:
        return None
    rate_limited = is_github_rate_limit_response(response)
    if status_code == 429 or rate_limited:
        retry_after_seconds, reset_at = github_retry_after(response)
        return {
            "disabled": False,
            "status": "rate_limited",
            "error_code": status_code,
            "error_message": github_response_message(response) or GITHUB_RATE_LIMIT_MESSAGE,
            "retry_after_seconds": retry_after_seconds,
            "reset_at": reset_at,
            "checked_at": isoformat_utc(datetime.now(UTC)),
        }
    if status_code in {401, 403}:
        return {
            "disabled": True,
            "status": "disabled",
            "error_code": status_code,
            "error_message": github_response_message(response) or "GitHub API token rejected",
            "checked_at": isoformat_utc(datetime.now(UTC)),
        }
    return None


def github_retry_after(response: Any) -> tuple[int, str]:
    headers = getattr(response, "headers", {}) or {}
    retry_after = parse_positive_int(headers.get("retry-after"))
    if retry_after:
        return retry_after, ""
    reset_epoch = parse_positive_int(headers.get("x-ratelimit-reset"))
    if not reset_epoch:
        return 0, ""
    reset_at = datetime.fromtimestamp(reset_epoch, UTC)
    seconds = max(0, int((reset_at - datetime.now(UTC)).total_seconds()))
    return seconds, isoformat_utc(reset_at)


def parse_positive_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, number)


async def record_github_api_token_response(store: Any, token: str, response: Any) -> None:
    status = github_api_token_status_from_response(response)
    if not status:
        return
    runtime_config = await load_system_options(store)
    token_pool = runtime_config.get("GITHUB_API_TOKEN", "")
    if token not in parse_github_api_tokens(token_pool):
        return
    await save_github_api_token_status(
        store,
        token_pool,
        token,
        status,
        status_value=runtime_config.get("GITHUB_API_TOKEN_STATUS", ""),
    )


async def verify_github_api_token(store: Any, token_value: str, token: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            response = await client.get(
                "https://api.github.com/rate_limit",
                headers=github_api_headers(token=token),
            )
        status = github_api_token_verification_status(response)
    except httpx.HTTPError as exc:
        status = {
            "disabled": False,
            "status": "error",
            "error_code": 0,
            "error_message": str(exc)[:200] or "GitHub API verification failed",
            "retry_after_seconds": 0,
            "reset_at": "",
            "checked_at": isoformat_utc(datetime.now(UTC)),
        }
    await save_github_api_token_status(store, token_value, token, status)


def github_api_token_verification_status(response: Any) -> dict[str, Any]:
    mapped = github_api_token_status_from_response(response)
    if mapped:
        return mapped
    status_code = int(getattr(response, "status_code", 0) or 0)
    checked_at = isoformat_utc(datetime.now(UTC))
    if 200 <= status_code < 400:
        return {
            "disabled": False,
            "status": "active",
            "error_code": 0,
            "error_message": "",
            "retry_after_seconds": 0,
            "reset_at": "",
            "checked_at": checked_at,
        }
    return {
        "disabled": False,
        "status": "error",
        "error_code": status_code,
        "error_message": github_response_message(response) or "GitHub API verification failed",
        "retry_after_seconds": 0,
        "reset_at": "",
        "checked_at": checked_at,
    }


async def save_github_api_token_status(
    store: Any,
    token_value: str,
    token: str,
    status: dict[str, Any],
    *,
    status_value: str | None = None,
) -> None:
    if token not in parse_github_api_tokens(token_value):
        return
    if status_value is None:
        runtime_config = await load_system_options(store)
        status_value = runtime_config.get("GITHUB_API_TOKEN_STATUS", "")
    statuses = clean_github_api_token_statuses(token_value, status_value)
    statuses[github_api_token_hash(token)] = status
    await save_system_options_to_store(
        store,
        {"GITHUB_API_TOKEN_STATUS": serialize_github_api_token_statuses(statuses)},
    )


async def _fetch_github_plugin_metadata_file_with_name(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    headers: dict[str, str],
    store: Any | None = None,
    *,
    ref: str = "",
) -> tuple[dict[str, Any] | None, str]:
    saw_transient = False
    for filename in METADATA_HISTORY_FILENAMES:
        response = await github_get(
            client,
            f"https://api.github.com/repos/{owner}/{repo}/contents/{filename}"
            + ("?" + urlencode({"ref": ref}) if ref else ""),
            headers,
            store=store,
        )
        raise_for_github_rate_limit(response)
        if response.status_code == 200:
            data = response.json()
            content = data.get("content") if isinstance(data, dict) else ""
            if not isinstance(content, str) or not content:
                continue
            try:
                text = base64.b64decode(content).decode("utf-8", errors="replace")
            except (ValueError, TypeError):
                continue
            return parse_plugin_metadata_yaml(text), filename
        if response.status_code != 404:
            saw_transient = True
    if saw_transient:
        return None, ""
    return {}, ""


async def fetch_github_plugin_metadata_files(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    headers: dict[str, str],
    store: Any | None = None,
    *,
    ref: str = "",
) -> dict[str, Any] | None:
    parsed, _ = await _fetch_github_plugin_metadata_file_with_name(
        client,
        owner,
        repo,
        headers,
        store=store,
        ref=ref,
    )
    return parsed


async def resolve_github_metadata_version_updated_at(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    filename: str,
    version: str,
    headers: dict[str, str],
    *,
    target_ref: str = "",
    store: Any | None = None,
) -> VersionTimestampLookup:
    if filename not in METADATA_HISTORY_FILENAMES or not version.strip():
        return VersionTimestampLookup(timestamp="", definitive=False)
    query: dict[str, Any] = {
        "path": filename,
        "per_page": MAX_VERSION_HISTORY_COMMITS,
    }
    if target_ref:
        query["sha"] = target_ref
    commits_url = f"https://api.github.com/repos/{owner}/{repo}/commits?{urlencode(query)}"
    try:
        response = await github_get(client, commits_url, headers, store=store)
    except httpx.HTTPError:
        return VersionTimestampLookup(timestamp="", definitive=False)
    if response.status_code != 200:
        return VersionTimestampLookup(timestamp="", definitive=False)
    try:
        data = response.json()
    except ValueError:
        return VersionTimestampLookup(timestamp="", definitive=False)
    commits = parse_git_commit_entries(data)

    async def _fetch_at_commit(sha: str) -> FileAtCommitResult:
        raw_url = (
            "https://raw.githubusercontent.com/"
            f"{owner}/{repo}/{quote(sha, safe='')}/{quote(filename, safe='/')}"
        )
        try:
            raw_response = await client.get(
                raw_url,
                headers={"accept": "text/plain", "user-agent": "astrbot-community-plugins"},
            )
        except httpx.HTTPError:
            return FileAtCommitResult(FileAtCommitStatus.TRANSIENT_ERROR)
        if raw_response.status_code == 404:
            return FileAtCommitResult(FileAtCommitStatus.NOT_FOUND)
        if raw_response.status_code != 200:
            return FileAtCommitResult(FileAtCommitStatus.TRANSIENT_ERROR)
        return FileAtCommitResult(FileAtCommitStatus.FOUND, raw_response.text)

    return await resolve_version_change_timestamp(version, commits, _fetch_at_commit)


async def fetch_github_repo_directory(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    path: str,
    headers: dict[str, str],
    store: Any | None = None,
    *,
    not_found_as_empty: bool = False,
) -> list[dict[str, Any]] | None:
    suffix = f"/{quote(path.strip('/'), safe='/')}" if path.strip("/") else ""
    response = await github_get(
        client,
        f"https://api.github.com/repos/{owner}/{repo}/contents{suffix}",
        headers,
        store=store,
    )
    raise_for_github_rate_limit(response)
    if response.status_code == 404 and not_found_as_empty:
        return []
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, list):
        return [] if not_found_as_empty else None
    return data if all(isinstance(entry, dict) for entry in data) else None


def github_raw_file_url(owner: str, repo: str, default_branch: str, filename: str) -> str:
    branch = quote(default_branch.strip() or "main", safe="/")
    path = quote(filename.lstrip("/"), safe="/")
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"


def github_root_file_raw_url(
    owner: str,
    repo: str,
    default_branch: str,
    entries: list[dict[str, Any]],
    candidates: tuple[str, ...],
    *,
    fallback_lower_names: tuple[str, ...] = (),
) -> str:
    files = {
        str(entry.get("name") or ""): str(entry.get("name") or "")
        for entry in entries
        if entry.get("type") == "file" and entry.get("name")
    }
    for candidate in candidates:
        if candidate in files:
            return github_raw_file_url(owner, repo, default_branch, files[candidate])
    if fallback_lower_names:
        lower_files = {name.lower(): name for name in files}
        for lower_name in fallback_lower_names:
            if lower_name in lower_files:
                return github_raw_file_url(owner, repo, default_branch, lower_files[lower_name])
    return ""


async def fetch_github_plugin_i18n(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    headers: dict[str, str],
    store: Any | None = None,
) -> dict[str, dict[str, dict[str, str]]] | None:
    entries = await fetch_github_repo_directory(
        client,
        owner,
        repo,
        ".astrbot-plugin/i18n",
        headers,
        store=store,
        not_found_as_empty=True,
    )
    if entries is None:
        return None
    if not entries:
        return {}
    raw_i18n: dict[str, Any] = {}
    fetched = 0
    for entry in sorted(entries, key=lambda item: str(item.get("name") or "")):
        if fetched >= PLUGIN_I18N_MAX_FILES:
            break
        if entry.get("type") != "file":
            continue
        filename = str(entry.get("name") or "")
        if not filename.lower().endswith(".json"):
            continue
        locale = filename[:-5]
        if not PLUGIN_I18N_LOCALE_PATTERN.fullmatch(locale):
            continue
        if parse_int(entry.get("size"), 0) > PLUGIN_I18N_MAX_BYTES:
            continue
        fetched += 1
        response = await github_get(
            client,
            f"https://api.github.com/repos/{owner}/{repo}/contents/.astrbot-plugin/i18n/{quote(filename, safe='')}",
            headers,
            store=store,
        )
        raise_for_github_rate_limit(response)
        if response.status_code == 404:
            continue
        if response.status_code != 200:
            return None
        data = response.json()
        content = data.get("content") if isinstance(data, dict) else ""
        if not isinstance(content, str) or not content:
            continue
        try:
            raw_bytes = base64.b64decode(re.sub(r"\s+", "", content))
            if len(raw_bytes) > PLUGIN_I18N_MAX_BYTES:
                continue
            parsed = json.loads(raw_bytes.decode("utf-8-sig"))
        except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
            continue
        if isinstance(parsed, dict):
            raw_i18n[locale] = parsed
    return normalize_plugin_i18n(raw_i18n)


def normalize_plugin_i18n(value: Any) -> dict[str, dict[str, dict[str, str]]]:
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, dict[str, dict[str, str]]] = {}
    for raw_locale, locale_data in value.items():
        locale = str(raw_locale or "").strip()
        if not PLUGIN_I18N_LOCALE_PATTERN.fullmatch(locale) or not isinstance(locale_data, dict):
            continue
        raw_metadata = locale_data.get("metadata")
        if not isinstance(raw_metadata, dict):
            continue
        metadata_entry = {
            field: raw_metadata[field].strip()
            for field in PLUGIN_I18N_METADATA_FIELDS
            if isinstance(raw_metadata.get(field), str) and raw_metadata[field].strip()
        }
        if metadata_entry:
            normalized[locale] = {"metadata": metadata_entry}
    return dict(sorted(normalized.items()))


async def fetch_github_plugin_logo_url(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    default_branch: str,
    headers: dict[str, str],
    store: Any | None = None,
) -> str:
    response = await github_get(
        client,
        f"https://api.github.com/repos/{owner}/{repo}/contents/logo.png",
        headers,
        store=store,
    )
    raise_for_github_rate_limit(response)
    if response.status_code == 200:
        return github_raw_file_url(owner, repo, default_branch, "logo.png")
    return ""


def build_plugin_submission_metadata_preview(
    owner: str,
    repo_name: str,
    *,
    metadata: dict[str, Any] | None = None,
    settings: Settings | None = None,
    repo_url: str = "",
) -> dict[str, Any]:
    metadata = metadata or {}
    # Repository identity comes from OAuth selection; editable metadata comes only from the file.
    payload: dict[str, Any] = {"repo": repo_url or f"https://github.com/{owner}/{repo_name}"}
    for field in (
        "name",
        "display_name",
        "desc",
        "short_desc",
        "author",
        "social_link",
        "category",
    ):
        value = metadata.get(field)
        if isinstance(value, str) and value.strip():
            payload[field] = (
                normalize_plugin_category(value) if field == "category" else value.strip()
            )
    tags = normalize_plugin_metadata_field("tags", metadata.get("tags"))
    if has_metadata_value(tags):
        payload["tags"] = limit_plugin_tags(tags, settings)
    return payload


def limit_plugin_tags(value: Any, settings: Settings | None = None) -> list[str]:
    if not isinstance(value, list):
        return []
    max_tags = effective_max_plugin_tags(settings)
    tags = [str(tag).strip() for tag in value if str(tag).strip()]
    return list(dict.fromkeys(tags))[:max_tags]


def raise_for_github_rate_limit(response: Any) -> None:
    if is_github_rate_limit_response(response):
        raise GithubMetadataError(GITHUB_RATE_LIMIT_MESSAGE, 429)


def is_github_rate_limit_response(response: Any) -> bool:
    if response.status_code not in {403, 429}:
        return False
    headers = getattr(response, "headers", {}) or {}
    message = github_response_message(response).lower()
    return headers.get("x-ratelimit-remaining") == "0" or "rate limit" in message


def github_response_message(response: Any) -> str:
    try:
        data = response.json()
    except Exception:
        return ""
    if isinstance(data, dict):
        return str(data.get("message") or "")
    return ""


def metadata_yaml_fields_present(raw_meta: dict[str, Any]) -> bool:
    for key in (*PLUGIN_METADATA_SYNC_FIELDS, "contributors", "links", "version"):
        if key in raw_meta:
            return True
    return False


def normalize_plugin_metadata_field(field: str, value: Any) -> Any:
    if field not in {"tags", "support_platforms"} and not isinstance(value, str):
        return ""
    if field == "name":
        name = value.strip()
        return name if is_valid_plugin_name(name) else ""
    if field == "author":
        cleaned = value.strip()
        return cleaned if is_valid_plugin_author(cleaned) else ""
    if field == "category":
        category = normalize_plugin_category(value)
        return category if category in ALLOWED_PLUGIN_CATEGORIES else ""
    if field in {"tags", "support_platforms"}:
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return []
    return value


def github_sync_success_metadata(
    settings: Settings,
    user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    interval = github_sync_interval_seconds(settings, user)
    return {
        "github_synced_at": isoformat_utc(now),
        "github_next_sync_at": isoformat_utc(now + timedelta(seconds=interval)),
        "github_refresh_interval_seconds": interval,
        "github_sync_status": "success",
        "github_sync_error": "",
    }


async def update_plugin_github_sync_failure(
    store: Any,
    plugin: dict[str, Any],
    settings: Settings,
    message: str,
    *,
    fetched_at: str = "",
) -> None:
    now = datetime.now(UTC)
    interval = github_sync_interval_seconds(settings)
    payload: dict[str, Any] = {
        "github_synced_at": isoformat_utc(now),
        "github_next_sync_at": isoformat_utc(now + timedelta(seconds=interval)),
        "github_sync_status": "error",
        "github_sync_error": message,
    }
    if fetched_at:
        payload["github_sync_fetched_at"] = fetched_at
    await resolve_optional_awaitable(
        store.update_plugin_metadata(
            plugin["id"],
            payload,
        )
    )


def github_sync_interval_seconds(
    settings: Settings,
    user: dict[str, Any] | None = None,
) -> int:
    if user and user.get("github_token"):
        return clamp_sync_interval(user.get("github_refresh_interval_seconds"))
    return clamp_sync_interval(settings.github_metadata_sync_interval_seconds)


def clamp_sync_interval(value: Any) -> int:
    try:
        seconds = int(value or 3600)
    except (TypeError, ValueError):
        seconds = 3600
    return min(max(seconds, 300), 86400)


def isoformat_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_plugin_metadata_yaml(text: str) -> dict[str, Any]:
    if not text.strip():
        return {}
    try:
        return parse_plugin_metadata_bytes(text.encode("utf-8"))
    except PrecheckError as exc:
        raise GithubMetadataError(str(exc), 400) from exc


def has_metadata_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return bool(value)
    return value is not None


def validate_setup_payload(payload: SetupConfig, *, local_storage: bool = False) -> None:
    if not payload.admin.username:
        raise error(400, "Core admin username is required")
    if len(payload.admin.password) < 8:
        raise error(400, "Core admin password must be at least 8 characters")
    if not local_storage:
        if payload.postgres is None:
            raise error(400, "PostgreSQL configuration is required")
        if not payload.postgres.host:
            raise error(400, "PostgreSQL host is required")
        if not payload.postgres.database:
            raise error(400, "PostgreSQL database is required")
        if not payload.postgres.username:
            raise error(400, "PostgreSQL username is required")
        if not payload.postgres.password:
            raise error(400, "PostgreSQL password is required")
        if payload.redis is None:
            raise error(400, "Redis configuration is required")
        if not payload.redis.host:
            raise error(400, "Redis host is required")
    if not payload.site.name:
        raise error(400, "Site name is required")
    if not payload.site.icon_url:
        raise error(400, "Site icon URL is required")
    if not is_valid_site_icon_url(payload.site.icon_url):
        raise error(400, "Site icon URL must be an absolute URL or root-relative path")


async def initialize_setup_infrastructure(
    payload: SetupConfig,
    database_url: str,
    redis_url: str,
    core_admin_password_hash: str,
) -> PgRedisMarketStore:
    assert payload.postgres is not None
    await ensure_postgres_database(payload.postgres.model_dump())
    store = PgRedisMarketStore(database_url, redis_url, session_ttl_seconds=60)
    try:
        await store.connect()
        await store.create_internal_admin(payload.admin.username, core_admin_password_hash)
        return store
    except HTTPException:
        await store.close()
        raise
    except asyncpg.PostgresError as exc:
        await store.close()
        raise error(
            400,
            f"PostgreSQL schema initialization failed: {safe_exception_message(exc)}",
        ) from exc
    except OSError as exc:
        await store.close()
        raise error(
            400, f"Infrastructure connection failed: {safe_exception_message(exc)}"
        ) from exc
    except Exception as exc:
        await store.close()
        raise error(
            400,
            f"PostgreSQL or Redis initialization failed: {safe_exception_message(exc)}",
        ) from exc


async def activate_setup_store(app: FastAPI, new_store: Any) -> None:
    if not new_store:
        await bootstrap_internal_core_admin(app)
        return

    old_store = app.state.store
    app.state.store = new_store
    app.state.storage_manager.update_settings(app.state.settings)
    app.state.storage_manager.rebind_store(new_store)
    await app.state.storage_manager.initialize()
    app.state.artifact_runtime.update_settings(app.state.settings)
    await app.state.artifact_runtime.start(new_store)
    if old_store is new_store:
        return
    close = getattr(old_store, "close", None)
    if close:
        await resolve_optional_awaitable(close())


async def close_setup_store(store: Any) -> None:
    close = getattr(store, "close", None)
    if close:
        await resolve_optional_awaitable(close())


async def ensure_postgres_database(config: dict[str, Any]) -> None:
    target_database = config["database"]
    try:
        connection = await connect_postgres_database(config, target_database)
    except asyncpg.InvalidCatalogNameError:
        await create_postgres_database(config, target_database)
        return
    except asyncpg.PostgresError as exc:
        raise error(
            400,
            f"PostgreSQL connection failed: {safe_exception_message(exc)}",
        ) from exc
    except OSError as exc:
        raise error(
            400,
            f"PostgreSQL connection failed: {safe_exception_message(exc)}",
        ) from exc
    else:
        await connection.close()


async def create_postgres_database(config: dict[str, Any], target_database: str) -> None:
    try:
        connection = await connect_postgres_database(config, POSTGRES_MAINTENANCE_DATABASE)
    except asyncpg.InvalidCatalogNameError as exc:
        raise error(
            400,
            "PostgreSQL maintenance database 'postgres' is unavailable; "
            "create the target database manually first.",
        ) from exc
    except asyncpg.PostgresError as exc:
        raise error(
            400,
            f"PostgreSQL database creation failed: {safe_exception_message(exc)}",
        ) from exc
    except OSError as exc:
        raise error(
            400,
            f"PostgreSQL database creation failed: {safe_exception_message(exc)}",
        ) from exc

    try:
        exists = await connection.fetchval(
            "SELECT 1 FROM pg_database WHERE datname = $1",
            target_database,
        )
        if not exists:
            await connection.execute(
                f"CREATE DATABASE {quote_postgres_identifier(target_database)}"
            )
    except asyncpg.DuplicateDatabaseError:
        return
    except asyncpg.PostgresError as exc:
        raise error(
            400,
            f"PostgreSQL database creation failed: {safe_exception_message(exc)}",
        ) from exc
    finally:
        await connection.close()


async def connect_postgres_database(
    config: dict[str, Any],
    database: str,
) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=config["host"],
        port=config["port"],
        user=config["username"],
        password=config["password"],
        database=database,
        ssl=config["ssl"] or None,
    )


def quote_postgres_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def safe_exception_message(exc: Exception) -> str:
    return str(exc).strip() or exc.__class__.__name__


def validate_system_settings_payload(
    payload: SystemSettingsPayload,
    runtime_config: dict[str, str],
    settings: Settings | None = None,
) -> None:
    if not payload.site.name:
        raise error(400, "Site name is required")
    if not payload.site.icon_url or not is_valid_site_icon_url(payload.site.icon_url):
        raise error(400, "Site icon URL must be an absolute URL or root-relative path")
    if not payload.site.web_url or not is_valid_public_url(payload.site.web_url):
        raise error(400, "Web URL must be http(s)")
    if payload.site.docs_url and not is_valid_public_url(payload.site.docs_url):
        raise error(400, "Documentation URL must be http(s)")
    if payload.site.contact_email and not is_valid_email(payload.site.contact_email):
        raise error(400, "Contact email is invalid")
    if payload.auth.login_agreement_enabled and not payload.auth.login_agreement_text:
        raise error(400, "Login agreement text is required when enabled")
    if payload.auth.service_terms_enabled and not payload.auth.service_terms_text:
        raise error(400, "Service terms text is required when enabled")
    if payload.auth.github_login_enabled:
        if not payload.github.client_id:
            raise error(400, "GitHub OAuth client ID is required when GitHub login is enabled")
        if not payload.github.callback_url or not is_valid_public_url(payload.github.callback_url):
            raise error(400, "GitHub callback URL must be http(s)")
        if is_local_url(payload.github.callback_url):
            raise error(400, "GitHub callback URL must use a public host")
        if is_local_url(payload.site.web_url):
            raise error(400, "Web URL must use a public host when GitHub login is enabled")
        if not settings or not settings.github_client_secret:
            raise error(
                400,
                "GitHub OAuth client secret must be configured in the deployment environment",
            )
        if len(str(settings.oauth_credential_key or "").strip()) < 16:
            raise error(
                400,
                "OAUTH_CREDENTIAL_KEY (>= 16 chars) must be configured in the deployment environment",
            )
    if payload.atomgit.api_base_url:
        try:
            normalize_atomgit_api_base(payload.atomgit.api_base_url)
        except GitSourceError as exc:
            raise error(400, exc.message) from exc
    for provider in THIRD_PARTY_PROVIDERS:
        enabled = bool(getattr(payload.auth, f"{provider}_login_enabled", False))
        if not enabled:
            continue
        provider_cfg = getattr(payload, provider)
        label = PROVIDER_LABELS[provider]
        if not provider_cfg.client_id:
            raise error(400, f"{label} OAuth client ID is required when {label} login is enabled")
        if not provider_cfg.callback_url or not is_valid_public_url(provider_cfg.callback_url):
            raise error(400, f"{label} callback URL must be http(s)")
        if is_local_url(provider_cfg.callback_url):
            raise error(400, f"{label} callback URL must use a public host")
        if is_local_url(payload.site.web_url):
            raise error(400, f"Web URL must use a public host when {label} login is enabled")
        if not settings or not getattr(settings, f"{provider}_client_secret", ""):
            raise error(
                400,
                f"{label} OAuth client secret must be configured in the deployment environment",
            )
        if len(str(settings.oauth_credential_key or "").strip()) < 16:
            raise error(
                400,
                "OAUTH_CREDENTIAL_KEY (>= 16 chars) must be configured in the deployment environment",
            )
    if payload.email.provider == "smtp":
        if not payload.email.smtp.host:
            raise error(400, "SMTP host is required when SMTP email is enabled")
        if not payload.email.smtp.from_address or not is_valid_email(
            payload.email.smtp.from_address
        ):
            raise error(400, "SMTP from address is invalid")
        smtp_auth_method = normalize_smtp_auth_method(payload.email.smtp.auth_method)
        existing_smtp_password = runtime_config.get("SMTP_PASSWORD") or (
            settings.smtp_password if settings else ""
        )
        if smtp_auth_method in {"login", "plain"} and not payload.email.smtp.username:
            raise error(400, "SMTP username is required for explicit authentication")
        if (
            smtp_auth_method != "none"
            and payload.email.smtp.username
            and not has_secret_value(payload.email.smtp.password, existing_smtp_password)
        ):
            raise error(400, "SMTP password is required when SMTP authentication is enabled")
    if payload.email.provider == "cloudflare":
        if not payload.email.cloudflare.account_id:
            raise error(400, "Cloudflare account ID is required")
        existing_cloudflare_token = runtime_config.get("CLOUDFLARE_EMAIL_API_TOKEN") or (
            settings.cloudflare_email_api_token if settings else ""
        )
        if not has_secret_value(payload.email.cloudflare.api_token, existing_cloudflare_token):
            raise error(400, "Cloudflare API token is required")
        if not payload.email.cloudflare.from_address or not is_valid_email(
            payload.email.cloudflare.from_address
        ):
            raise error(400, "Cloudflare from address is invalid")


def get_site_config(
    settings: Settings,
    runtime_config: dict[str, str] | None = None,
) -> dict[str, str]:
    if runtime_config is not None:
        return build_site_settings(settings, runtime_config)
    return {
        "name": settings.site_name,
        "icon_url": settings.site_icon_url,
        "web_url": settings.web_url,
        "subtitle": settings.site_subtitle,
        "description": settings.site_description,
        "contact_email": settings.site_contact_email,
        "docs_url": settings.site_docs_url,
    }


def get_public_auth_config(
    settings: Settings,
    runtime_config: dict[str, str] | None = None,
) -> dict[str, Any]:
    auth = (
        build_auth_settings(settings, runtime_config)
        if runtime_config is not None
        else {
            "github_login_enabled": settings.github_login_enabled,
            "gitlab_login_enabled": settings.gitlab_login_enabled,
            "gitee_login_enabled": settings.gitee_login_enabled,
            "atomgit_login_enabled": settings.atomgit_login_enabled,
            "gitea_login_enabled": settings.gitea_login_enabled,
            "public_login_enabled": settings.public_login_enabled,
            "email_registration_enabled": settings.email_registration_enabled,
            "email_verification_required": settings.email_verification_required,
            "login_agreement_enabled": settings.login_agreement_enabled,
            "login_agreement_text": settings.login_agreement_text,
            "service_terms_enabled": settings.service_terms_enabled,
            "service_terms_text": settings.service_terms_text,
        }
    )
    auth.pop("oauth_credential_key_configured", None)
    github_app = build_github_app_settings(settings, runtime_config or {})
    effective_email_provider = normalize_email_provider(
        runtime_config.get("EMAIL_PROVIDER", settings.email_provider)
        if runtime_config is not None
        else settings.email_provider
    )
    effective_settings = settings.with_updates(
        login_agreement_enabled=auth["login_agreement_enabled"],
        login_agreement_text=auth["login_agreement_text"],
        service_terms_enabled=auth["service_terms_enabled"],
        service_terms_text=auth["service_terms_text"],
    )
    return {
        **auth,
        "github_app_enabled": github_app["enabled"],
        "github_app_configured": github_app["configured"],
        "github_app_slug": github_app["slug"],
        "oauth_providers": public_oauth_providers_config(settings, runtime_config),
        "email_service_enabled": effective_email_provider != "disabled",
        "terms_revision": digest_terms(effective_settings),
    }


def resolve_market_review_config(
    settings: Settings,
    runtime_config: Mapping[str, str] | None = None,
) -> tuple[str, bool, bool]:
    """Resolve (review_mode, review_auto_approve_enabled, plugin_auto_approve_enabled)."""
    config = runtime_config or {}
    review = resolve_market_review_settings(settings, config)
    if review.explicit:
        plugin_auto = review.mode == "off"
    else:
        plugin_auto = parse_bool(
            config.get("PLUGIN_AUTO_APPROVE_ENABLED"),
            settings.plugin_auto_approve_enabled,
        )
    return review.mode, review.auto_approve_enabled, plugin_auto


def get_public_market_config(
    settings: Settings,
    runtime_config: dict[str, str] | None = None,
) -> dict[str, Any]:
    if runtime_config is not None:
        market = build_market_settings(settings, runtime_config)
        return {
            "submissions_enabled": market["submissions_enabled"],
            "comments_enabled": market["comments_enabled"],
            "likes_enabled": market["likes_enabled"],
            "review_mode": market["review_mode"],
            "review_auto_approve_enabled": market["review_auto_approve_enabled"],
            "plugin_auto_approve_enabled": market["plugin_auto_approve_enabled"],
            "max_plugin_tags": market["max_plugin_tags"],
        }
    review_mode, review_auto, plugin_auto = resolve_market_review_config(settings, {})
    return {
        "submissions_enabled": settings.market_submissions_enabled,
        "comments_enabled": settings.market_comments_enabled,
        "likes_enabled": settings.market_likes_enabled,
        "review_mode": review_mode,
        "review_auto_approve_enabled": review_auto,
        "plugin_auto_approve_enabled": plugin_auto,
        "max_plugin_tags": settings.max_plugin_tags,
    }


def digest_terms(settings: Settings) -> str:
    payload = json.dumps(
        {
            "login": settings.login_agreement_text if settings.login_agreement_enabled else "",
            "service": settings.service_terms_text if settings.service_terms_enabled else "",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def settings_config_values(settings: Settings) -> dict[str, str]:
    values = {
        "CLOUDFLARE_EMAIL_ACCOUNT_ID": settings.cloudflare_email_account_id,
        "CLOUDFLARE_EMAIL_API_TOKEN": settings.cloudflare_email_api_token,
        "CLOUDFLARE_EMAIL_FROM": settings.cloudflare_email_from,
        "CLOUDFLARE_EMAIL_FROM_NAME": settings.cloudflare_email_from_name,
        "CORE_ADMIN_PASSWORD_HASH": settings.core_admin_password_hash,
        "CORE_ADMIN_USERNAME": settings.core_admin_username,
        "DATABASE_URL": settings.database_url,
        "EMAIL_DAILY_LIMIT": str(settings.email_daily_limit),
        "EMAIL_PROVIDER": settings.email_provider,
        "EMAIL_REGISTRATION_ENABLED": serialize_bool(settings.email_registration_enabled),
        "EMAIL_VERIFICATION_DAILY_LIMIT_PER_USER": str(
            settings.email_verification_daily_limit_per_user
        ),
        "EMAIL_VERIFICATION_REQUIRED": serialize_bool(settings.email_verification_required),
        "GITHUB_ADMIN_ORG": settings.github_admin_org,
        "GITHUB_APP_ENABLED": serialize_bool(settings.github_app_enabled),
        "GITHUB_APP_ID": settings.github_app_id,
        "GITHUB_APP_SLUG": settings.github_app_slug,
        "GITHUB_APP_CLIENT_ID": settings.github_app_client_id,
        "GITHUB_APP_CALLBACK_URL": settings.github_app_callback_url,
        "GITHUB_API_TOKEN": settings.github_api_token,
        "GITHUB_CALLBACK_URL": settings.github_callback_url,
        "GITHUB_CLIENT_ID": settings.github_client_id,
        "GITHUB_CLIENT_SECRET": settings.github_client_secret,
        "GITHUB_LOGIN_ENABLED": serialize_bool(settings.github_login_enabled),
        "GITHUB_METADATA_SYNC_ENABLED": serialize_bool(settings.github_metadata_sync_enabled),
        "GITHUB_METADATA_SYNC_INTERVAL_SECONDS": str(
            settings.github_metadata_sync_interval_seconds
        ),
        "GITHUB_SCOPE": settings.github_scope,
        "GITLAB_CALLBACK_URL": settings.gitlab_callback_url,
        "GITLAB_CLIENT_ID": settings.gitlab_client_id,
        "GITLAB_LOGIN_ENABLED": serialize_bool(settings.gitlab_login_enabled),
        "GITLAB_SCOPE": settings.gitlab_scope,
        "GITEE_CALLBACK_URL": settings.gitee_callback_url,
        "GITEE_CLIENT_ID": settings.gitee_client_id,
        "GITEE_LOGIN_ENABLED": serialize_bool(settings.gitee_login_enabled),
        "GITEE_SCOPE": settings.gitee_scope,
        "ATOMGIT_API_BASE_URL": settings.atomgit_api_base_url,
        "ATOMGIT_CALLBACK_URL": settings.atomgit_callback_url,
        "ATOMGIT_CLIENT_ID": settings.atomgit_client_id,
        "ATOMGIT_LOGIN_ENABLED": serialize_bool(settings.atomgit_login_enabled),
        "ATOMGIT_SCOPE": settings.atomgit_scope,
        "GITEA_CALLBACK_URL": settings.gitea_callback_url,
        "GITEA_CLIENT_ID": settings.gitea_client_id,
        "GITEA_LOGIN_ENABLED": serialize_bool(settings.gitea_login_enabled),
        "GITEA_SCOPE": settings.gitea_scope,
        "LOGIN_AGREEMENT_ENABLED": serialize_bool(settings.login_agreement_enabled),
        "LOGIN_AGREEMENT_TEXT": settings.login_agreement_text,
        "MARKET_COMMENTS_ENABLED": serialize_bool(settings.market_comments_enabled),
        "MARKET_LIKES_ENABLED": serialize_bool(settings.market_likes_enabled),
        "MARKET_REVIEW_AUTO_APPROVE_ENABLED": serialize_bool(
            settings.market_review_auto_approve_enabled
        ),
        "MARKET_SUBMISSIONS_ENABLED": serialize_bool(settings.market_submissions_enabled),
        "MAX_PLUGIN_TAGS": str(settings.max_plugin_tags),
        "PLUGIN_AUTO_APPROVE_ENABLED": serialize_bool(settings.plugin_auto_approve_enabled),
        "PUBLIC_LOGIN_ENABLED": serialize_bool(settings.public_login_enabled),
        "REDIS_URL": settings.redis_url,
        "SERVICE_TERMS_ENABLED": serialize_bool(settings.service_terms_enabled),
        "SERVICE_TERMS_TEXT": settings.service_terms_text,
        "SITE_CONTACT_EMAIL": settings.site_contact_email,
        "SITE_DESCRIPTION": settings.site_description,
        "SITE_DOCS_URL": settings.site_docs_url,
        "SITE_ICON_URL": settings.site_icon_url,
        "SITE_NAME": settings.site_name,
        "SITE_SUBTITLE": settings.site_subtitle,
        "SMTP_AUTH_METHOD": settings.smtp_auth_method,
        "SMTP_ENCRYPTION": settings.smtp_encryption,
        "SMTP_FROM": settings.smtp_from,
        "SMTP_FROM_NAME": settings.smtp_from_name,
        "SMTP_HOST": settings.smtp_host,
        "SMTP_PASSWORD": settings.smtp_password,
        "SMTP_PORT": str(settings.smtp_port),
        "SMTP_SSL": serialize_bool(settings.smtp_encryption == "ssl_tls"),
        "SMTP_USERNAME": settings.smtp_username,
        "SMTP_VALIDATE_CERTS": serialize_bool(settings.smtp_validate_certs),
        "WEB_URL": settings.web_url,
    }
    if settings.market_review_mode_explicit:
        values["MARKET_REVIEW_MODE"] = settings.market_review_mode
    if settings.database_url:
        postgres = parse_postgres_url(settings.database_url)
        values.update(
            {
                "POSTGRES_DATABASE": str(postgres["database"]),
                "POSTGRES_HOST": str(postgres["host"]),
                "POSTGRES_PASSWORD": str(postgres["password"]),
                "POSTGRES_PORT": str(postgres["port"]),
                "POSTGRES_SSL": serialize_bool(bool(postgres["ssl"])),
                "POSTGRES_USER": str(postgres["username"]),
            }
        )
    if settings.redis_url:
        redis = parse_redis_url(settings.redis_url)
        values.update(
            {
                "REDIS_DATABASE": str(redis["database"]),
                "REDIS_HOST": str(redis["host"]),
                "REDIS_PASSWORD": str(redis["password"]),
                "REDIS_PORT": str(redis["port"]),
                "REDIS_SSL": serialize_bool(bool(redis["ssl"])),
            }
        )
    return {key: value for key, value in values.items() if value != ""}


def local_setup_env_values(
    settings: Settings,
    payload: SetupConfig,
    core_admin_password_hash: str,
) -> dict[str, str]:
    return {
        "CORE_ADMIN_PASSWORD_HASH": core_admin_password_hash,
        "CORE_ADMIN_USERNAME": payload.admin.username,
        "LOCAL_DATA_PATH": settings.local_data_path,
        "MARKET_STORAGE_MODE": "local",
    }


def setup_env_values(
    payload: SetupConfig,
    database_url: str,
    redis_url: str,
    core_admin_password_hash: str,
) -> dict[str, str]:
    assert payload.postgres is not None and payload.redis is not None
    return {
        "CORE_ADMIN_PASSWORD_HASH": core_admin_password_hash,
        "CORE_ADMIN_USERNAME": payload.admin.username,
        "DATABASE_URL": database_url,
        "POSTGRES_DATABASE": payload.postgres.database,
        "POSTGRES_HOST": payload.postgres.host,
        "POSTGRES_PASSWORD": payload.postgres.password,
        "POSTGRES_PORT": str(payload.postgres.port),
        "POSTGRES_SSL": serialize_bool(payload.postgres.ssl),
        "POSTGRES_USER": payload.postgres.username,
        "REDIS_DATABASE": str(payload.redis.database),
        "REDIS_HOST": payload.redis.host,
        "REDIS_PASSWORD": payload.redis.password,
        "REDIS_PORT": str(payload.redis.port),
        "REDIS_SSL": serialize_bool(payload.redis.ssl),
        "REDIS_URL": redis_url,
    }


def build_saved_setup_config(
    settings: Settings,
    runtime_config: dict[str, str],
) -> dict[str, Any]:
    database_url = runtime_config.get("DATABASE_URL") or settings.database_url
    redis_url = runtime_config.get("REDIS_URL") or settings.redis_url
    system_settings = build_system_settings(settings, runtime_config, include_secrets=False)
    return {
        "postgres": build_saved_postgres_config(runtime_config, database_url),
        "redis": build_saved_redis_config(runtime_config, redis_url),
        **system_settings,
    }


def build_setup_status_response(
    settings: Settings,
    runtime_config: dict[str, str],
    *,
    include_saved_setup: bool,
    redact_saved_setup: bool,
) -> dict[str, Any]:
    runtime_database_url = runtime_config.get("DATABASE_URL", "")
    runtime_redis_url = runtime_config.get("REDIS_URL", "")
    status = {
        "required": settings.is_setup_required(),
        "missing": list(settings.missing_setup_fields()),
        "storage_mode": settings.storage_mode,
        "database_configured": bool(settings.database_url or runtime_database_url),
        "redis_configured": bool(settings.redis_url or runtime_redis_url),
        "restart_required": settings_restart_required(settings, runtime_config),
    }
    if settings.is_local_storage():
        status["local_data_path"] = settings.local_data_path
    if include_saved_setup:
        saved_setup = build_saved_setup_config(settings, runtime_config)
        if redact_saved_setup:
            saved_setup = redact_setup_infrastructure(saved_setup)
        status["site"] = saved_setup["site"]
        status["saved_setup"] = saved_setup
    return status


def redact_setup_infrastructure(config: dict[str, Any]) -> dict[str, Any]:
    redacted = {
        "postgres": {**DEFAULT_POSTGRES_CONFIG},
        "redis": {**DEFAULT_REDIS_CONFIG},
        "site": {**config["site"]},
        "auth": {**config["auth"]},
        "github": redact_github_settings(config.get("github", {})),
        "github_app": config["github_app"],
        "gitlab": redact_github_settings(config.get("gitlab", {})),
        "gitee": redact_github_settings(config.get("gitee", {})),
        "atomgit": redact_github_settings(config.get("atomgit", {})),
        "gitea": redact_github_settings(config.get("gitea", {})),
        "market": redact_market_settings(config.get("market", {})),
        "email": redact_email_settings(config.get("email", {})),
    }
    return redacted


def build_system_settings(
    settings: Settings,
    runtime_config: dict[str, str],
    *,
    include_secrets: bool,
) -> dict[str, Any]:
    config = {
        "site": build_site_settings(settings, runtime_config),
        "auth": build_auth_settings(settings, runtime_config),
        "github": build_github_settings(settings, runtime_config),
        "github_app": build_github_app_settings(settings, runtime_config),
        "gitlab": build_oauth_provider_settings(settings, runtime_config, "gitlab"),
        "gitee": build_oauth_provider_settings(settings, runtime_config, "gitee"),
        "atomgit": build_oauth_provider_settings(settings, runtime_config, "atomgit"),
        "gitea": build_oauth_provider_settings(settings, runtime_config, "gitea"),
        "market": build_market_settings(settings, runtime_config),
        "email": build_email_settings(settings, runtime_config),
    }
    if include_secrets:
        return config
    config["github"] = redact_github_settings(config["github"])
    for provider in THIRD_PARTY_PROVIDERS:
        config[provider] = redact_github_settings(config[provider])
    config["market"] = redact_market_settings(config["market"])
    config["email"] = redact_email_settings(config["email"])
    return config


def build_site_settings(settings: Settings, runtime_config: dict[str, str]) -> dict[str, str]:
    return {
        "name": runtime_config.get("SITE_NAME", settings.site_name),
        "icon_url": runtime_config.get("SITE_ICON_URL", settings.site_icon_url),
        "web_url": runtime_config.get("WEB_URL", settings.web_url),
        "subtitle": runtime_config.get("SITE_SUBTITLE", settings.site_subtitle),
        "description": runtime_config.get("SITE_DESCRIPTION", settings.site_description),
        "contact_email": runtime_config.get("SITE_CONTACT_EMAIL", settings.site_contact_email),
        "docs_url": runtime_config.get("SITE_DOCS_URL", settings.site_docs_url),
    }


def build_auth_settings(settings: Settings, runtime_config: dict[str, str]) -> dict[str, Any]:
    auth: dict[str, Any] = {
        "github_login_enabled": parse_bool(
            runtime_config.get("GITHUB_LOGIN_ENABLED"), settings.github_login_enabled
        ),
        "gitlab_login_enabled": parse_bool(
            runtime_config.get("GITLAB_LOGIN_ENABLED"), settings.gitlab_login_enabled
        ),
        "gitee_login_enabled": parse_bool(
            runtime_config.get("GITEE_LOGIN_ENABLED"), settings.gitee_login_enabled
        ),
        "atomgit_login_enabled": parse_bool(
            runtime_config.get("ATOMGIT_LOGIN_ENABLED"), settings.atomgit_login_enabled
        ),
        "gitea_login_enabled": parse_bool(
            runtime_config.get("GITEA_LOGIN_ENABLED"), settings.gitea_login_enabled
        ),
        "oauth_credential_key_configured": len(str(settings.oauth_credential_key or "").strip())
        >= 16,
        "public_login_enabled": parse_bool(
            runtime_config.get("PUBLIC_LOGIN_ENABLED"), settings.public_login_enabled
        ),
        "email_registration_enabled": parse_bool(
            runtime_config.get("EMAIL_REGISTRATION_ENABLED"),
            settings.email_registration_enabled,
        ),
        "email_verification_required": parse_bool(
            runtime_config.get("EMAIL_VERIFICATION_REQUIRED"),
            settings.email_verification_required,
        ),
        "login_agreement_enabled": parse_bool(
            runtime_config.get("LOGIN_AGREEMENT_ENABLED"),
            settings.login_agreement_enabled,
        ),
        "login_agreement_text": runtime_config.get(
            "LOGIN_AGREEMENT_TEXT",
            settings.login_agreement_text,
        ),
        "service_terms_enabled": parse_bool(
            runtime_config.get("SERVICE_TERMS_ENABLED"),
            settings.service_terms_enabled,
        ),
        "service_terms_text": runtime_config.get(
            "SERVICE_TERMS_TEXT",
            settings.service_terms_text,
        ),
    }
    effective_settings = settings.with_updates(
        login_agreement_enabled=auth["login_agreement_enabled"],
        login_agreement_text=auth["login_agreement_text"],
        service_terms_enabled=auth["service_terms_enabled"],
        service_terms_text=auth["service_terms_text"],
    )
    auth["terms_revision"] = digest_terms(effective_settings)
    return auth


def build_oauth_provider_settings(
    settings: Settings,
    runtime_config: dict[str, str],
    provider: str,
) -> dict[str, Any]:
    prefix = provider.upper()
    result: dict[str, Any] = {
        "client_id": runtime_config.get(
            f"{prefix}_CLIENT_ID", getattr(settings, f"{provider}_client_id", "")
        ),
        "client_secret": getattr(settings, f"{provider}_client_secret", ""),
        "callback_url": runtime_config.get(
            f"{prefix}_CALLBACK_URL", getattr(settings, f"{provider}_callback_url", "")
        ),
        "scope": runtime_config.get(f"{prefix}_SCOPE", getattr(settings, f"{provider}_scope", "")),
    }
    if provider == "atomgit":
        result["api_base_url"] = runtime_config.get(
            "ATOMGIT_API_BASE_URL",
            getattr(settings, "atomgit_api_base_url", ATOMGIT_DEFAULT_API_BASE),
        )
    return result


def github_app_option_values(config: GithubAppSetupConfig | None) -> dict[str, str]:
    if config is None:
        return {}
    return {
        "GITHUB_APP_ENABLED": serialize_bool(config.enabled),
        "GITHUB_APP_ID": config.app_id,
        "GITHUB_APP_SLUG": config.slug,
        "GITHUB_APP_CLIENT_ID": config.client_id,
        "GITHUB_APP_CALLBACK_URL": config.callback_url,
    }


def github_app_settings_updates(options: dict[str, str]) -> dict[str, str | bool]:
    return {
        key.lower(): parse_bool(value) if key == "GITHUB_APP_ENABLED" else value
        for key, value in options.items()
        if key in GITHUB_APP_OPTION_KEYS
    }


def build_github_app_settings(settings: Settings, runtime_config: dict[str, str]) -> dict[str, Any]:
    effective = settings.with_updates(**github_app_settings_updates(runtime_config))
    return {
        "enabled": effective.github_app_enabled,
        "app_id": effective.github_app_id,
        "slug": effective.github_app_slug,
        "client_id": effective.github_app_client_id,
        "callback_url": effective.github_app_callback_url,
        "configured": effective.github_app_configured,
        "client_secret_configured": bool(effective.github_app_client_secret),
        "private_key_configured": bool(effective.github_app_private_key.strip()),
        "webhook_secret_configured": bool(effective.github_app_webhook_secret),
    }


def build_github_settings(settings: Settings, runtime_config: dict[str, str]) -> dict[str, Any]:
    return {
        "client_id": runtime_config.get("GITHUB_CLIENT_ID", settings.github_client_id),
        "client_secret": settings.github_client_secret,
        "callback_url": runtime_config.get("GITHUB_CALLBACK_URL", settings.github_callback_url),
        "scope": runtime_config.get("GITHUB_SCOPE", settings.github_scope),
        "admin_org": runtime_config.get("GITHUB_ADMIN_ORG", settings.github_admin_org),
    }


def build_market_settings(settings: Settings, runtime_config: dict[str, str]) -> dict[str, Any]:
    review_mode, review_auto_approve, plugin_auto = resolve_market_review_config(
        settings, runtime_config
    )
    return {
        "submissions_enabled": parse_bool(
            runtime_config.get("MARKET_SUBMISSIONS_ENABLED"),
            settings.market_submissions_enabled,
        ),
        "comments_enabled": parse_bool(
            runtime_config.get("MARKET_COMMENTS_ENABLED"),
            settings.market_comments_enabled,
        ),
        "likes_enabled": parse_bool(
            runtime_config.get("MARKET_LIKES_ENABLED"),
            settings.market_likes_enabled,
        ),
        "review_mode": review_mode,
        "review_auto_approve_enabled": review_auto_approve,
        "plugin_auto_approve_enabled": plugin_auto,
        "max_plugin_tags": plugin_tag_limit(
            runtime_config.get("MAX_PLUGIN_TAGS"), settings.max_plugin_tags
        ),
        "api_token": runtime_config.get("GITHUB_API_TOKEN", settings.github_api_token),
        "api_token_status": runtime_config.get("GITHUB_API_TOKEN_STATUS", ""),
        "metadata_sync_enabled": parse_bool(
            runtime_config.get("GITHUB_METADATA_SYNC_ENABLED"),
            settings.github_metadata_sync_enabled,
        ),
        "metadata_sync_interval_seconds": clamp_sync_interval(
            runtime_config.get(
                "GITHUB_METADATA_SYNC_INTERVAL_SECONDS",
                str(settings.github_metadata_sync_interval_seconds),
            )
        ),
    }


def build_email_settings(settings: Settings, runtime_config: dict[str, str]) -> dict[str, Any]:
    smtp_port = parse_int(runtime_config.get("SMTP_PORT"), settings.smtp_port)
    smtp_encryption = normalize_smtp_encryption(
        runtime_config.get("SMTP_ENCRYPTION", settings.smtp_encryption)
    )
    return {
        "provider": normalize_email_provider(
            runtime_config.get("EMAIL_PROVIDER", settings.email_provider)
        ),
        "smtp": {
            "host": runtime_config.get("SMTP_HOST", settings.smtp_host),
            "port": smtp_port,
            "username": runtime_config.get("SMTP_USERNAME", settings.smtp_username),
            "password": runtime_config.get("SMTP_PASSWORD", settings.smtp_password),
            "from_address": runtime_config.get("SMTP_FROM", settings.smtp_from),
            "from_name": sender_name(
                runtime_config.get("SMTP_FROM_NAME", settings.smtp_from_name),
            ),
            "ssl": smtp_encryption == "ssl_tls",
            "encryption": smtp_encryption,
            "auth_method": normalize_smtp_auth_method(
                runtime_config.get("SMTP_AUTH_METHOD", settings.smtp_auth_method)
            ),
            "validate_certs": parse_bool(
                runtime_config.get("SMTP_VALIDATE_CERTS"),
                settings.smtp_validate_certs,
            ),
        },
        "cloudflare": {
            "account_id": runtime_config.get(
                "CLOUDFLARE_EMAIL_ACCOUNT_ID", settings.cloudflare_email_account_id
            ),
            "api_token": runtime_config.get(
                "CLOUDFLARE_EMAIL_API_TOKEN", settings.cloudflare_email_api_token
            ),
            "from_address": runtime_config.get(
                "CLOUDFLARE_EMAIL_FROM", settings.cloudflare_email_from
            ),
            "from_name": sender_name(
                runtime_config.get(
                    "CLOUDFLARE_EMAIL_FROM_NAME",
                    settings.cloudflare_email_from_name,
                ),
            ),
        },
        "daily_limit": parse_int(
            runtime_config.get("EMAIL_DAILY_LIMIT"), settings.email_daily_limit
        ),
        "verification_daily_limit_per_user": parse_int(
            runtime_config.get("EMAIL_VERIFICATION_DAILY_LIMIT_PER_USER"),
            settings.email_verification_daily_limit_per_user,
        ),
    }


def redact_github_settings(config: dict[str, Any]) -> dict[str, Any]:
    return {
        **config,
        "client_secret": MASKED_SECRET if config.get("client_secret") else "",
        "client_secret_configured": bool(config.get("client_secret")),
    }


def redact_market_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw_api_token = str(config.get("api_token", "") or "")
    raw_token_status = str(config.get("api_token_status", "") or "")
    return {
        **config,
        "api_token": MASKED_SECRET if raw_api_token else "",
        "api_token_status": "",
        "api_token_configured": bool(raw_api_token),
        "api_token_previews": redact_token_previews(raw_api_token),
        "api_token_statuses": redact_token_statuses(raw_api_token, raw_token_status),
    }


def redact_email_settings(config: dict[str, Any]) -> dict[str, Any]:
    smtp = {**config.get("smtp", {})}
    cloudflare = {**config.get("cloudflare", {})}
    raw_api_token = str(cloudflare.get("api_token", "") or "")
    smtp["password_configured"] = bool(smtp.get("password"))
    smtp["password"] = MASKED_SECRET if smtp.get("password") else ""
    cloudflare["api_token_configured"] = bool(raw_api_token)
    cloudflare["api_token"] = MASKED_SECRET if raw_api_token else ""
    cloudflare["api_token_previews"] = redact_token_previews(raw_api_token)
    return {**config, "smtp": smtp, "cloudflare": cloudflare}


def redact_token_previews(value: str) -> list[str]:
    tokens = parse_github_api_tokens(value)
    if not tokens:
        return []
    return [redact_token_preview(token) for token in tokens]


def redact_token_statuses(value: str, status_value: str = "") -> list[dict[str, Any]]:
    statuses = parse_github_api_token_statuses(status_value)
    return [
        {
            "token": redact_token_preview(token),
            **github_api_token_public_status(statuses.get(github_api_token_hash(token))),
        }
        for token in parse_github_api_tokens(value)
    ]


def redact_token_preview(value: str) -> str:
    token = str(value or "").strip()
    if not token:
        return ""
    if len(token) <= 2:
        return token[0] + "*" * max(len(token) - 1, 0)
    return f"{token[0]}{'*' * max(len(token) - 2, 0)}{token[-1]}"


def github_api_token_hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def parse_github_api_token_statuses(value: str) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(value or "{}")
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    statuses: dict[str, dict[str, Any]] = {}
    for token_hash, status in data.items():
        if not isinstance(token_hash, str) or not isinstance(status, dict):
            continue
        statuses[token_hash] = {
            "disabled": bool(status.get("disabled")),
            "status": str(status.get("status") or ""),
            "error_code": int(status.get("error_code") or 0),
            "error_message": str(status.get("error_message") or "")[:200],
            "retry_after_seconds": int(status.get("retry_after_seconds") or 0),
            "reset_at": str(status.get("reset_at") or ""),
            "checked_at": str(status.get("checked_at") or ""),
        }
    return statuses


def serialize_github_api_token_statuses(statuses: dict[str, dict[str, Any]]) -> str:
    clean = {
        token_hash: status
        for token_hash, status in statuses.items()
        if isinstance(token_hash, str) and isinstance(status, dict)
    }
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def clean_github_api_token_statuses(
    token_value: str,
    status_value: str,
) -> dict[str, dict[str, Any]]:
    allowed_hashes = {
        github_api_token_hash(token) for token in parse_github_api_tokens(token_value)
    }
    return {
        token_hash: status
        for token_hash, status in parse_github_api_token_statuses(status_value).items()
        if token_hash in allowed_hashes
    }


def github_api_token_public_status(status: dict[str, Any] | None) -> dict[str, Any]:
    if not status:
        return {
            "disabled": False,
            "status": "active",
            "error_code": None,
            "error_message": "",
            "checked_at": "",
        }
    error_code = int(status.get("error_code") or 0)
    return {
        "disabled": bool(status.get("disabled")),
        "status": str(status.get("status") or ("disabled" if status.get("disabled") else "active")),
        "error_code": error_code or None,
        "error_message": str(status.get("error_message") or "")[:200],
        "retry_after_seconds": int(status.get("retry_after_seconds") or 0),
        "reset_at": str(status.get("reset_at") or ""),
        "checked_at": str(status.get("checked_at") or ""),
    }


def runtime_values_from_system_settings(
    payload: SystemSettingsPayload,
    runtime_config: dict[str, str],
    settings: Settings | None = None,
) -> dict[str, str]:
    values = {
        "SITE_CONTACT_EMAIL": payload.site.contact_email,
        "SITE_DESCRIPTION": payload.site.description,
        "SITE_DOCS_URL": payload.site.docs_url,
        "SITE_ICON_URL": payload.site.icon_url,
        "SITE_NAME": payload.site.name,
        "SITE_SUBTITLE": payload.site.subtitle,
        "WEB_URL": payload.site.web_url,
        "EMAIL_REGISTRATION_ENABLED": serialize_bool(payload.auth.email_registration_enabled),
        "EMAIL_VERIFICATION_REQUIRED": serialize_bool(payload.auth.email_verification_required),
        "GITHUB_LOGIN_ENABLED": serialize_bool(payload.auth.github_login_enabled),
        "GITLAB_LOGIN_ENABLED": serialize_bool(payload.auth.gitlab_login_enabled),
        "GITEE_LOGIN_ENABLED": serialize_bool(payload.auth.gitee_login_enabled),
        "ATOMGIT_LOGIN_ENABLED": serialize_bool(payload.auth.atomgit_login_enabled),
        "GITEA_LOGIN_ENABLED": serialize_bool(payload.auth.gitea_login_enabled),
        "LOGIN_AGREEMENT_ENABLED": serialize_bool(payload.auth.login_agreement_enabled),
        "LOGIN_AGREEMENT_TEXT": payload.auth.login_agreement_text,
        "PUBLIC_LOGIN_ENABLED": serialize_bool(payload.auth.public_login_enabled),
        "SERVICE_TERMS_ENABLED": serialize_bool(payload.auth.service_terms_enabled),
        "SERVICE_TERMS_TEXT": payload.auth.service_terms_text,
        **github_app_option_values(payload.github_app),
        "GITHUB_ADMIN_ORG": payload.github.admin_org,
        "GITHUB_CALLBACK_URL": payload.github.callback_url,
        "GITHUB_CLIENT_ID": payload.github.client_id,
        "GITHUB_SCOPE": payload.github.scope,
        "GITLAB_CALLBACK_URL": payload.gitlab.callback_url,
        "GITLAB_CLIENT_ID": payload.gitlab.client_id,
        "GITLAB_SCOPE": payload.gitlab.scope,
        "GITEE_CALLBACK_URL": payload.gitee.callback_url,
        "GITEE_CLIENT_ID": payload.gitee.client_id,
        "GITEE_SCOPE": payload.gitee.scope,
        "ATOMGIT_API_BASE_URL": normalize_atomgit_api_base(payload.atomgit.api_base_url),
        "ATOMGIT_CALLBACK_URL": payload.atomgit.callback_url,
        "ATOMGIT_CLIENT_ID": payload.atomgit.client_id,
        "ATOMGIT_SCOPE": payload.atomgit.scope,
        "GITEA_CALLBACK_URL": payload.gitea.callback_url,
        "GITEA_CLIENT_ID": payload.gitea.client_id,
        "GITEA_SCOPE": payload.gitea.scope,
        **runtime_values_from_market_settings(
            payload.market,
            runtime_config,
            legacy_api_token=payload.github.api_token,
            settings=settings,
        ),
        **runtime_values_from_email_settings(payload.email, runtime_config),
    }
    return values


def _resolved_payload_review_values(
    payload: Any,
    runtime_config: Mapping[str, str] | None = None,
    settings: Settings | None = None,
) -> tuple[str, bool, bool, bool]:
    config = runtime_config or {}
    if settings is not None:
        current = resolve_market_review_settings(settings, config)
    else:
        current_mode = normalize_review_mode(config.get("MARKET_REVIEW_MODE"), "manual")
        current = SimpleNamespace(
            mode=current_mode,
            auto_approve_enabled=parse_bool(
                config.get("MARKET_REVIEW_AUTO_APPROVE_ENABLED"), False
            ),
            explicit="MARKET_REVIEW_MODE" in config,
        )

    payload_mode = getattr(payload, "review_mode", None)
    payload_auto = getattr(payload, "review_auto_approve_enabled", None)
    payload_legacy_auto = getattr(payload, "plugin_auto_approve_enabled", None)

    if payload_mode is not None:
        review_mode = normalize_review_mode(payload_mode, current.mode)
        review_explicit = True
        plugin_auto = review_mode == "off"
    elif current.explicit:
        review_mode = current.mode
        review_explicit = True
        plugin_auto = review_mode == "off"
    elif payload_legacy_auto is not None:
        plugin_auto = bool(payload_legacy_auto)
        review_mode = (
            "off" if plugin_auto else ("external" if current.mode == "external" else "manual")
        )
        review_explicit = False
    else:
        review_mode = current.mode
        review_explicit = False
        plugin_auto = parse_bool(
            config.get("PLUGIN_AUTO_APPROVE_ENABLED"),
            False,
        )

    review_auto = current.auto_approve_enabled if payload_auto is None else bool(payload_auto)
    return review_mode, review_auto, plugin_auto, review_explicit


def _market_review_option_values(
    payload: Any,
    runtime_config: Mapping[str, str] | None = None,
    settings: Settings | None = None,
) -> dict[str, str]:
    review_mode, review_auto, plugin_auto, _ = _resolved_payload_review_values(
        payload, runtime_config, settings
    )
    values: dict[str, str] = {}
    if getattr(payload, "review_mode", None) is not None:
        values["MARKET_REVIEW_MODE"] = review_mode
    if getattr(payload, "review_auto_approve_enabled", None) is not None:
        values["MARKET_REVIEW_AUTO_APPROVE_ENABLED"] = serialize_bool(review_auto)
    if (
        getattr(payload, "review_mode", None) is not None
        or getattr(payload, "plugin_auto_approve_enabled", None) is not None
        or "PLUGIN_AUTO_APPROVE_ENABLED" in (runtime_config or {})
    ):
        values["PLUGIN_AUTO_APPROVE_ENABLED"] = serialize_bool(plugin_auto)
    return values


def runtime_values_from_market_settings(
    payload: Any,
    runtime_config: dict[str, str] | None = None,
    legacy_api_token: str = "",
    settings: Settings | None = None,
) -> dict[str, str]:
    runtime_config = runtime_config or {}
    values = {
        "GITHUB_METADATA_SYNC_ENABLED": serialize_bool(payload.metadata_sync_enabled),
        "GITHUB_METADATA_SYNC_INTERVAL_SECONDS": str(payload.metadata_sync_interval_seconds),
        "MARKET_COMMENTS_ENABLED": serialize_bool(payload.comments_enabled),
        "MARKET_LIKES_ENABLED": serialize_bool(payload.likes_enabled),
        "MARKET_SUBMISSIONS_ENABLED": serialize_bool(payload.submissions_enabled),
        "MAX_PLUGIN_TAGS": str(payload.max_plugin_tags),
    }
    values.update(_market_review_option_values(payload, runtime_config, settings))

    api_token = system_github_api_token_payload(payload, legacy_api_token)
    remove_indexes = getattr(payload, "api_token_remove_indexes", []) or []
    if should_write_secret(api_token) or remove_indexes:
        merged_token_pool = merge_github_api_token_pool(
            runtime_config.get("GITHUB_API_TOKEN", ""),
            api_token,
            remove_indexes,
        )
        values["GITHUB_API_TOKEN"] = merged_token_pool
        values["GITHUB_API_TOKEN_STATUS"] = serialize_github_api_token_statuses(
            clean_github_api_token_statuses(
                merged_token_pool,
                runtime_config.get("GITHUB_API_TOKEN_STATUS", ""),
            )
        )
    elif "GITHUB_API_TOKEN" in runtime_config:
        values["GITHUB_API_TOKEN"] = runtime_config["GITHUB_API_TOKEN"]
        values["GITHUB_API_TOKEN_STATUS"] = serialize_github_api_token_statuses(
            clean_github_api_token_statuses(
                runtime_config["GITHUB_API_TOKEN"],
                runtime_config.get("GITHUB_API_TOKEN_STATUS", ""),
            )
        )
    return values


def system_github_api_token_payload(payload: Any, legacy_api_token: str = "") -> str:
    if getattr(payload, "api_token", ""):
        return payload.api_token
    return legacy_api_token


def merge_github_api_token_pool(
    existing_value: str,
    incoming_value: str,
    remove_indexes: list[int],
) -> str:
    existing_tokens = parse_github_api_tokens(existing_value)
    remove_set = set(remove_indexes or [])
    kept_tokens = [token for index, token in enumerate(existing_tokens) if index not in remove_set]
    incoming_tokens = (
        parse_github_api_tokens(incoming_value) if should_write_secret(incoming_value) else []
    )
    return "\n".join(dedupe_tokens([*kept_tokens, *incoming_tokens]))


def dedupe_tokens(tokens: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for token in tokens:
        if token in seen:
            continue
        seen.add(token)
        result.append(token)
    return result


def runtime_values_from_email_settings(
    payload: Any,
    runtime_config: dict[str, str],
) -> dict[str, str]:
    smtp_encryption = normalize_smtp_encryption(
        payload.smtp.encryption,
    )
    values = {
        "CLOUDFLARE_EMAIL_ACCOUNT_ID": payload.cloudflare.account_id,
        "CLOUDFLARE_EMAIL_FROM": payload.cloudflare.from_address,
        "CLOUDFLARE_EMAIL_FROM_NAME": payload.cloudflare.from_name,
        "EMAIL_DAILY_LIMIT": str(payload.daily_limit),
        "EMAIL_PROVIDER": payload.provider,
        "EMAIL_VERIFICATION_DAILY_LIMIT_PER_USER": str(payload.verification_daily_limit_per_user),
        "SMTP_AUTH_METHOD": normalize_smtp_auth_method(payload.smtp.auth_method),
        "SMTP_ENCRYPTION": smtp_encryption,
        "SMTP_FROM": payload.smtp.from_address,
        "SMTP_FROM_NAME": payload.smtp.from_name,
        "SMTP_HOST": payload.smtp.host,
        "SMTP_PORT": str(payload.smtp.port),
        "SMTP_SSL": serialize_bool(smtp_encryption == "ssl_tls"),
        "SMTP_USERNAME": payload.smtp.username,
        "SMTP_VALIDATE_CERTS": serialize_bool(payload.smtp.validate_certs),
    }
    if should_write_secret(payload.smtp.password):
        values["SMTP_PASSWORD"] = payload.smtp.password
    elif "SMTP_PASSWORD" in runtime_config:
        values["SMTP_PASSWORD"] = runtime_config["SMTP_PASSWORD"]
    if should_write_secret(payload.cloudflare.api_token):
        values["CLOUDFLARE_EMAIL_API_TOKEN"] = payload.cloudflare.api_token
    elif "CLOUDFLARE_EMAIL_API_TOKEN" in runtime_config:
        values["CLOUDFLARE_EMAIL_API_TOKEN"] = runtime_config["CLOUDFLARE_EMAIL_API_TOKEN"]
    return values


def settings_from_system_settings(
    current: Settings,
    payload: SystemSettingsPayload,
    runtime_config: dict[str, str],
) -> Settings:
    smtp_encryption = normalize_smtp_encryption(
        payload.email.smtp.encryption,
    )
    review_mode, review_auto, plugin_auto, review_explicit = _resolved_payload_review_values(
        payload.market, runtime_config, current
    )
    stored_review_mode = (
        review_mode
        if review_explicit or review_mode == "external"
        else ("external" if current.market_review_mode == "external" else "manual")
    )
    return current.with_updates(
        site_name=payload.site.name,
        site_icon_url=payload.site.icon_url,
        web_url=payload.site.web_url,
        site_subtitle=payload.site.subtitle,
        site_description=payload.site.description,
        site_contact_email=payload.site.contact_email,
        site_docs_url=payload.site.docs_url,
        github_login_enabled=payload.auth.github_login_enabled,
        gitlab_login_enabled=payload.auth.gitlab_login_enabled,
        gitee_login_enabled=payload.auth.gitee_login_enabled,
        atomgit_login_enabled=payload.auth.atomgit_login_enabled,
        gitea_login_enabled=payload.auth.gitea_login_enabled,
        public_login_enabled=payload.auth.public_login_enabled,
        email_registration_enabled=payload.auth.email_registration_enabled,
        email_verification_required=payload.auth.email_verification_required,
        login_agreement_enabled=payload.auth.login_agreement_enabled,
        login_agreement_text=payload.auth.login_agreement_text,
        service_terms_enabled=payload.auth.service_terms_enabled,
        service_terms_text=payload.auth.service_terms_text,
        **github_app_settings_updates(
            {**runtime_config, **github_app_option_values(payload.github_app)}
        ),
        github_client_id=payload.github.client_id,
        github_client_secret=current.github_client_secret,
        github_callback_url=payload.github.callback_url,
        github_scope=payload.github.scope,
        github_admin_org=payload.github.admin_org,
        gitlab_client_id=payload.gitlab.client_id,
        gitlab_client_secret=current.gitlab_client_secret,
        gitlab_callback_url=payload.gitlab.callback_url,
        gitlab_scope=payload.gitlab.scope,
        gitee_client_id=payload.gitee.client_id,
        gitee_client_secret=current.gitee_client_secret,
        gitee_callback_url=payload.gitee.callback_url,
        gitee_scope=payload.gitee.scope,
        atomgit_client_id=payload.atomgit.client_id,
        atomgit_client_secret=current.atomgit_client_secret,
        atomgit_callback_url=payload.atomgit.callback_url,
        atomgit_scope=payload.atomgit.scope,
        atomgit_api_base_url=normalize_atomgit_api_base(payload.atomgit.api_base_url),
        gitea_client_id=payload.gitea.client_id,
        gitea_client_secret=current.gitea_client_secret,
        gitea_callback_url=payload.gitea.callback_url,
        gitea_scope=payload.gitea.scope,
        oauth_credential_key=current.oauth_credential_key,
        github_api_token=merge_github_api_token_pool(
            runtime_config.get("GITHUB_API_TOKEN") or current.github_api_token,
            system_github_api_token_payload(payload.market, payload.github.api_token),
            payload.market.api_token_remove_indexes,
        ),
        github_metadata_sync_enabled=payload.market.metadata_sync_enabled,
        github_metadata_sync_interval_seconds=payload.market.metadata_sync_interval_seconds,
        market_submissions_enabled=payload.market.submissions_enabled,
        market_comments_enabled=payload.market.comments_enabled,
        market_likes_enabled=payload.market.likes_enabled,
        market_review_mode=stored_review_mode,
        market_review_mode_explicit=review_explicit,
        market_review_auto_approve_enabled=review_auto,
        plugin_auto_approve_enabled=plugin_auto,
        max_plugin_tags=payload.market.max_plugin_tags,
        email_provider=payload.email.provider,
        smtp_host=payload.email.smtp.host,
        smtp_port=payload.email.smtp.port,
        smtp_username=payload.email.smtp.username,
        smtp_password=preserve_secret(
            payload.email.smtp.password,
            runtime_config.get("SMTP_PASSWORD") or current.smtp_password,
        ),
        smtp_from=payload.email.smtp.from_address,
        smtp_from_name=sender_name(payload.email.smtp.from_name),
        smtp_ssl=smtp_encryption == "ssl_tls",
        smtp_encryption=smtp_encryption,
        smtp_auth_method=normalize_smtp_auth_method(payload.email.smtp.auth_method),
        smtp_validate_certs=payload.email.smtp.validate_certs,
        cloudflare_email_account_id=payload.email.cloudflare.account_id,
        cloudflare_email_api_token=preserve_secret(
            payload.email.cloudflare.api_token,
            runtime_config.get("CLOUDFLARE_EMAIL_API_TOKEN") or current.cloudflare_email_api_token,
        ),
        cloudflare_email_from=payload.email.cloudflare.from_address,
        cloudflare_email_from_name=sender_name(payload.email.cloudflare.from_name),
        email_daily_limit=payload.email.daily_limit,
        email_verification_daily_limit_per_user=payload.email.verification_daily_limit_per_user,
    )


def settings_restart_required(settings: Settings, runtime_config: dict[str, str]) -> bool:
    if settings.is_local_storage():
        return False
    runtime_database_url = runtime_config.get("DATABASE_URL", "")
    runtime_redis_url = runtime_config.get("REDIS_URL", "")
    return bool(runtime_database_url or runtime_redis_url) and (
        runtime_database_url != settings.database_url or runtime_redis_url != settings.redis_url
    )


def build_saved_postgres_config(
    runtime_config: dict[str, str], database_url: str
) -> dict[str, Any]:
    parsed = parse_postgres_url(database_url)
    return {
        "host": runtime_config.get("POSTGRES_HOST", parsed["host"]),
        "port": parse_int(runtime_config.get("POSTGRES_PORT"), parsed["port"]),
        "database": runtime_config.get("POSTGRES_DATABASE", parsed["database"]),
        "username": runtime_config.get("POSTGRES_USER", parsed["username"]),
        "password": runtime_config.get("POSTGRES_PASSWORD", parsed["password"]),
        "ssl": parse_bool(runtime_config.get("POSTGRES_SSL"), parsed["ssl"]),
    }


def build_saved_redis_config(runtime_config: dict[str, str], redis_url: str) -> dict[str, Any]:
    parsed = parse_redis_url(redis_url)
    return {
        "host": runtime_config.get("REDIS_HOST", parsed["host"]),
        "port": parse_int(runtime_config.get("REDIS_PORT"), parsed["port"]),
        "database": parse_int(runtime_config.get("REDIS_DATABASE"), parsed["database"]),
        "password": runtime_config.get("REDIS_PASSWORD", parsed["password"]),
        "ssl": parse_bool(runtime_config.get("REDIS_SSL"), parsed["ssl"]),
    }


def build_postgres_url(config: dict[str, Any]) -> str:
    username = quote(config["username"], safe="")
    password = quote(config["password"], safe="")
    database = quote(config["database"], safe="")
    host = format_url_host(config["host"])
    query = urlencode({"sslmode": "require" if config["ssl"] else "disable"})
    return f"postgresql://{username}:{password}@{host}:{config['port']}/{database}?{query}"


def build_redis_url(config: dict[str, Any]) -> str:
    scheme = "rediss" if config["ssl"] else "redis"
    password = f":{quote(config['password'], safe='')}@" if config["password"] else ""
    database = int(config["database"])
    host = format_url_host(config["host"])
    return f"{scheme}://{password}{host}:{config['port']}/{database}"


def format_url_host(host: str) -> str:
    value = host.strip()
    if ":" in value and not value.startswith("["):
        return f"[{value}]"
    return value


def parse_postgres_url(value: str) -> dict[str, Any]:
    config = DEFAULT_POSTGRES_CONFIG.copy()
    parsed = urlparse(value or "")
    if not parsed.scheme.startswith("postgresql"):
        return config
    query = parse_qs(parsed.query)
    sslmode = (query.get("sslmode") or [""])[0].lower()
    config.update(
        {
            "host": parsed.hostname or config["host"],
            "port": parsed.port or config["port"],
            "database": unquote(parsed.path.lstrip("/")),
            "username": unquote(parsed.username or ""),
            "password": unquote(parsed.password or ""),
            "ssl": sslmode not in {"", "disable", "prefer"},
        }
    )
    return config


def parse_redis_url(value: str) -> dict[str, Any]:
    config = DEFAULT_REDIS_CONFIG.copy()
    parsed = urlparse(value or "")
    if parsed.scheme not in {"redis", "rediss"}:
        return config
    config.update(
        {
            "host": parsed.hostname or config["host"],
            "port": parsed.port or config["port"],
            "database": parse_int(parsed.path.lstrip("/"), config["database"]),
            "password": unquote(parsed.password or ""),
            "ssl": parsed.scheme == "rediss",
        }
    )
    return config


def is_valid_site_icon_url(value: str) -> bool:
    text = str(value or "").strip()
    if text.startswith("/") and not text.startswith("//") and "\\" not in text:
        return not any(ch.isspace() for ch in text)
    return is_valid_public_url(text)


def is_valid_public_url(value: str) -> bool:
    text = str(value or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    try:
        parsed = urlparse(text)
        _ = parsed.port
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and bool(parsed.hostname)


def is_local_url(value: str) -> bool:
    try:
        hostname = (urlparse(value or "").hostname or "").lower()
    except ValueError:
        return False
    return hostname in {"localhost", "::1", "0.0.0.0"} or hostname.startswith("127.")


def is_valid_email(value: str) -> bool:
    return bool(EMAIL_PATTERN.match(value or ""))


def has_secret_value(incoming: str, existing: str | None) -> bool:
    return should_write_secret(incoming) or bool(existing)


def should_write_secret(value: str | None) -> bool:
    return bool(value and value != MASKED_SECRET)


def preserve_secret(incoming: str, existing: str) -> str:
    return incoming if should_write_secret(incoming) else existing


def github_profile_payload(profile: dict[str, Any]) -> dict[str, str]:
    return {
        "id": str(profile["id"]),
        "login": profile["login"],
        "name": profile.get("name") or profile["login"],
        "github_email": profile.get("email") or "",
        "avatar_url": profile.get("avatar_url") or "",
    }


async def link_github_profile_to_user(
    request: Request,
    user: dict[str, Any],
    profile: dict[str, str],
) -> dict[str, Any]:
    login_owner = await call_store(request, "get_user_by_github_login", profile["login"])
    if login_owner and str(login_owner.get("github_id") or login_owner["id"]) != profile["id"]:
        raise GithubIdentityConflict("GitHub 用户名已关联其他身份，请联系管理员核对")
    existing_identity = await call_store(
        request,
        "get_oauth_identity_by_provider_user",
        GITHUB_PROVIDER,
        GITHUB_INSTANCE_URL,
        profile["id"],
    )
    existing = (
        await call_store(request, "get_user_by_id", existing_identity["user_id"])
        if existing_identity
        else None
    )
    if not existing:
        existing = await call_store(request, "get_user_by_github_id", profile["id"])
    if existing and existing["id"] != user["id"]:
        if not can_merge_github_user(user, existing):
            raise error(409, "This GitHub account is already linked to another user")
        await transfer_user_owned_records(request, existing["id"], user["id"])
    github_email = profile.get("github_email") or profile.get("email") or ""
    avatar_url = profile.get("avatar_url") or ""
    await call_store(
        request,
        "upsert_oauth_identity",
        user["id"],
        provider=GITHUB_PROVIDER,
        instance_url=GITHUB_INSTANCE_URL,
        provider_user_id=profile["id"],
        provider_login=profile["login"],
        provider_email=github_email,
        avatar_url=avatar_url,
    )
    profile_patch: dict[str, Any] = {
        "github_id": profile["id"],
        "github_login": profile["login"],
        "github_email": github_email,
    }
    if not str(user.get("avatar_url") or "").strip() and avatar_url:
        profile_patch["avatar_url"] = avatar_url
    if not str(user.get("github_name") or "").strip():
        profile_patch["github_name"] = profile.get("name") or profile["login"]
    updated = await call_store(
        request,
        "update_user_profile",
        user["id"],
        profile_patch,
    )
    if not updated:
        raise error(404, "User not found")
    return updated


def can_merge_github_user(current: dict[str, Any], existing: dict[str, Any]) -> bool:
    return (
        not existing.get("internal_username")
        and not existing.get("password_hash")
        and not existing.get("email")
        and normalize_role(existing.get("role")) == Role.USER
        and normalize_role(current.get("role")) in {Role.CORE_ADMIN, Role.ADMIN}
    )


async def transfer_user_owned_records(
    request: Request,
    from_user_id: str,
    to_user_id: str,
) -> None:
    store = get_store(request)
    transfer = getattr(store, "merge_user_into_user", None)
    if transfer:
        await resolve_optional_awaitable(transfer(from_user_id, to_user_id))
    from .git_sources.credentials import CredentialStore

    settings = getattr(request.app.state, "settings", None)
    await CredentialStore(
        store, getattr(settings, "oauth_credential_key", "")
    ).rebind_user_credentials(from_user_id=from_user_id, to_user_id=to_user_id)


def normalize_email_provider(value: str) -> str:
    provider = str(value or "").strip().lower()
    return provider if provider in {"disabled", "smtp", "cloudflare"} else "disabled"


def sender_name(value: Any) -> str:
    return str(value or "").strip() or DEFAULT_EMAIL_FROM_NAME


def formatted_sender(address: str, name: Any) -> str:
    return formataddr((sender_name(name), address))


async def send_email(
    app: FastAPI,
    settings: Settings,
    receiver: str,
    subject: str,
    content: str,
) -> None:
    if settings.email_provider == "disabled":
        raise error(400, "Email service is disabled")
    store = getattr(app.state, "store", None)
    reservation_key: str | None = None
    if store is not None and hasattr(store, "get_rate_limit_count"):
        try:
            reservation_key = await reserve_site_email_daily_limit(store, settings)
        except EmailChallengeError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "error": "Daily email limit exceeded"},
                headers={"Retry-After": str(exc.retry_after)} if exc.retry_after else None,
            ) from exc
    else:
        check_email_daily_limit(app, settings)
    try:
        if settings.email_provider == "cloudflare":
            await send_email_via_cloudflare(settings, receiver, subject, content)
        elif settings.email_provider == "smtp":
            await send_email_via_smtp(settings, receiver, subject, content)
        else:
            raise error(400, "Unsupported email provider")
    except Exception:
        if reservation_key:
            try:
                await release_rate_limit_reservation(store, reservation_key)
            except Exception:
                LOGGER.exception("Failed to release site email quota reservation")
        raise
    if store is not None and hasattr(store, "increment_rate_limit") and reservation_key is None:
        await record_site_email_sent(store, settings)
    increment_email_daily_count(app, settings)


def check_email_daily_limit(app: FastAPI, settings: Settings) -> None:
    if settings.email_daily_limit <= 0:
        return
    today = datetime.now(UTC).strftime("%Y%m%d")
    counter = getattr(app.state, "email_daily_counter", {"date": "", "count": 0})
    if counter.get("date") != today:
        counter = {"date": today, "count": 0}
        app.state.email_daily_counter = counter
    if int(counter.get("count", 0)) >= settings.email_daily_limit:
        raise error(429, "Daily email limit exceeded")


def increment_email_daily_count(app: FastAPI, settings: Settings) -> None:
    if settings.email_daily_limit <= 0:
        return
    today = datetime.now(UTC).strftime("%Y%m%d")
    counter = getattr(app.state, "email_daily_counter", {"date": today, "count": 0})
    if counter.get("date") != today:
        counter = {"date": today, "count": 0}
    counter["count"] = int(counter.get("count", 0)) + 1
    app.state.email_daily_counter = counter


async def send_email_via_cloudflare(
    settings: Settings,
    receiver: str,
    subject: str,
    content: str,
) -> None:
    if not settings.cloudflare_email_account_id:
        raise error(400, "Cloudflare account ID is not configured")
    if not settings.cloudflare_email_api_token:
        raise error(400, "Cloudflare API token is not configured")
    if not settings.cloudflare_email_from:
        raise error(400, "Cloudflare from address is not configured")
    payload = {
        "to": receiver,
        "from": {
            "email": settings.cloudflare_email_from,
            "name": sender_name(settings.cloudflare_email_from_name),
        },
        "subject": subject[:998],
        "text": content,
        "html": render_email_html(content, settings.web_url),
    }
    endpoint = CLOUDFLARE_EMAIL_SEND_ENDPOINT.format(
        account_id=quote(settings.cloudflare_email_account_id, safe="")
    )
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            endpoint,
            headers={
                "authorization": f"Bearer {settings.cloudflare_email_api_token}",
                "content-type": "application/json",
            },
            json=payload,
        )
    data = response.json() if response.content else {}
    if response.status_code == 429:
        raise error(502, "Cloudflare email service is rate limited")
    if response.status_code in {401, 403}:
        raise error(502, "Cloudflare email authentication failed")
    if response.status_code >= 500:
        raise error(502, f"Cloudflare email service error: HTTP {response.status_code}")
    if response.status_code >= 400 or not data.get("success", False):
        raise error(502, cloudflare_email_error_message(data, response.status_code))
    permanent_bounces = (data.get("result") or {}).get("permanent_bounces") or []
    if permanent_bounces:
        raise error(502, f"Cloudflare email permanently bounced: {permanent_bounces}")


def cloudflare_email_error_message(data: dict[str, Any], status_code: int) -> str:
    errors = data.get("errors") if isinstance(data, dict) else None
    if isinstance(errors, list) and errors:
        messages = [
            f"[{item.get('code')}] {item.get('message')}"
            for item in errors
            if isinstance(item, dict)
        ]
        return "Cloudflare email API error: " + "; ".join(messages)
    return f"Cloudflare email API error: HTTP {status_code}"


async def send_email_via_smtp(
    settings: Settings,
    receiver: str,
    subject: str,
    content: str,
) -> None:
    if not settings.smtp_host:
        raise error(400, "SMTP host is not configured")
    if not settings.smtp_from:
        raise error(400, "SMTP from address is not configured")
    try:
        await send_email_via_smtp_client(settings, receiver, subject, content)
    except (aiosmtplib.errors.SMTPException, OSError, TimeoutError, ValueError) as exc:
        raise error(502, smtp_error_message(exc)) from exc


async def send_email_via_smtp_client(
    settings: Settings,
    receiver: str,
    subject: str,
    content: str,
) -> None:
    message = EmailMessage()
    message["From"] = formatted_sender(settings.smtp_from, settings.smtp_from_name)
    message["To"] = receiver
    message["Subject"] = subject
    message.set_content(content)
    message.add_alternative(render_email_html(content, settings.web_url), subtype="html")
    smtp_encryption = normalize_smtp_encryption(
        settings.smtp_encryption,
    )
    client_options = {
        "hostname": settings.smtp_host,
        "port": settings.smtp_port,
        "timeout": 10,
        "use_tls": smtp_encryption == "ssl_tls",
        "validate_certs": settings.smtp_validate_certs,
    }
    if smtp_encryption == "starttls":
        client_options["start_tls"] = True
    elif smtp_encryption == "none":
        client_options["start_tls"] = False
    client = aiosmtplib.SMTP(**client_options)
    try:
        await client.connect()
        await authenticate_smtp_client(client, settings)
        await client.send_message(message)
    finally:
        if client.is_connected:
            with suppress(aiosmtplib.errors.SMTPException, OSError, TimeoutError):
                await client.quit()


async def authenticate_smtp_client(client: aiosmtplib.SMTP, settings: Settings) -> None:
    auth_method = normalize_smtp_auth_method(settings.smtp_auth_method)
    if auth_method == "none" or not settings.smtp_username:
        return
    if auth_method == "login":
        await client.auth_login(settings.smtp_username, settings.smtp_password)
        return
    if auth_method == "plain":
        await client.auth_plain(settings.smtp_username, settings.smtp_password)
        return
    await client.login(settings.smtp_username, settings.smtp_password)


def smtp_error_message(exc: Exception) -> str:
    details = safe_exception_message(exc)
    if isinstance(exc, aiosmtplib.errors.SMTPResponseException):
        code = getattr(exc, "code", "")
        response = getattr(exc, "message", details)
        details = f"{exc.__class__.__name__} code={code} message={response}"
    elif isinstance(exc, aiosmtplib.errors.SMTPRecipientsRefused):
        details = f"{exc.__class__.__name__}: {getattr(exc, 'recipients', details)}"
    elif details:
        details = f"{exc.__class__.__name__}: {details}"
    else:
        details = exc.__class__.__name__
    return f"SMTP send failed: {details}"


def serialize_bool(value: bool) -> str:
    return "true" if value else "false"


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def parse_int(value: str | int | None, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_utc_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    parsed = parse_iso_datetime(value.strip())
    if parsed is None:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def normalize_iso_timestamp(value: Any) -> str:
    parsed = parse_utc_datetime(value)
    return isoformat_utc(parsed) if parsed else ""


def astrbot_plugin_key(plugin: Mapping[str, Any]) -> tuple[str, str, str] | None:
    author = str(
        plugin.get("author")
        or plugin.get("owner_username")
        or plugin.get("owner_github_login")
        or ""
    ).strip()
    name = str(plugin.get("name") or "").strip()
    if (
        not name
        or not is_valid_plugin_author(author)
        or "/" in name
        or has_ascii_control_chars(name)
    ):
        return None
    return f"{author}/{name}", author, name


def plugin_feed_updated_at(plugin: Mapping[str, Any]) -> str:
    return normalize_iso_timestamp(
        plugin.get("version_updated_at") or plugin.get("updated_at") or plugin.get("created_at")
    )


def build_astrbot_market_meta(
    settings: Settings | None,
    plugins: list[dict[str, Any]],
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "schema_version": ASTRBOT_MARKET_SCHEMA_VERSION,
        "version": ASTRBOT_MARKET_SPEC_VERSION,
        "categories": [
            {
                "id": category.value,
                "display_name": PLUGIN_CATEGORY_LABELS[category.value],
                "i18n": {
                    "en-US": {
                        "display_name": PLUGIN_CATEGORY_ENGLISH_LABELS[category.value],
                    },
                },
            }
            for category in PluginCategory
        ],
    }
    if settings is not None:
        if settings.site_name.strip():
            meta["name"] = settings.site_name.strip()
        if settings.site_description.strip():
            meta["description"] = settings.site_description.strip()
        if is_https_url(settings.web_url):
            meta["homepage"] = settings.web_url.strip().rstrip("/")
    timestamps = [
        parsed
        for plugin in plugins
        if (parsed := parse_utc_datetime(plugin_feed_updated_at(plugin))) is not None
    ]
    if timestamps:
        meta["updated_at"] = isoformat_utc(max(timestamps))
    return meta


async def build_astrbot_plugin_source_for_request(
    request: Request,
) -> dict[str, dict[str, Any]]:
    settings = await runtime_settings_for_app(request.app)
    # Feed output is ordered by (created_at, id) and plugin key, so ranking order is unused here.
    plugins = await list_public_plugins_with_artifacts(request, sort_by_ranking=False)
    return build_astrbot_plugin_source(plugins, settings=settings)


def build_astrbot_plugin_source(
    plugins: list[dict[str, Any]],
    *,
    settings: Settings | None = None,
) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    seen_lower_ids: set[str] = set()
    included_plugins: list[dict[str, Any]] = []
    ordered_plugins = sorted(
        plugins,
        key=lambda item: (
            str(item.get("created_at") or ""),
            str(item.get("id") or ""),
        ),
    )
    for plugin in ordered_plugins:
        identity = astrbot_plugin_key(plugin)
        if identity is None:
            LOGGER.warning(
                "Skipping plugin with invalid AstrBot identity in feed: id=%s",
                plugin.get("id"),
            )
            continue
        plugin_key, author, name = identity
        lower_key = plugin_key.lower()
        if lower_key in seen_lower_ids:
            LOGGER.warning(
                "Skipping duplicate case-insensitive AstrBot plugin_id in feed: %s (id=%s)",
                plugin_key,
                plugin.get("id"),
            )
            continue
        seen_lower_ids.add(lower_key)
        if plugin.get("hosting_mode") == "zip" and (
            not plugin.get("_artifact_publication_checked")
            or plugin.get("artifact_publication_status") != "published"
        ):
            continue
        included_plugins.append(plugin)
        entries[plugin_key] = format_astrbot_plugin(
            plugin,
            name,
            author=author,
            web_url=settings.web_url if settings is not None else "",
        )
    feed: dict[str, dict[str, Any]] = {
        "$meta": build_astrbot_market_meta(settings, included_plugins),
    }
    for key in sorted(entries):
        feed[key] = entries[key]
    return feed


async def enrich_plugins_with_artifacts(
    request: Request,
    plugins: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    runtime = request.app.state.artifact_runtime
    publications: dict[str, dict[str, Any]] = {}
    if runtime.config.enabled and runtime.repository is not None:
        publications = await runtime.repository.list_current_publications(
            [str(plugin.get("id") or "") for plugin in plugins]
        )
    enriched: list[dict[str, Any]] = []
    for plugin in plugins:
        publication = publications.get(str(plugin.get("id") or ""), {})
        feed_version = str(
            plugin.get("repo_version") or plugin.get("version") or publication.get("version") or ""
        ).strip()
        published_version = str(publication.get("version") or "").strip()
        download_url = (
            normalize_publication_download_url(publication, request.app.state.settings.web_url)
            if runtime.config.enabled
            and cdn_enabled(plugin)
            and publication.get("publication_status") == "published"
            and versions_match(feed_version, published_version)
            else ""
        )
        enriched.append(
            {
                **plugin,
                "_artifact_publication_checked": True,
                "download_url": download_url,
                "published_version": published_version,
                "artifact_download_url": download_url,
                "artifact_publication_status": publication.get("publication_status") or "",
            }
        )
    return enriched


async def load_plugin_ranking_signals(request: Request) -> dict[str, PluginRankingSignals]:
    method = getattr(request.app.state.store, "list_plugin_ranking_signals", None)
    if not callable(method):
        return {}
    return await resolve_optional_awaitable(method(RANKING_WINDOW_DAYS))


async def list_public_plugins_with_artifacts(
    request: Request,
    *,
    sort_by_ranking: bool = True,
) -> list[dict[str, Any]]:
    plugins = await call_store(request, "list_public_plugins")
    if sort_by_ranking:
        signals = await load_plugin_ranking_signals(request)
        plugins = sort_plugins_by_default_ranking(plugins, signals)
    runtime = request.app.state.artifact_runtime
    plugins = [{**plugin, "download_url": ""} for plugin in plugins]
    if not runtime.config.enabled:
        return plugins
    return await enrich_plugins_with_artifacts(request, plugins)


def public_market_plugin(plugin: dict[str, Any]) -> dict[str, Any]:
    sanitized = {key: value for key, value in plugin.items() if key in PUBLIC_MARKET_PLUGIN_FIELDS}
    if not cdn_enabled(plugin):
        sanitized["download_url"] = ""
    sanitized["canonical_path"] = plugin_canonical_path(plugin)
    return sanitized


def format_astrbot_plugin(
    plugin: dict[str, Any],
    name: str,
    *,
    author: str | None = None,
    web_url: str = "",
) -> dict[str, Any]:
    resolved_author = str(
        author
        if author is not None
        else plugin.get("author")
        or plugin.get("owner_username")
        or plugin.get("owner_github_login")
        or ""
    ).strip()
    feed_version = str(
        plugin.get("repo_version") or plugin.get("version") or plugin.get("published_version") or ""
    ).strip()
    download_url = str(plugin.get("download_url") or "").strip() if cdn_enabled(plugin) else ""
    if plugin.get("_artifact_publication_checked"):
        published_version = str(plugin.get("published_version") or "").strip()
        matches = versions_match(feed_version, published_version)
        published = plugin.get("artifact_publication_status") == "published"
        download_url = (
            str(plugin.get("artifact_download_url") or "").strip()
            if cdn_enabled(plugin) and matches and published
            else ""
        )
    repo = str(plugin.get("repo") or "").strip().rstrip("/")
    if plugin.get("hosting_mode") == "zip" and plugin.get("status") == "listed":
        owner_username = str(
            plugin.get("owner_username") or plugin.get("owner_github_login") or ""
        ).strip()
        repo = (
            f"{web_url.rstrip('/')}/plugin/{quote(owner_username, safe='')}/{quote(name, safe='')}"
        )
    raw_tags = plugin.get("tags")
    tags = raw_tags if isinstance(raw_tags, list) else []
    raw_support_platforms = plugin.get("support_platforms")
    support_platforms = raw_support_platforms if isinstance(raw_support_platforms, list) else []
    record: dict[str, Any] = {
        "name": name,
        "display_name": str(plugin.get("display_name") or "").strip(),
        "desc": str(plugin.get("desc") or "").strip(),
        "short_desc": str(plugin.get("short_desc") or "").strip(),
        "author": resolved_author,
        "repo": repo,
        "tags": [str(tag).strip() for tag in tags if str(tag).strip()],
        "stars": max(0, parse_int(plugin.get("stars"), 0)),
        "version": feed_version,
        "pinned": bool(plugin.get("pinned")),
        "astrbot_version": str(plugin.get("astrbot_version") or "").strip(),
        "support_platforms": [
            str(platform).strip() for platform in support_platforms if str(platform).strip()
        ],
    }
    resolved_category = resolve_plugin_category(plugin.get("category"))
    if resolved_category is not None:
        record["category"] = resolved_category.value
    updated_at = plugin_feed_updated_at(plugin)
    if updated_at:
        record["updated_at"] = updated_at
    social_link = str(plugin.get("social_link") or "").strip()
    if is_https_url(social_link):
        record["social_link"] = social_link
    logo = str(plugin.get("logo") or "").strip()
    if logo:
        record["logo"] = logo
    if is_https_url(download_url):
        record["download_url"] = download_url
    readme_url = str(plugin.get("readme_url") or "").strip()
    if is_https_url(readme_url):
        record["readme_url"] = readme_url
    changelog_url = str(plugin.get("changelog_url") or "").strip()
    if is_https_url(changelog_url):
        record["changelog_url"] = changelog_url
    i18n = normalize_plugin_i18n(plugin.get("i18n"))
    if i18n:
        record["i18n"] = i18n
    credits = normalize_plugin_credits(plugin)
    if credits["contributors"]:
        record["contributors"] = credits["contributors"]
    if credits["links"]:
        record["links"] = credits["links"]
    download_count = plugin.get("download_count")
    if download_count is not None and not isinstance(download_count, bool):
        parsed_count = parse_int(download_count, -1)
        if parsed_count >= 0:
            record["download_count"] = parsed_count
    return record


def versions_match(left: str, right: str) -> bool:
    if not left or not right:
        return False
    try:
        from .artifacts.archive import normalize_version

        return normalize_version(left) == normalize_version(right)
    except ValueError:
        return left.strip().lower().removeprefix("v") == right.strip().lower().removeprefix("v")


def digest_plugin_source(feed: dict[str, dict[str, Any]]) -> str:
    payload = json.dumps(feed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


def normalized_cookie_same_site(settings: Settings) -> Literal["lax", "strict", "none"]:
    same_site = settings.cookie_same_site.lower()
    if same_site == "lax":
        return "lax"
    if same_site == "strict":
        return "strict"
    if same_site == "none":
        return "none"
    raise AssertionError("samesite must be either 'strict', 'lax' or 'none'")


def set_cookie(
    response: Response,
    name: str,
    value: str,
    settings: Settings,
    max_age: int | None = None,
) -> None:
    response.set_cookie(
        name,
        value,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=normalized_cookie_same_site(settings),
        max_age=max_age or settings.session_max_age_seconds,
        path="/",
    )


def delete_cookie(response: Response, name: str, settings: Settings) -> None:
    response.delete_cookie(
        name,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite=normalized_cookie_same_site(settings),
    )


async def exchange_github_code(settings: Settings, code: str) -> str:
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            "https://github.com/login/oauth/access_token",
            headers={"accept": "application/json"},
            json={
                "client_id": settings.github_client_id,
                "client_secret": settings.github_client_secret,
                "code": code,
                "redirect_uri": settings.github_callback_url,
            },
        )
    data = response.json()
    if response.status_code >= 400 or not data.get("access_token"):
        raise error(
            502,
            data.get("error_description")
            or data.get("error")
            or "GitHub OAuth token exchange failed",
        )
    return data["access_token"]


async def fetch_github_profile(access_token: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(
            "https://api.github.com/user",
            headers=github_headers(access_token),
        )
        data = response.json()
        if response.status_code < 400 and data.get("login") and not data.get("email"):
            data["email"] = await fetch_github_primary_email(client, access_token)
    if response.status_code >= 400 or not data.get("login"):
        raise error(502, data.get("message") or "GitHub profile lookup failed")
    return data


async def fetch_github_primary_email(client: httpx.AsyncClient, access_token: str) -> str:
    try:
        response = await client.get(
            "https://api.github.com/user/emails",
            headers=github_headers(access_token),
        )
        data = response.json()
    except Exception:
        return ""
    if response.status_code >= 400 or not isinstance(data, list):
        return ""
    verified = [
        item
        for item in data
        if isinstance(item, dict) and item.get("email") and item.get("verified") is True
    ]
    primary = next((item for item in verified if item.get("primary") is True), None)
    return str((primary or (verified[0] if verified else {})).get("email") or "")


async def promote_org_admin_if_needed(
    request: Request,
    user: dict[str, Any],
    access_token: str = "",
) -> None:
    settings = await runtime_settings_for_app(request.app)
    if not settings.github_admin_org or is_admin(user):
        return

    org = settings.github_admin_org
    login = str(user.get("github_login") or "").strip()
    is_member = False

    if access_token:
        try:
            is_member = await is_github_org_member(org, access_token)
        except httpx.HTTPError as exc:
            LOGGER.warning("GitHub OAuth membership check failed: %s", type(exc).__name__)

    if not is_member and login:
        site_token = first_github_api_token(settings.github_api_token)
        if site_token:
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(
                        f"https://api.github.com/orgs/{quote(org, safe='')}/members/{quote(login, safe='')}",
                        headers=github_headers(site_token),
                    )
                is_member = response.status_code == 204
            except httpx.HTTPError as exc:
                LOGGER.warning("GitHub site-token membership check failed: %s", type(exc).__name__)

    if is_member:
        await call_store(request, "update_user_role", user["id"], "admin")


async def is_github_org_member(org: str, access_token: str) -> bool:
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(
            f"https://api.github.com/user/memberships/orgs/{org}",
            headers=github_headers(access_token),
        )
    if response.status_code == 404:
        return False
    data = response.json()
    return response.status_code < 400 and data.get("state") == "active"


def github_headers(access_token: str) -> dict[str, str]:
    return {
        "accept": "application/vnd.github+json",
        "authorization": f"Bearer {access_token}",
        "user-agent": "astrbot-community-plugins",
    }


def github_public_headers() -> dict[str, str]:
    return {
        "accept": "application/vnd.github+json",
        "user-agent": "astrbot-community-plugins",
    }


def parse_github_api_tokens(value: str) -> list[str]:
    return [token.strip() for token in re.split(r"[\n,;]+", value or "") if token.strip()]


def is_github_api_token_disabled(token: str, statuses: dict[str, dict[str, Any]] | None) -> bool:
    if not statuses:
        return False
    return bool((statuses.get(github_api_token_hash(token)) or {}).get("disabled"))


def first_github_api_token(
    value: str,
    statuses: dict[str, dict[str, Any]] | None = None,
) -> str:
    tokens = parse_github_api_tokens(value)
    for token in tokens:
        if not is_github_api_token_disabled(token, statuses):
            return token
    return ""


def next_system_github_api_token(
    app: FastAPI,
    settings: Settings,
    statuses: dict[str, dict[str, Any]] | None = None,
) -> str:
    tokens = parse_github_api_tokens(settings.github_api_token)
    if not tokens:
        return ""
    active_tokens = [token for token in tokens if not is_github_api_token_disabled(token, statuses)]
    if not active_tokens:
        return ""
    index = int(getattr(app.state, "github_api_token_index", 0) or 0)
    app.state.github_api_token_index = index + 1
    return active_tokens[index % len(active_tokens)]


def github_api_headers(
    user: dict[str, Any] | None = None,
    settings: Settings | None = None,
    token: str = "",
    token_statuses: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str]:
    token = str(token or (user or {}).get("github_token") or "").strip()
    if not token and settings:
        token = first_github_api_token(settings.github_api_token, token_statuses)
    if not token:
        return github_public_headers()
    return {
        **github_public_headers(),
        "authorization": f"Bearer {token}",
    }


async def all_api_keys(request: Request) -> list[ApiKey | Mapping[str, Any]]:
    settings = get_settings(request)
    return [*settings.api_keys, *await call_store(request, "list_api_keys")]


def public_api_key(key: ApiKey | Mapping[str, Any], include_key: bool = False) -> dict[str, Any]:
    if isinstance(key, ApiKey):
        return {"name": key.name, "scopes": list(key.scopes)}
    data = {
        "id": key.get("id"),
        "name": key.get("name"),
        "scopes": key.get("scopes", []),
        "created_at": key.get("created_at"),
    }
    if include_key:
        data["key"] = key.get("key", "")
    return data


def error(status_code: int, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail=message)


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


app = create_app()
