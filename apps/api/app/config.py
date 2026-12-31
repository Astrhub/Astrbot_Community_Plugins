from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from .env_file import read_env_file

DEFAULT_ENV_FILE_PATH = Path(__file__).resolve().parents[1] / ".env"
DEFAULT_STORAGE_MODE = "postgres"
DEFAULT_LOCAL_DATA_FILENAME = "market-state.json"
DEFAULT_SITE_ICON_URL = "/logo.webp"
DEFAULT_SITE_NAME = "Astrhub 插件市场"
DEFAULT_SITE_SUBTITLE = "全新社区插件市场"
DEFAULT_SITE_DESCRIPTION = "发现、评价和提交 AstrBot 插件。"
DEFAULT_SITE_DOCS_URL = "https://docs.astrbot.app/dev/star/plugin-new.html"
DEFAULT_LOGIN_AGREEMENT_TEXT = ""
DEFAULT_SERVICE_TERMS_TEXT = ""
DEFAULT_EMAIL_PROVIDER = "disabled"
DEFAULT_MARKET_REVIEW_MODE = "manual"
MARKET_REVIEW_MODES = frozenset({"off", "manual", "external"})
DEFAULT_EMAIL_FROM_NAME = "Astrhub Plugins Market"
DEFAULT_SMTP_AUTH_METHOD = "auto"
DEFAULT_SMTP_ENCRYPTION = "auto"
DEFAULT_GITHUB_METADATA_SYNC_INTERVAL_SECONDS = 60 * 60
MIN_GITHUB_METADATA_SYNC_INTERVAL_SECONDS = 5 * 60
MAX_GITHUB_METADATA_SYNC_INTERVAL_SECONDS = 24 * 60 * 60
DEFAULT_ARTIFACT_LOCAL_ROOT = "/var/lib/astrbot-market/artifacts"
DEFAULT_ARTIFACT_MAX_UPLOAD_BYTES = 32 * 1024 * 1024
DEFAULT_ARTIFACT_MAX_UNPACKED_BYTES = 128 * 1024 * 1024
DEFAULT_ARTIFACT_MAX_FILE_BYTES = 8 * 1024 * 1024
DEFAULT_ARTIFACT_MAX_FILES = 2000
DEFAULT_SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 7
DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 365
MAX_COOKIE_MAX_AGE_SECONDS = 60 * 60 * 24 * 400
EXTERNAL_REVIEW_CALLBACK_PATH = "/v1/internal/artifacts/review-callback"
_EXTERNAL_REVIEW_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_EXTERNAL_REVIEW_HTTP_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fc00::/7"),
)


@dataclass(frozen=True)
class ApiKey:
    name: str
    key: str
    scopes: tuple[str, ...]


@dataclass(frozen=True)
class MarketReviewSettings:
    mode: str
    auto_approve_enabled: bool
    explicit: bool = True


@dataclass(frozen=True)
class ArtifactReviewSettings:
    enabled: bool
    auto_approve_enabled: bool
    runtime_enabled: bool
    runtime_container_image: str
    runtime_result_root: str
    llm_enabled: bool
    llm_config_ref: str
    llm_provider: str
    llm_model: str
    llm_endpoint_url: str
    llm_api_key: str
    clamav_enabled: bool
    clamav_config_ref: str
    clamav_host: str
    clamav_port: int
    clamav_timezone: str
    yara_enabled: bool
    yara_ruleset_version: str
    yara_ruleset_path: str
    yara_ruleset_source: str
    yara_ruleset_activated_at: str
    dependency_enabled: bool
    dependency_config_ref: str
    dependency_advisory_url: str
    dependency_advisory_path: str
    dependency_api_token: str

    def component_configuration(self) -> dict[str, dict[str, object]]:
        llm = _review_component_configuration(
            self.llm_enabled,
            {
                "llm_config_ref_missing": self.llm_config_ref,
                "llm_provider_missing": self.llm_provider,
                "llm_model_missing": self.llm_model,
                "llm_endpoint_url_missing": self.llm_endpoint_url,
                "llm_api_key_missing": self.llm_api_key,
            },
        )
        if self.llm_enabled and self.llm_provider not in {"openai", "openai-compatible"}:
            llm = _degraded_review_component(llm, "llm_provider_unsupported")
        if (
            self.llm_enabled
            and self.llm_endpoint_url
            and not _valid_llm_endpoint(self.llm_endpoint_url)
        ):
            llm = _degraded_review_component(llm, "llm_endpoint_url_invalid")
        yara = _review_component_configuration(
            self.yara_enabled,
            {
                "yara_ruleset_version_missing": self.yara_ruleset_version,
                "yara_ruleset_path_missing": self.yara_ruleset_path,
                "yara_ruleset_source_missing": self.yara_ruleset_source,
                "yara_ruleset_activation_missing": self.yara_ruleset_activated_at,
            },
        )
        if (
            self.yara_enabled
            and self.yara_ruleset_path
            and not Path(self.yara_ruleset_path).is_absolute()
        ):
            yara = _degraded_review_component(yara, "yara_ruleset_path_invalid")
        if (
            self.yara_enabled
            and self.yara_ruleset_source
            and not _valid_public_identifier(self.yara_ruleset_source)
        ):
            yara = _degraded_review_component(yara, "yara_ruleset_source_invalid")
        if (
            self.yara_enabled
            and self.yara_ruleset_activated_at
            and not _valid_timestamp(self.yara_ruleset_activated_at)
        ):
            yara = _degraded_review_component(yara, "yara_ruleset_activation_invalid")
        runtime = _review_component_configuration(
            self.runtime_enabled,
            {
                "runtime_container_image_missing": self.runtime_container_image,
                "runtime_result_root_missing": self.runtime_result_root,
            },
        )
        if self.runtime_enabled and not _valid_runtime_image_reference(
            self.runtime_container_image
        ):
            runtime = _degraded_review_component(runtime, "runtime_container_image_invalid")
        if self.runtime_enabled and not Path(self.runtime_result_root).is_absolute():
            runtime = _degraded_review_component(runtime, "runtime_result_root_invalid")
        dependency = _review_component_configuration(
            self.dependency_enabled,
            {"dependency_config_ref_missing": self.dependency_config_ref},
        )
        if self.dependency_enabled and not (
            self.dependency_advisory_path or self.dependency_advisory_url
        ):
            dependency = _degraded_review_component(
                dependency,
                "dependency_advisory_source_missing",
            )
        if self.dependency_advisory_path and self.dependency_advisory_url:
            dependency = _degraded_review_component(
                dependency,
                "dependency_advisory_source_ambiguous",
            )
        if self.dependency_advisory_path and not Path(self.dependency_advisory_path).is_absolute():
            dependency = _degraded_review_component(
                dependency,
                "dependency_advisory_path_invalid",
            )
        if self.dependency_advisory_url and not _valid_dependency_endpoint(
            self.dependency_advisory_url
        ):
            dependency = _degraded_review_component(
                dependency,
                "dependency_advisory_url_invalid",
            )
        return {
            "runtime": runtime,
            "llm": llm,
            "clamav": _review_component_configuration(
                self.clamav_enabled,
                {
                    "clamav_config_ref_missing": self.clamav_config_ref,
                    "clamav_host_missing": self.clamav_host,
                },
            ),
            "yara": yara,
            "dependency": dependency,
        }

    def public_status(self) -> dict[str, object]:
        components = self.component_configuration()
        components["policy"] = _review_component_status(
            enabled=self.enabled,
            configured=False,
            ready=False,
            reasons=["active_policy_unknown"] if self.enabled else [],
        )
        return {
            "enabled": self.enabled,
            "configured": False,
            "ready": False,
            "degraded": self.enabled,
            "auto_approve_enabled": self.auto_approve_enabled,
            "components": components,
        }


@dataclass(frozen=True)
class ExternalReviewSettings:
    endpoint: str = ""
    callback_url: str = ""
    reviewer_id: str = ""
    signing_key_id: str = ""
    signing_private_key: str = field(default="", repr=False)
    signing_private_key_path: str = field(default="", repr=False)
    peer_public_keys: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    queue_timeout_seconds: int = 1800
    execution_timeout_seconds: int = 300
    heartbeat_interval_seconds: int = 15
    heartbeat_stale_seconds: int = 60
    total_deadline_seconds: int = 2100
    max_attempts: int = 2
    reconcile_interval_seconds: int = 15
    reconcile_backoff_max_seconds: int = 120
    max_inflight: int = 8
    http_timeout_seconds: int = 10
    queue_wait_alert_seconds: int = 900
    progress_retention_days: int = 30
    callback_max_bytes: int = 1_048_576
    heartbeat_max_bytes: int = 16_384
    runtime_image_digest: str = ""

    def __post_init__(self) -> None:
        normalized_endpoint = _validate_external_review_endpoint(self.endpoint)
        normalized_callback = _validate_external_review_callback_url(self.callback_url)
        object.__setattr__(self, "endpoint", normalized_endpoint)
        object.__setattr__(self, "callback_url", normalized_callback)

        reviewer_id = self.reviewer_id.strip()
        if reviewer_id and not _EXTERNAL_REVIEW_IDENTIFIER.fullmatch(reviewer_id):
            raise ValueError("EXTERNAL_REVIEW_REVIEWER_ID must be a valid identifier")
        object.__setattr__(self, "reviewer_id", reviewer_id)

        signing_key_id = self.signing_key_id.strip()
        if signing_key_id and not _EXTERNAL_REVIEW_IDENTIFIER.fullmatch(signing_key_id):
            raise ValueError("EXTERNAL_REVIEW_SIGNING_KEY_ID must be a valid identifier")
        object.__setattr__(self, "signing_key_id", signing_key_id)

        normalized_peers = _normalize_peer_public_keys(
            self.peer_public_keys,
            default_reviewer_id=reviewer_id,
        )
        object.__setattr__(self, "peer_public_keys", normalized_peers)

        if not 30 <= self.queue_timeout_seconds <= 7200:
            raise ValueError("EXTERNAL_REVIEW_QUEUE_TIMEOUT_SECONDS must be between 30 and 7200")
        if not 30 <= self.execution_timeout_seconds <= 3600:
            raise ValueError(
                "EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS must be between 30 and 3600"
            )
        if self.execution_timeout_seconds >= self.queue_timeout_seconds:
            raise ValueError(
                "EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS must be shorter than queue timeout"
            )
        if not 5 <= self.heartbeat_interval_seconds <= 120:
            raise ValueError("EXTERNAL_REVIEW_HEARTBEAT_INTERVAL_SECONDS must be between 5 and 120")
        if not 15 <= self.heartbeat_stale_seconds <= 600:
            raise ValueError("EXTERNAL_REVIEW_HEARTBEAT_STALE_SECONDS must be between 15 and 600")
        if self.heartbeat_stale_seconds <= self.heartbeat_interval_seconds:
            raise ValueError(
                "EXTERNAL_REVIEW_HEARTBEAT_STALE_SECONDS must exceed heartbeat interval"
            )
        if self.total_deadline_seconds < self.queue_timeout_seconds:
            raise ValueError(
                "EXTERNAL_REVIEW_TOTAL_DEADLINE_SECONDS cannot be shorter than queue timeout"
            )
        if not 1 <= self.max_attempts <= 100:
            raise ValueError("EXTERNAL_REVIEW_MAX_ATTEMPTS must be between 1 and 100")
        if self.reconcile_interval_seconds < 1:
            raise ValueError("EXTERNAL_REVIEW_RECONCILE_INTERVAL_SECONDS must be positive")
        if self.reconcile_backoff_max_seconds < self.reconcile_interval_seconds:
            raise ValueError(
                "EXTERNAL_REVIEW_RECONCILE_BACKOFF_MAX_SECONDS must be at least reconcile interval"
            )
        if self.max_inflight < 1:
            raise ValueError("EXTERNAL_REVIEW_MAX_INFLIGHT must be positive")
        if self.http_timeout_seconds < 1:
            raise ValueError("EXTERNAL_REVIEW_HTTP_TIMEOUT_SECONDS must be positive")
        if self.queue_wait_alert_seconds < 1:
            raise ValueError("EXTERNAL_REVIEW_QUEUE_WAIT_ALERT_SECONDS must be positive")
        if self.progress_retention_days < 1:
            raise ValueError("EXTERNAL_REVIEW_PROGRESS_RETENTION_DAYS must be positive")
        if self.callback_max_bytes < 1024:
            raise ValueError("EXTERNAL_REVIEW_CALLBACK_MAX_BYTES must be at least 1024")
        if not 1024 <= self.heartbeat_max_bytes <= 16_384:
            raise ValueError("EXTERNAL_REVIEW_HEARTBEAT_MAX_BYTES must be between 1024 and 16384")
        if self.runtime_image_digest and not re.fullmatch(
            r"sha256:[a-f0-9]{64}", self.runtime_image_digest
        ):
            raise ValueError("EXTERNAL_REVIEW_RUNTIME_IMAGE_DIGEST must be a sha256 digest")

    @property
    def configured(self) -> bool:
        return not self.validation_errors()

    @property
    def callback_path(self) -> str:
        if not self.callback_url:
            return EXTERNAL_REVIEW_CALLBACK_PATH
        return urlsplit(self.callback_url).path

    def registered_reviewer_ids(self) -> tuple[str, ...]:
        ids = set(self.peer_public_keys.keys())
        if self.reviewer_id:
            ids.add(self.reviewer_id)
        return tuple(sorted(ids))

    def validation_errors(self) -> tuple[str, ...]:
        errors: list[str] = []
        if not self.endpoint:
            errors.append("external_review_endpoint_missing")
        if not self.callback_url:
            errors.append("external_review_callback_url_missing")
        if not self.reviewer_id:
            errors.append("external_review_reviewer_id_missing")
        if not self.signing_key_id:
            errors.append("external_review_signing_key_id_missing")
        if not (self.signing_private_key or self.signing_private_key_path):
            errors.append("external_review_signing_private_key_missing")
        if not self.peer_public_keys:
            errors.append("external_review_peer_public_keys_missing")
        elif self.reviewer_id and self.reviewer_id not in self.peer_public_keys:
            errors.append("external_review_peer_public_key_missing_for_reviewer")
        return tuple(errors)


@dataclass(frozen=True)
class ArtifactSettings:
    enabled: bool
    storage_backend: str
    local_root: str
    cdn_base_url: str
    s3_endpoint_url: str
    s3_region: str
    s3_access_key_id: str
    s3_secret_access_key: str
    quarantine_bucket: str
    published_bucket: str
    max_upload_bytes: int
    max_unpacked_bytes: int
    max_file_bytes: int
    max_files: int
    max_compression_ratio: int
    max_path_depth: int
    submission_rpm: int
    job_lease_seconds: int
    worker_poll_seconds: int
    quarantine_retention_days: int
    review: ArtifactReviewSettings
    review_maintenance: bool = False
    external_review: ExternalReviewSettings = field(default_factory=ExternalReviewSettings)
    zip_precheck_rpm: int = 12
    zip_submission_rpm: int = 6
    zip_max_pending_plugins_per_user: int = 5

    def validation_errors(self, database_url: str) -> tuple[str, ...]:
        if not self.enabled:
            return ()
        errors: list[str] = []
        if not database_url:
            errors.append("database_url_missing")
        if not self.cdn_base_url:
            errors.append("cdn_base_url_missing")
        if self.storage_backend == "local":
            if not self.local_root:
                errors.append("local_root_missing")
        elif self.storage_backend == "s3":
            required = {
                "s3_endpoint_url_missing": self.s3_endpoint_url,
                "s3_access_key_id_missing": self.s3_access_key_id,
                "s3_secret_access_key_missing": self.s3_secret_access_key,
                "quarantine_bucket_missing": self.quarantine_bucket,
                "published_bucket_missing": self.published_bucket,
            }
            errors.extend(code for code, value in required.items() if not value)
        else:
            errors.append("storage_backend_invalid")
        return tuple(errors)

    def public_status(self, database_url: str) -> dict[str, object]:
        errors = self.validation_errors(database_url)
        return {
            "enabled": self.enabled,
            "ready": self.enabled and not errors,
            "storage_backend": self.storage_backend,
            "cdn_configured": bool(self.cdn_base_url),
            "database_configured": bool(database_url),
            "configuration_errors": list(errors),
            "limits": {
                "max_upload_bytes": self.max_upload_bytes,
                "max_unpacked_bytes": self.max_unpacked_bytes,
                "max_file_bytes": self.max_file_bytes,
                "max_files": self.max_files,
            },
            "review": self.review.public_status(),
        }


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    cors_origins: tuple[str, ...]
    env_file_path: str
    web_url: str
    github_client_id: str
    github_client_secret: str
    github_callback_url: str
    github_scope: str
    github_admin_org: str
    github_api_token: str
    github_metadata_sync_enabled: bool
    github_metadata_sync_interval_seconds: int
    site_name: str
    site_icon_url: str
    site_subtitle: str
    site_description: str
    site_contact_email: str
    site_docs_url: str
    github_login_enabled: bool
    public_login_enabled: bool
    email_registration_enabled: bool
    avatar_upload_enabled: bool
    email_verification_required: bool
    login_agreement_enabled: bool
    login_agreement_text: str
    service_terms_enabled: bool
    service_terms_text: str
    market_submissions_enabled: bool
    market_comments_enabled: bool
    market_likes_enabled: bool
    plugin_auto_approve_enabled: bool
    max_plugin_tags: int
    email_provider: str
    smtp_host: str
    smtp_port: int
    smtp_username: str
    smtp_password: str
    smtp_from: str
    smtp_from_name: str
    smtp_ssl: bool
    smtp_encryption: str
    smtp_auth_method: str
    smtp_validate_certs: bool
    cloudflare_email_account_id: str
    cloudflare_email_api_token: str
    cloudflare_email_from: str
    cloudflare_email_from_name: str
    email_daily_limit: int
    email_verification_daily_limit_per_user: int
    core_admin_username: str
    core_admin_password_hash: str
    database_url: str
    redis_url: str
    session_cookie_name: str
    oauth_state_cookie_name: str
    cookie_same_site: str
    cookie_secure: bool
    enable_dev_auth: bool
    session_max_age_seconds: int
    api_keys: tuple[ApiKey, ...]
    artifacts: ArtifactSettings
    trusted_session_max_age_seconds: int = DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS
    artifact_authorization_url: str = ""
    artifact_authorization_token: str = field(default="", repr=False)
    storage_mode: str = DEFAULT_STORAGE_MODE
    local_data_path: str = ""
    core_admin_password: str = field(default="", repr=False)
    oauth_credential_key: str = field(default="", repr=False)
    github_app_enabled: bool = False
    github_app_id: str = ""
    github_app_slug: str = ""
    github_app_client_id: str = ""
    github_app_callback_url: str = ""
    github_app_client_secret: str = field(default="", repr=False)
    github_app_private_key: str = field(default="", repr=False)
    github_app_webhook_secret: str = field(default="", repr=False)
    gitlab_login_enabled: bool = False
    gitlab_client_id: str = ""
    gitlab_client_secret: str = field(default="", repr=False)
    gitlab_callback_url: str = ""
    gitlab_scope: str = "read_user read_api"
    gitee_login_enabled: bool = False
    gitee_client_id: str = ""
    gitee_client_secret: str = field(default="", repr=False)
    gitee_callback_url: str = ""
    gitee_scope: str = "user_info projects"
    atomgit_login_enabled: bool = False
    atomgit_client_id: str = ""
    atomgit_client_secret: str = field(default="", repr=False)
    atomgit_callback_url: str = ""
    atomgit_scope: str = "read_user read_repository"
    atomgit_api_base_url: str = "https://api.atomgit.com"
    gitea_login_enabled: bool = False
    gitea_client_id: str = ""
    gitea_client_secret: str = field(default="", repr=False)
    gitea_callback_url: str = ""
    gitea_scope: str = "read:user read:repository read:organization"
    market_review_mode: str = DEFAULT_MARKET_REVIEW_MODE
    market_review_mode_explicit: bool = False
    market_review_auto_approve_enabled: bool = False

    @property
    def github_app_configured(self) -> bool:
        return all(
            value.strip()
            for value in (
                self.github_app_id,
                self.github_app_slug,
                self.github_app_client_id,
                self.github_app_client_secret,
                self.github_app_private_key,
            )
        )

    def is_local_storage(self) -> bool:
        return self.storage_mode == "local"

    def is_setup_required(self) -> bool:
        if self.is_local_storage():
            return not (
                self.core_admin_username
                and (self.core_admin_password_hash or self.core_admin_password)
            )
        return not self.database_url or not self.redis_url

    def missing_setup_fields(self) -> tuple[str, ...]:
        if self.is_local_storage():
            return ("core_admin",) if self.is_setup_required() else ()
        missing = []
        if not self.database_url:
            missing.append("database_url")
        if not self.redis_url:
            missing.append("redis_url")
        return tuple(missing)

    def with_updates(self, **changes: object) -> "Settings":
        updated_changes = dict(changes)
        if "market_review_mode" in updated_changes:
            updated_changes["market_review_mode"] = normalize_review_mode(
                str(updated_changes["market_review_mode"]), self.market_review_mode
            )
            if "market_review_mode_explicit" not in updated_changes:
                updated_changes["market_review_mode_explicit"] = True
            if "plugin_auto_approve_enabled" not in updated_changes:
                updated_changes["plugin_auto_approve_enabled"] = (
                    updated_changes["market_review_mode"] == "off"
                )
        elif "plugin_auto_approve_enabled" in updated_changes and self.market_review_mode_explicit:
            updated_changes["plugin_auto_approve_enabled"] = self.market_review_mode == "off"
        if (
            "market_review_auto_approve_enabled" in updated_changes
            and "artifacts" not in updated_changes
        ):
            auto_enabled = bool(updated_changes["market_review_auto_approve_enabled"])
            updated_changes["artifacts"] = replace(
                self.artifacts,
                review=replace(self.artifacts.review, auto_approve_enabled=auto_enabled),
            )
        return replace(self, **updated_changes)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    source = _normalize_env(os.environ if env is None else env)
    env_file_path = source.get("APP_ENV_FILE", str(DEFAULT_ENV_FILE_PATH))
    file_values = _normalize_env(read_env_file(env_file_path))
    merged = {**file_values, **source}
    storage_mode = _storage_mode(merged.get("MARKET_STORAGE_MODE"))
    local_data_path = merged.get("LOCAL_DATA_PATH", "").strip()
    if storage_mode == "local" and not local_data_path:
        local_data_path = str(
            Path(env_file_path).resolve().parent / "data" / DEFAULT_LOCAL_DATA_FILENAME
        )
    external_review = _load_external_review_settings(merged)
    legacy_plugin_auto = _bool(merged.get("PLUGIN_AUTO_APPROVE_ENABLED"))
    market_review_mode_explicit = "MARKET_REVIEW_MODE" in merged
    if market_review_mode_explicit:
        market_review_mode = normalize_review_mode(
            merged.get("MARKET_REVIEW_MODE"), DEFAULT_MARKET_REVIEW_MODE
        )
    elif external_review.configured or _bool(
        merged.get("ARTIFACT_ADVANCED_REVIEW_ENABLED"),
        default=_bool(merged.get("ARTIFACTS_ENABLED")),
    ):
        market_review_mode = "external"
    else:
        market_review_mode = DEFAULT_MARKET_REVIEW_MODE
    if "MARKET_REVIEW_AUTO_APPROVE_ENABLED" in merged:
        market_review_auto_approve_enabled = _bool(merged.get("MARKET_REVIEW_AUTO_APPROVE_ENABLED"))
    elif "ARTIFACT_AUTO_APPROVE_ENABLED" in merged:
        market_review_auto_approve_enabled = _bool(merged.get("ARTIFACT_AUTO_APPROVE_ENABLED"))
    else:
        market_review_auto_approve_enabled = False
    plugin_auto_approve_enabled = (
        market_review_mode == "off" if market_review_mode_explicit else legacy_plugin_auto
    )
    return Settings(
        storage_mode=storage_mode,
        local_data_path=local_data_path,
        market_review_mode=market_review_mode,
        market_review_mode_explicit=market_review_mode_explicit,
        market_review_auto_approve_enabled=market_review_auto_approve_enabled,
        core_admin_password=merged.get("CORE_ADMIN_PASSWORD", ""),
        oauth_credential_key=merged.get("OAUTH_CREDENTIAL_KEY", ""),
        github_app_enabled=_bool(merged.get("GITHUB_APP_ENABLED")),
        github_app_id=merged.get("GITHUB_APP_ID", "").strip(),
        github_app_slug=merged.get("GITHUB_APP_SLUG", "").strip(),
        github_app_client_id=merged.get("GITHUB_APP_CLIENT_ID", "").strip(),
        github_app_callback_url=merged.get("GITHUB_APP_CALLBACK_URL", "").strip(),
        github_app_client_secret=merged.get("GITHUB_APP_CLIENT_SECRET", ""),
        github_app_private_key=_github_app_private_key(merged),
        github_app_webhook_secret=merged.get("GITHUB_APP_WEBHOOK_SECRET", ""),
        gitlab_login_enabled=_bool(merged.get("GITLAB_LOGIN_ENABLED")),
        gitlab_client_id=merged.get("GITLAB_CLIENT_ID", ""),
        gitlab_client_secret=merged.get("GITLAB_CLIENT_SECRET", ""),
        gitlab_callback_url=merged.get(
            "GITLAB_CALLBACK_URL",
            f"{merged.get('WEB_URL', 'http://127.0.0.1:8787').rstrip('/')}/v1/auth/oauth/gitlab/callback",
        ),
        gitlab_scope=merged.get("GITLAB_SCOPE", "read_user read_api"),
        gitee_login_enabled=_bool(merged.get("GITEE_LOGIN_ENABLED")),
        gitee_client_id=merged.get("GITEE_CLIENT_ID", ""),
        gitee_client_secret=merged.get("GITEE_CLIENT_SECRET", ""),
        gitee_callback_url=merged.get(
            "GITEE_CALLBACK_URL",
            f"{merged.get('WEB_URL', 'http://127.0.0.1:8787').rstrip('/')}/v1/auth/oauth/gitee/callback",
        ),
        gitee_scope=merged.get("GITEE_SCOPE", "user_info projects"),
        atomgit_login_enabled=_bool(merged.get("ATOMGIT_LOGIN_ENABLED")),
        atomgit_client_id=merged.get("ATOMGIT_CLIENT_ID", ""),
        atomgit_client_secret=merged.get("ATOMGIT_CLIENT_SECRET", ""),
        atomgit_callback_url=merged.get(
            "ATOMGIT_CALLBACK_URL",
            f"{merged.get('WEB_URL', 'http://127.0.0.1:8787').rstrip('/')}/v1/auth/oauth/atomgit/callback",
        ),
        atomgit_scope=merged.get("ATOMGIT_SCOPE", "read_user read_repository"),
        atomgit_api_base_url=merged.get("ATOMGIT_API_BASE_URL", "https://api.atomgit.com"),
        gitea_login_enabled=_bool(merged.get("GITEA_LOGIN_ENABLED")),
        gitea_client_id=merged.get("GITEA_CLIENT_ID", ""),
        gitea_client_secret=merged.get("GITEA_CLIENT_SECRET", ""),
        gitea_callback_url=merged.get(
            "GITEA_CALLBACK_URL",
            f"{merged.get('WEB_URL', 'http://127.0.0.1:8787').rstrip('/')}/v1/auth/oauth/gitea/callback",
        ),
        gitea_scope=merged.get("GITEA_SCOPE", "read:user read:repository read:organization"),
        artifact_authorization_url=merged.get("ARTIFACT_AUTHORIZATION_URL", ""),
        artifact_authorization_token=merged.get("ARTIFACT_AUTHORIZATION_TOKEN", ""),
        host=merged.get("HOST", "127.0.0.1"),
        port=_int(merged.get("PORT"), 8787),
        cors_origins=_list(
            merged.get("CORS_ORIGIN", "http://127.0.0.1:3000,http://localhost:3000")
        ),
        env_file_path=env_file_path,
        web_url=merged.get("WEB_URL", "http://127.0.0.1:8787"),
        github_client_id=merged.get("GITHUB_CLIENT_ID", ""),
        github_client_secret=merged.get("GITHUB_CLIENT_SECRET", ""),
        github_callback_url=merged.get(
            "GITHUB_CALLBACK_URL",
            "http://127.0.0.1:8787/v1/auth/github/callback",
        ),
        github_scope=merged.get("GITHUB_SCOPE", "read:user user:email read:org"),
        github_admin_org=merged.get("GITHUB_ADMIN_ORG", ""),
        github_api_token=merged.get("GITHUB_API_TOKEN", ""),
        github_metadata_sync_enabled=_bool(
            merged.get("GITHUB_METADATA_SYNC_ENABLED"),
            default=True,
        ),
        github_metadata_sync_interval_seconds=_bounded_int(
            merged.get("GITHUB_METADATA_SYNC_INTERVAL_SECONDS"),
            DEFAULT_GITHUB_METADATA_SYNC_INTERVAL_SECONDS,
            MIN_GITHUB_METADATA_SYNC_INTERVAL_SECONDS,
            MAX_GITHUB_METADATA_SYNC_INTERVAL_SECONDS,
        ),
        site_name=merged.get("SITE_NAME", DEFAULT_SITE_NAME),
        site_icon_url=merged.get("SITE_ICON_URL", DEFAULT_SITE_ICON_URL),
        site_subtitle=merged.get("SITE_SUBTITLE", DEFAULT_SITE_SUBTITLE),
        site_description=merged.get("SITE_DESCRIPTION", DEFAULT_SITE_DESCRIPTION),
        site_contact_email=merged.get("SITE_CONTACT_EMAIL", ""),
        site_docs_url=merged.get("SITE_DOCS_URL", DEFAULT_SITE_DOCS_URL),
        github_login_enabled=_bool(merged.get("GITHUB_LOGIN_ENABLED")),
        public_login_enabled=_bool(merged.get("PUBLIC_LOGIN_ENABLED"), default=True),
        email_registration_enabled=_bool(merged.get("EMAIL_REGISTRATION_ENABLED"), default=False),
        avatar_upload_enabled=_bool(merged.get("AVATAR_UPLOAD_ENABLED"), default=True),
        email_verification_required=_bool(merged.get("EMAIL_VERIFICATION_REQUIRED"), default=True),
        login_agreement_enabled=_bool(merged.get("LOGIN_AGREEMENT_ENABLED")),
        login_agreement_text=merged.get("LOGIN_AGREEMENT_TEXT", DEFAULT_LOGIN_AGREEMENT_TEXT),
        service_terms_enabled=_bool(merged.get("SERVICE_TERMS_ENABLED")),
        service_terms_text=merged.get("SERVICE_TERMS_TEXT", DEFAULT_SERVICE_TERMS_TEXT),
        market_submissions_enabled=_bool(merged.get("MARKET_SUBMISSIONS_ENABLED"), default=True),
        market_comments_enabled=_bool(merged.get("MARKET_COMMENTS_ENABLED"), default=True),
        market_likes_enabled=_bool(merged.get("MARKET_LIKES_ENABLED"), default=True),
        plugin_auto_approve_enabled=plugin_auto_approve_enabled,
        max_plugin_tags=plugin_tag_limit(merged.get("MAX_PLUGIN_TAGS")),
        email_provider=_email_provider(merged.get("EMAIL_PROVIDER", DEFAULT_EMAIL_PROVIDER)),
        smtp_host=merged.get("SMTP_HOST", ""),
        smtp_port=_int(merged.get("SMTP_PORT"), 587),
        smtp_username=merged.get("SMTP_USERNAME", ""),
        smtp_password=merged.get("SMTP_PASSWORD", ""),
        smtp_from=merged.get("SMTP_FROM", ""),
        smtp_from_name=merged.get("SMTP_FROM_NAME", DEFAULT_EMAIL_FROM_NAME).strip()
        or DEFAULT_EMAIL_FROM_NAME,
        smtp_ssl=normalize_smtp_encryption(merged.get("SMTP_ENCRYPTION")) == "ssl_tls",
        smtp_encryption=normalize_smtp_encryption(merged.get("SMTP_ENCRYPTION")),
        smtp_auth_method=normalize_smtp_auth_method(
            merged.get("SMTP_AUTH_METHOD", DEFAULT_SMTP_AUTH_METHOD)
        ),
        smtp_validate_certs=_bool(merged.get("SMTP_VALIDATE_CERTS"), default=True),
        cloudflare_email_account_id=merged.get("CLOUDFLARE_EMAIL_ACCOUNT_ID", ""),
        cloudflare_email_api_token=merged.get("CLOUDFLARE_EMAIL_API_TOKEN", ""),
        cloudflare_email_from=merged.get("CLOUDFLARE_EMAIL_FROM", ""),
        cloudflare_email_from_name=merged.get(
            "CLOUDFLARE_EMAIL_FROM_NAME", DEFAULT_EMAIL_FROM_NAME
        ).strip()
        or DEFAULT_EMAIL_FROM_NAME,
        email_daily_limit=max(0, _int(merged.get("EMAIL_DAILY_LIMIT"), 0)),
        email_verification_daily_limit_per_user=max(
            0, _int(merged.get("EMAIL_VERIFICATION_DAILY_LIMIT_PER_USER"), 5)
        ),
        core_admin_username=merged.get("CORE_ADMIN_USERNAME", ""),
        core_admin_password_hash=merged.get("CORE_ADMIN_PASSWORD_HASH", ""),
        database_url=merged.get("DATABASE_URL", ""),
        redis_url=merged.get("REDIS_URL", ""),
        session_cookie_name=merged.get("SESSION_COOKIE_NAME", "astrbot_market_session"),
        oauth_state_cookie_name=merged.get("OAUTH_STATE_COOKIE_NAME", "astrbot_market_oauth_state"),
        cookie_same_site=merged.get("COOKIE_SAME_SITE", "Lax"),
        cookie_secure=_bool(merged.get("COOKIE_SECURE")),
        enable_dev_auth=_bool(merged.get("ENABLE_DEV_AUTH")),
        session_max_age_seconds=_bounded_int(
            merged.get("SESSION_MAX_AGE_SECONDS"),
            DEFAULT_SESSION_MAX_AGE_SECONDS,
            1,
            MAX_COOKIE_MAX_AGE_SECONDS,
        ),
        trusted_session_max_age_seconds=_bounded_int(
            merged.get("TRUSTED_SESSION_MAX_AGE_SECONDS"),
            DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS,
            1,
            MAX_COOKIE_MAX_AGE_SECONDS,
        ),
        api_keys=parse_api_keys(merged.get("MARKET_API_KEYS", "")),
        artifacts=ArtifactSettings(
            enabled=_bool(merged.get("ARTIFACTS_ENABLED")),
            storage_backend=_choice(
                merged.get("ARTIFACT_STORAGE_BACKEND"),
                {"local", "s3"},
                "local",
            ),
            local_root=merged.get("ARTIFACT_LOCAL_ROOT", DEFAULT_ARTIFACT_LOCAL_ROOT),
            cdn_base_url=merged.get("ARTIFACT_CDN_BASE_URL", "").rstrip("/"),
            s3_endpoint_url=merged.get("ARTIFACT_S3_ENDPOINT_URL", ""),
            s3_region=merged.get("ARTIFACT_S3_REGION", "auto"),
            s3_access_key_id=merged.get("ARTIFACT_S3_ACCESS_KEY_ID", ""),
            s3_secret_access_key=merged.get("ARTIFACT_S3_SECRET_ACCESS_KEY", ""),
            quarantine_bucket=merged.get("ARTIFACT_QUARANTINE_BUCKET", ""),
            published_bucket=merged.get("ARTIFACT_PUBLISHED_BUCKET", ""),
            max_upload_bytes=max(
                1,
                _int(merged.get("ARTIFACT_MAX_UPLOAD_BYTES"), DEFAULT_ARTIFACT_MAX_UPLOAD_BYTES),
            ),
            max_unpacked_bytes=max(
                1,
                _int(
                    merged.get("ARTIFACT_MAX_UNPACKED_BYTES"),
                    DEFAULT_ARTIFACT_MAX_UNPACKED_BYTES,
                ),
            ),
            max_file_bytes=max(
                1,
                _int(merged.get("ARTIFACT_MAX_FILE_BYTES"), DEFAULT_ARTIFACT_MAX_FILE_BYTES),
            ),
            max_files=max(1, _int(merged.get("ARTIFACT_MAX_FILES"), DEFAULT_ARTIFACT_MAX_FILES)),
            max_compression_ratio=max(1, _int(merged.get("ARTIFACT_MAX_COMPRESSION_RATIO"), 100)),
            max_path_depth=max(1, _int(merged.get("ARTIFACT_MAX_PATH_DEPTH"), 16)),
            submission_rpm=max(0, _int(merged.get("ARTIFACT_SUBMISSION_RPM"), 6)),
            zip_precheck_rpm=max(0, _int(merged.get("ZIP_PRECHECK_RPM"), 12)),
            zip_submission_rpm=max(0, _int(merged.get("ZIP_SUBMISSION_RPM"), 6)),
            zip_max_pending_plugins_per_user=max(
                0, _int(merged.get("ZIP_MAX_PENDING_PLUGINS_PER_USER"), 5)
            ),
            job_lease_seconds=max(30, _int(merged.get("ARTIFACT_JOB_LEASE_SECONDS"), 300)),
            worker_poll_seconds=max(1, _int(merged.get("ARTIFACT_WORKER_POLL_SECONDS"), 2)),
            quarantine_retention_days=max(
                1, _int(merged.get("ARTIFACT_QUARANTINE_RETENTION_DAYS"), 30)
            ),
            review=ArtifactReviewSettings(
                enabled=_bool(
                    merged.get("ARTIFACT_ADVANCED_REVIEW_ENABLED"),
                    default=_bool(merged.get("ARTIFACTS_ENABLED")),
                ),
                auto_approve_enabled=market_review_auto_approve_enabled,
                runtime_enabled=_bool(merged.get("ARTIFACT_RUNTIME_REVIEW_ENABLED")),
                runtime_container_image=merged.get("ARTIFACT_RUNTIME_CONTAINER_IMAGE", ""),
                runtime_result_root=merged.get(
                    "ARTIFACT_RUNTIME_RESULT_ROOT",
                    "/var/lib/astrbot-runtime-results",
                ),
                llm_enabled=_bool(merged.get("ARTIFACT_LLM_REVIEW_ENABLED")),
                llm_config_ref=merged.get("ARTIFACT_LLM_CONFIG_REF", "config:llm-default"),
                llm_provider=merged.get("ARTIFACT_LLM_PROVIDER", ""),
                llm_model=merged.get("ARTIFACT_LLM_MODEL", ""),
                llm_endpoint_url=merged.get("ARTIFACT_LLM_ENDPOINT_URL", ""),
                llm_api_key=merged.get("ARTIFACT_LLM_API_KEY", ""),
                clamav_enabled=_bool(merged.get("ARTIFACT_CLAMAV_ENABLED")),
                clamav_config_ref=merged.get(
                    "ARTIFACT_CLAMAV_CONFIG_REF",
                    "config:clamav-default",
                ),
                clamav_host=merged.get("ARTIFACT_CLAMAV_HOST", ""),
                clamav_port=max(1, min(65535, _int(merged.get("ARTIFACT_CLAMAV_PORT"), 3310))),
                clamav_timezone=merged.get("ARTIFACT_CLAMAV_TIMEZONE", "UTC"),
                yara_enabled=_bool(merged.get("ARTIFACT_YARA_ENABLED")),
                yara_ruleset_version=merged.get("ARTIFACT_YARA_RULESET_VERSION", ""),
                yara_ruleset_path=merged.get("ARTIFACT_YARA_RULESET_PATH", ""),
                yara_ruleset_source=merged.get("ARTIFACT_YARA_RULESET_SOURCE", "deployment"),
                yara_ruleset_activated_at=merged.get(
                    "ARTIFACT_YARA_RULESET_ACTIVATED_AT",
                    "",
                ),
                dependency_enabled=_bool(merged.get("ARTIFACT_DEPENDENCY_REVIEW_ENABLED")),
                dependency_config_ref=merged.get(
                    "ARTIFACT_DEPENDENCY_CONFIG_REF",
                    "config:dependency-default",
                ),
                dependency_advisory_url=merged.get("ARTIFACT_DEPENDENCY_ADVISORY_URL", ""),
                dependency_advisory_path=merged.get(
                    "ARTIFACT_DEPENDENCY_ADVISORY_PATH",
                    "",
                ),
                dependency_api_token=merged.get("ARTIFACT_DEPENDENCY_API_TOKEN", ""),
            ),
            review_maintenance=_bool(merged.get("ARTIFACT_REVIEW_MAINTENANCE")),
            external_review=external_review,
        ),
    )


def _review_component_configuration(
    enabled: bool,
    required: Mapping[str, str],
) -> dict[str, object]:
    missing = [code for code, value in required.items() if not str(value or "").strip()]
    return _review_component_status(
        enabled=enabled,
        configured=enabled and not missing,
        ready=False,
        reasons=(missing or ["health_unknown"]) if enabled else [],
    )


def _review_component_status(
    *,
    enabled: bool,
    configured: bool,
    ready: bool,
    reasons: list[str],
) -> dict[str, object]:
    degraded = enabled and not ready
    status = "disabled"
    if enabled:
        status = "ready" if ready else "degraded"
    return {
        "enabled": enabled,
        "configured": configured,
        "ready": ready,
        "degraded": degraded,
        "status": status,
        "reasons": reasons,
    }


def _degraded_review_component(
    component: dict[str, object],
    reason: str,
) -> dict[str, object]:
    raw_reasons = component.get("reasons")
    reasons = [str(item) for item in raw_reasons] if isinstance(raw_reasons, list) else []
    if reason not in reasons:
        reasons.append(reason)
    return {
        **component,
        "configured": False,
        "ready": False,
        "degraded": True,
        "status": "degraded",
        "reasons": reasons,
    }


def _valid_llm_endpoint(value: str) -> bool:
    try:
        parsed = urlsplit(value.strip())
        parsed.port
    except ValueError:
        return False
    loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    return bool(
        parsed.scheme in ({"https", "http"} if loopback else {"https"})
        and parsed.hostname
        and parsed.path
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
    )


def _valid_runtime_image_reference(value: str) -> bool:
    normalized = value.strip()
    if normalized.startswith("sha256:"):
        return bool(re.fullmatch(r"sha256:[a-f0-9]{64}", normalized))
    if normalized.count("@") != 1 or "://" in normalized or "?" in normalized or "#" in normalized:
        return False
    repository, digest = normalized.rsplit("@", 1)
    return bool(
        repository
        and len(repository) <= 255
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", repository)
        and ".." not in repository
        and "//" not in repository
        and re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
    )


def runtime_image_digest(value: str) -> str:
    normalized = value.strip()
    if not _valid_runtime_image_reference(normalized):
        return ""
    return normalized.rsplit("@", 1)[-1]


def _valid_dependency_endpoint(value: str) -> bool:
    try:
        parsed = urlsplit(value.strip())
        parsed.port
    except ValueError:
        return False
    if not (
        parsed.scheme == "https"
        and parsed.hostname
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
    ):
        return False
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return True
    return address.is_global


def _valid_public_identifier(value: str) -> bool:
    normalized = str(value or "").strip()
    return bool(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", normalized) and "://" not in normalized
    )


def _valid_timestamp(value: str) -> bool:
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _github_app_private_key(env: Mapping[str, str]) -> str:
    inline = env.get("GITHUB_APP_PRIVATE_KEY", "")
    key_file = env.get("GITHUB_APP_PRIVATE_KEY_PATH", "")
    if inline and key_file:
        raise ValueError("Set only one of GITHUB_APP_PRIVATE_KEY and GITHUB_APP_PRIVATE_KEY_PATH")
    if key_file:
        try:
            return Path(key_file).read_text(encoding="utf-8")
        except (OSError, ValueError):
            raise ValueError("Cannot read GITHUB_APP_PRIVATE_KEY_PATH as UTF-8") from None
    return inline.replace("\\n", "\n")


def _load_external_review_settings(env: Mapping[str, str]) -> ExternalReviewSettings:
    reviewer_id = env.get("EXTERNAL_REVIEW_REVIEWER_ID", "").strip()
    signing_key_inline = env.get("EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY", "")
    signing_key_path = env.get("EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY_PATH", "").strip()
    if signing_key_inline and signing_key_path:
        raise ValueError(
            "Set only one of EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY and "
            "EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY_PATH"
        )
    resolved_private_key = ""
    if signing_key_path:
        path = Path(signing_key_path)
        if not path.is_absolute():
            raise ValueError("EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY_PATH must be an absolute path")
        try:
            resolved_private_key = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            raise ValueError(
                "Cannot read EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY_PATH as UTF-8"
            ) from None
    elif signing_key_inline:
        resolved_private_key = signing_key_inline.replace("\\n", "\n")

    raw_peers = env.get("EXTERNAL_REVIEW_PEER_PUBLIC_KEYS", "").strip()
    parsed_peers: dict[str, dict[str, str]] = {}
    if raw_peers:
        try:
            decoded = json.loads(raw_peers)
        except json.JSONDecodeError as exc:
            raise ValueError("EXTERNAL_REVIEW_PEER_PUBLIC_KEYS must be valid JSON") from exc
        if not isinstance(decoded, Mapping):
            raise ValueError("EXTERNAL_REVIEW_PEER_PUBLIC_KEYS must be a JSON object")
        parsed_peers = _normalize_peer_public_keys(decoded, default_reviewer_id=reviewer_id)

    if resolved_private_key:
        from .artifacts.external_review_signing import load_private_key

        try:
            load_private_key(resolved_private_key)
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError("Invalid EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY") from exc
    if parsed_peers:
        from .artifacts.external_review_signing import load_public_key

        for peer_keys in parsed_peers.values():
            for material in peer_keys.values():
                try:
                    load_public_key(material)
                except (OSError, ValueError, TypeError) as exc:
                    raise ValueError("Invalid EXTERNAL_REVIEW_PEER_PUBLIC_KEYS entry") from exc

    return ExternalReviewSettings(
        endpoint=env.get("EXTERNAL_REVIEW_ENDPOINT", ""),
        runtime_image_digest=env.get("EXTERNAL_REVIEW_RUNTIME_IMAGE_DIGEST", "").strip()
        or runtime_image_digest(env.get("ARTIFACT_RUNTIME_CONTAINER_IMAGE", "")),
        callback_url=env.get("EXTERNAL_REVIEW_CALLBACK_URL", ""),
        reviewer_id=reviewer_id,
        signing_key_id=env.get("EXTERNAL_REVIEW_SIGNING_KEY_ID", ""),
        signing_private_key=resolved_private_key,
        signing_private_key_path=signing_key_path,
        peer_public_keys=parsed_peers,
        queue_timeout_seconds=_strict_int(
            env.get("EXTERNAL_REVIEW_QUEUE_TIMEOUT_SECONDS"),
            1800,
            "EXTERNAL_REVIEW_QUEUE_TIMEOUT_SECONDS",
        ),
        execution_timeout_seconds=_strict_int(
            env.get("EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS"),
            300,
            "EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS",
        ),
        heartbeat_interval_seconds=_strict_int(
            env.get("EXTERNAL_REVIEW_HEARTBEAT_INTERVAL_SECONDS"),
            15,
            "EXTERNAL_REVIEW_HEARTBEAT_INTERVAL_SECONDS",
        ),
        heartbeat_stale_seconds=_strict_int(
            env.get("EXTERNAL_REVIEW_HEARTBEAT_STALE_SECONDS"),
            60,
            "EXTERNAL_REVIEW_HEARTBEAT_STALE_SECONDS",
        ),
        total_deadline_seconds=_strict_int(
            env.get("EXTERNAL_REVIEW_TOTAL_DEADLINE_SECONDS"),
            2100,
            "EXTERNAL_REVIEW_TOTAL_DEADLINE_SECONDS",
        ),
        max_attempts=_strict_int(
            env.get("EXTERNAL_REVIEW_MAX_ATTEMPTS"),
            2,
            "EXTERNAL_REVIEW_MAX_ATTEMPTS",
        ),
        reconcile_interval_seconds=_strict_int(
            env.get("EXTERNAL_REVIEW_RECONCILE_INTERVAL_SECONDS"),
            15,
            "EXTERNAL_REVIEW_RECONCILE_INTERVAL_SECONDS",
        ),
        reconcile_backoff_max_seconds=_strict_int(
            env.get("EXTERNAL_REVIEW_RECONCILE_BACKOFF_MAX_SECONDS"),
            120,
            "EXTERNAL_REVIEW_RECONCILE_BACKOFF_MAX_SECONDS",
        ),
        max_inflight=_strict_int(
            env.get("EXTERNAL_REVIEW_MAX_INFLIGHT"),
            8,
            "EXTERNAL_REVIEW_MAX_INFLIGHT",
        ),
        http_timeout_seconds=_strict_int(
            env.get("EXTERNAL_REVIEW_HTTP_TIMEOUT_SECONDS"),
            10,
            "EXTERNAL_REVIEW_HTTP_TIMEOUT_SECONDS",
        ),
        queue_wait_alert_seconds=_strict_int(
            env.get("EXTERNAL_REVIEW_QUEUE_WAIT_ALERT_SECONDS"),
            900,
            "EXTERNAL_REVIEW_QUEUE_WAIT_ALERT_SECONDS",
        ),
        progress_retention_days=_strict_int(
            env.get("EXTERNAL_REVIEW_PROGRESS_RETENTION_DAYS"),
            30,
            "EXTERNAL_REVIEW_PROGRESS_RETENTION_DAYS",
        ),
        callback_max_bytes=_strict_int(
            env.get("EXTERNAL_REVIEW_CALLBACK_MAX_BYTES"),
            1_048_576,
            "EXTERNAL_REVIEW_CALLBACK_MAX_BYTES",
        ),
        heartbeat_max_bytes=_strict_int(
            env.get("EXTERNAL_REVIEW_HEARTBEAT_MAX_BYTES"),
            16_384,
            "EXTERNAL_REVIEW_HEARTBEAT_MAX_BYTES",
        ),
    )


def _is_private_or_loopback_host(hostname: str) -> bool:
    normalized = hostname.strip().lower()
    if normalized == "localhost":
        return True
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.is_loopback:
        return True
    return any(address in network for network in _EXTERNAL_REVIEW_HTTP_NETWORKS)


def _validate_external_review_url(value: str, *, label: str) -> tuple[str, str]:
    normalized = value.strip()
    if not normalized:
        return "", ""
    if any(ch.isspace() for ch in normalized) or len(normalized) > 2048:
        raise ValueError(f"{label} is malformed or too long")
    try:
        parsed = urlsplit(normalized)
        parsed.port
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid URL") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{label} must use http or https with a valid hostname")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"{label} cannot include userinfo, query string, or fragment")
    if parsed.scheme == "http" and not _is_private_or_loopback_host(parsed.hostname):
        raise ValueError(f"{label} must use https for non-private destinations")
    return normalized, parsed.path


def _validate_external_review_endpoint(value: str) -> str:
    normalized, path = _validate_external_review_url(value, label="EXTERNAL_REVIEW_ENDPOINT")
    if not normalized:
        return ""
    if path not in {"", "/"}:
        raise ValueError("EXTERNAL_REVIEW_ENDPOINT must not carry a path prefix")
    return normalized.rstrip("/")


def _validate_external_review_callback_url(value: str) -> str:
    normalized, path = _validate_external_review_url(value, label="EXTERNAL_REVIEW_CALLBACK_URL")
    if not normalized:
        return ""
    if not path.endswith(EXTERNAL_REVIEW_CALLBACK_PATH):
        raise ValueError(
            f"EXTERNAL_REVIEW_CALLBACK_URL must end with {EXTERNAL_REVIEW_CALLBACK_PATH}"
        )
    return normalized


def _normalize_peer_public_keys(
    raw: Mapping[str, object],
    *,
    default_reviewer_id: str,
) -> dict[str, dict[str, str]]:
    if not raw:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("EXTERNAL_REVIEW_PEER_PUBLIC_KEYS must be a mapping")
    values = list(raw.values())
    all_strings = all(isinstance(item, str) for item in values)
    all_mappings = all(isinstance(item, Mapping) for item in values)
    if not (all_strings or all_mappings):
        raise ValueError(
            "EXTERNAL_REVIEW_PEER_PUBLIC_KEYS must map reviewer_id->{kid: key} or {kid: key}"
        )
    if all_strings:
        if not default_reviewer_id:
            raise ValueError(
                "EXTERNAL_REVIEW_REVIEWER_ID is required when using flat peer public key mapping"
            )
        grouped: Mapping[str, Mapping[str, object]] = {default_reviewer_id: raw}
    else:
        grouped = {
            raw_reviewer_id: {
                str(raw_kid): raw_material for raw_kid, raw_material in raw_keys.items()
            }
            for raw_reviewer_id, raw_keys in raw.items()
            if isinstance(raw_keys, Mapping)
        }

    normalized: dict[str, dict[str, str]] = {}
    for raw_reviewer_id, raw_keys in grouped.items():
        peer_id = str(raw_reviewer_id or "").strip()
        if not _EXTERNAL_REVIEW_IDENTIFIER.fullmatch(peer_id):
            raise ValueError("EXTERNAL_REVIEW_PEER_PUBLIC_KEYS contains an invalid reviewer_id")
        if not isinstance(raw_keys, Mapping) or not raw_keys:
            raise ValueError(
                f"EXTERNAL_REVIEW_PEER_PUBLIC_KEYS[{peer_id}] must be a non-empty kid mapping"
            )
        kid_map: dict[str, str] = {}
        for raw_kid, raw_material in raw_keys.items():
            kid = str(raw_kid or "").strip()
            if not _EXTERNAL_REVIEW_IDENTIFIER.fullmatch(kid):
                raise ValueError("EXTERNAL_REVIEW_PEER_PUBLIC_KEYS contains an invalid kid")
            if not isinstance(raw_material, str) or not raw_material.strip():
                raise ValueError(
                    f"EXTERNAL_REVIEW_PEER_PUBLIC_KEYS[{peer_id}][{kid}] must be a PEM string or path"
                )
            kid_map[kid] = raw_material.strip()
        normalized[peer_id] = kid_map
    return normalized


def _strict_int(value: str | None, default: int, label: str) -> int:
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(str(value).strip())
    except ValueError as exc:
        raise ValueError(f"{label} must be an integer") from exc


def _normalize_env(env: Mapping[str, str]) -> dict[str, str]:
    return {key: str(value) for key, value in env.items() if str(value).strip() != ""}


def parse_api_keys(value: str) -> tuple[ApiKey, ...]:
    keys: list[ApiKey] = []
    for item in value.split(","):
        raw = item.strip()
        if not raw:
            continue
        name, key, scopes = _split_key(raw)
        keys.append(ApiKey(name=name, key=key, scopes=tuple(filter(None, scopes.split("|")))))
    return tuple(keys)


def _split_key(raw: str) -> tuple[str, str, str]:
    parts = raw.split(":", 2)
    if len(parts) == 1:
        return ("default", parts[0], "market:read")
    if len(parts) == 2:
        return (parts[0], parts[1], "market:read")
    return (parts[0], parts[1], parts[2])


def _list(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _choice(value: str | None, choices: set[str], default: str) -> str:
    normalized = str(value or default).strip().lower()
    return normalized if normalized in choices else normalized


def _int(value: str | None, default: int) -> int:
    try:
        return int(value or default)
    except ValueError:
        return default


def plugin_tag_limit(value: str | None, default: int = 8) -> int:
    return _bounded_int(value, default, 1, 50)


def _bounded_int(value: str | None, default: int, minimum: int, maximum: int) -> int:
    return min(max(_int(value, default), minimum), maximum)


def _email_provider(value: str) -> str:
    provider = str(value or "").strip().lower()
    return provider if provider in {"disabled", "smtp", "cloudflare"} else DEFAULT_EMAIL_PROVIDER


def _storage_mode(value: str | None) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in {"postgres", "local"} else DEFAULT_STORAGE_MODE


def normalize_review_mode(value: str | None, default: str = DEFAULT_MARKET_REVIEW_MODE) -> str:
    mode = str(value or "").strip().lower()
    if mode in MARKET_REVIEW_MODES:
        return mode
    return default if default in MARKET_REVIEW_MODES else DEFAULT_MARKET_REVIEW_MODE


def resolve_market_review_settings(
    settings: Settings, options: Mapping[str, object] | None = None
) -> MarketReviewSettings:
    """Resolve explicit and legacy market review settings from process and stored options."""
    options = options or {}
    if "MARKET_REVIEW_MODE" in options:
        mode = normalize_review_mode(
            str(options.get("MARKET_REVIEW_MODE")), DEFAULT_MARKET_REVIEW_MODE
        )
        explicit = True
    elif settings.market_review_mode_explicit:
        mode = normalize_review_mode(settings.market_review_mode, DEFAULT_MARKET_REVIEW_MODE)
        explicit = True
    else:
        mode = normalize_review_mode(settings.market_review_mode, DEFAULT_MARKET_REVIEW_MODE)
        explicit = False

    if "MARKET_REVIEW_AUTO_APPROVE_ENABLED" in options:
        auto_approve_enabled = _bool(str(options.get("MARKET_REVIEW_AUTO_APPROVE_ENABLED")))
    elif "ARTIFACT_AUTO_APPROVE_ENABLED" in options:
        auto_approve_enabled = _bool(str(options.get("ARTIFACT_AUTO_APPROVE_ENABLED")))
    else:
        auto_approve_enabled = settings.market_review_auto_approve_enabled
    return MarketReviewSettings(
        mode=mode,
        auto_approve_enabled=auto_approve_enabled,
        explicit=explicit,
    )


def normalize_smtp_encryption(value: str | None) -> str:
    encryption = str(value or "").strip().lower().replace("-", "_")
    aliases = {
        "auto": "auto",
        "none": "none",
        "plain": "none",
        "starttls": "starttls",
        "start_tls": "starttls",
        "ssl": "ssl_tls",
        "tls": "ssl_tls",
        "ssl_tls": "ssl_tls",
    }
    if encryption:
        return aliases.get(encryption, DEFAULT_SMTP_ENCRYPTION)
    return DEFAULT_SMTP_ENCRYPTION


def normalize_smtp_auth_method(value: str | None) -> str:
    method = str(value or "").strip().lower().replace("-", "_")
    return method if method in {"auto", "login", "plain", "none"} else DEFAULT_SMTP_AUTH_METHOD
