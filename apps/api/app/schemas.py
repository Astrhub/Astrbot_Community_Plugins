from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from fastapi.exceptions import RequestValidationError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    ValidationError,
    field_validator,
    model_validator,
)

from .config import DEFAULT_EMAIL_FROM_NAME, normalize_smtp_auth_method, normalize_smtp_encryption


class PluginSubmission(BaseModel):
    cdn_enabled: bool = Field(default=False, strict=True)
    cdn_whitelist: bool = Field(default=False, strict=True)
    repository_id: str = ""
    owner_user_id: str = ""
    name: str
    display_name: str | None = None
    desc: str
    short_desc: str = ""
    author: str
    repo: str
    social_link: str = ""
    category: str = ""
    tags: list[str] = Field(default_factory=list)

    @field_validator(
        "name",
        "display_name",
        "desc",
        "short_desc",
        "author",
        "repo",
        "social_link",
        "category",
        "owner_user_id",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: str | None) -> str:
        return str(value or "").strip()

    @field_validator("tags", mode="before")
    @classmethod
    def clean_tags(cls, value: list[str] | None) -> list[str]:
        return [str(tag).strip() for tag in value or [] if str(tag).strip()]


class PluginSubmissionMetadataPreviewPayload(BaseModel):
    repo: str
    repository_id: str = ""
    strict: bool = False
    owner_user_id: str = ""

    @field_validator("repo", "owner_user_id", mode="before")
    @classmethod
    def strip_repo(cls, value: str | None) -> str:
        return str(value or "").strip()


class PluginPatch(BaseModel):
    name: str | None = None
    display_name: str | None = None
    desc: str | None = None
    author: str | None = None
    repo: str | None = None
    social_link: str | None = None
    category: str | None = None
    tags: list[str] | None = None

    @field_validator(
        "name",
        "display_name",
        "desc",
        "author",
        "repo",
        "social_link",
        "category",
        mode="before",
    )
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return str(value).strip()


class PluginCdnPayload(BaseModel):
    enabled: bool = Field(strict=True)
    whitelist: bool | None = Field(default=None, strict=True)


class PluginUnlistPayload(BaseModel):
    reason: str = Field(max_length=500)

    @field_validator("reason")
    @classmethod
    def strip_reason(cls, value: str) -> str:
        return value.strip()


class CommentCreate(BaseModel):
    body: str
    parent_id: str | None = None

    @field_validator("body")
    @classmethod
    def strip_body(cls, value: str) -> str:
        return value.strip()


class MuteUserPayload(BaseModel):
    muted_until: str | None = None
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("reason")
    @classmethod
    def strip_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()


MAX_USER_BIO_LENGTH = 500


class UserProfileUpdate(BaseModel):
    github_name: str | None = None
    bio: str | None = None
    avatar_url: str | None = None
    github_token: str | None = None
    github_refresh_interval_seconds: int | None = Field(default=None, ge=300, le=86400)
    notification_email: str | None = None
    notify_plugin_review: bool | None = None
    notify_comments: bool | None = None
    notify_replies: bool | None = None
    notify_likes: bool | None = None
    notify_unlist: bool | None = None
    email_notify_plugin_review: bool | None = None
    email_notify_pending_review: bool | None = None
    email_notify_comments: bool | None = None
    email_notify_replies: bool | None = None
    email_notify_likes: bool | None = None
    email_notify_unlist: bool | None = None

    @field_validator("github_name", "avatar_url", "github_token", "notification_email")
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return str(value).strip()

    @field_validator("bio")
    @classmethod
    def normalize_bio(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return str(value).replace("\r\n", "\n").replace("\r", "\n").strip()


class NotificationDeletePayload(BaseModel):
    ids: list[str] = Field(default_factory=list)

    @field_validator("ids", mode="before")
    @classmethod
    def clean_ids(cls, value: list[str] | None) -> list[str]:
        return [str(item).strip() for item in value or [] if str(item).strip()]


class RoleUpdatePayload(BaseModel):
    role: str = "user"


class InternalUserCreate(BaseModel):
    username: str
    password: str
    email: str = ""
    role: str = "user"

    @field_validator("username", "password", "email", "role", mode="before")
    @classmethod
    def strip_internal_user_fields(cls, value: str | None) -> str:
        return str(value or "").strip()


class InternalLoginPayload(BaseModel):
    username: str
    password: str
    trust_device: bool = False

    @field_validator("username", "password")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        return value.strip()


class EmailRegisterPayload(BaseModel):
    username: str
    email: str
    password: str
    trust_device: bool = False

    @field_validator("username", "email", "password", mode="before")
    @classmethod
    def strip_fields(cls, value: str | None) -> str:
        return str(value or "").strip()


class EmailRegisterRequestPayload(BaseModel):
    username: str
    email: str
    password: str

    @field_validator("username", "email", "password", mode="before")
    @classmethod
    def strip_fields(cls, value: str | None) -> str:
        return str(value or "").strip()


class EmailRegisterVerifyPayload(BaseModel):
    registration_id: str
    code: str
    trust_device: bool = False

    @field_validator("registration_id", "code", mode="before")
    @classmethod
    def strip_fields(cls, value: str | None) -> str:
        return str(value or "").strip()


class PasswordResetRequestPayload(BaseModel):
    email: str

    @field_validator("email", mode="before")
    @classmethod
    def strip_email(cls, value: str | None) -> str:
        return str(value or "").strip()


class PasswordResetVerifyPayload(BaseModel):
    reset_id: str
    code: str
    new_password: str

    @field_validator("reset_id", "code", "new_password", mode="before")
    @classmethod
    def strip_fields(cls, value: str | None) -> str:
        return str(value or "").strip()


class PasswordChangePayload(BaseModel):
    current_password: str = ""
    new_password: str
    email: str = ""

    @field_validator("current_password", "new_password", "email", mode="before")
    @classmethod
    def strip_fields(cls, value: str | None) -> str:
        return str(value or "").strip()


class EmailChangeRequestPayload(BaseModel):
    current_password: str
    new_email: str

    @field_validator("current_password", "new_email", mode="before")
    @classmethod
    def strip_fields(cls, value: str | None) -> str:
        return str(value or "").strip()


class EmailChangeVerifyPayload(BaseModel):
    change_id: str
    code: str

    @field_validator("change_id", "code", mode="before")
    @classmethod
    def strip_fields(cls, value: str | None) -> str:
        return str(value or "").strip()


class AnnouncementCreate(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    body: str = Field(min_length=1, max_length=10000)

    @field_validator("title", "body")
    @classmethod
    def strip_fields(cls, value: str) -> str:
        return value.strip()


class AnnouncementUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    body: str | None = Field(default=None, min_length=1, max_length=10000)
    expected_updated_at: str | None = Field(default=None, max_length=64)

    @field_validator("title", "body")
    @classmethod
    def strip_fields(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("expected_updated_at")
    @classmethod
    def validate_expected_updated_at(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Invalid expected_updated_at") from exc
        return value


class ApiKeyCreate(BaseModel):
    name: str = "AstrBot WebUI"
    scopes: list[str] = Field(default_factory=lambda: ["market:read", "market:write"])

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        return value.strip() or "AstrBot WebUI"

    @field_validator("scopes", mode="before")
    @classmethod
    def clean_scopes(cls, value: list[str] | str | None) -> list[str]:
        raw_scopes = value.replace(",", "|").split("|") if isinstance(value, str) else value
        scopes: list[str] = []
        for item in raw_scopes or ["market:read"]:
            scope = str(item or "").strip()
            if scope and scope not in scopes:
                scopes.append(scope)
        return scopes or ["market:read"]


class SiteSetupConfig(BaseModel):
    name: str = "AstrBot Community Plugins"
    icon_url: str = "/logo.webp"
    web_url: str = "http://127.0.0.1:8787"
    subtitle: str = "全新社区插件市场"
    description: str = "发现、评价和提交 AstrBot 插件。"
    contact_email: str = ""
    docs_url: str = "https://docs.astrbot.app/dev/star/plugin-new.html"

    @field_validator(
        "name",
        "icon_url",
        "web_url",
        "subtitle",
        "description",
        "contact_email",
        "docs_url",
    )
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        return value.strip()


class PostgresSetupConfig(BaseModel):
    host: str
    port: int = Field(default=5432, ge=1, le=65535)
    database: str
    username: str
    password: str
    ssl: bool = False

    @field_validator("host", "database", "username", "password")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        return value.strip()


class RedisSetupConfig(BaseModel):
    host: str
    port: int = Field(default=6379, ge=1, le=65535)
    database: int = Field(default=0, ge=0)
    password: str = ""
    ssl: bool = False

    @field_validator("host", "password")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()


class AdminSetupConfig(BaseModel):
    username: str = "admin"
    password: str

    @field_validator("username", "password")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        return value.strip()


class AuthSetupConfig(BaseModel):
    github_login_enabled: bool = False
    gitlab_login_enabled: bool = False
    gitee_login_enabled: bool = False
    atomgit_login_enabled: bool = False
    gitea_login_enabled: bool = False
    public_login_enabled: bool = True
    email_registration_enabled: bool = False
    email_verification_required: bool = True
    login_agreement_enabled: bool = False
    login_agreement_text: str = ""
    service_terms_enabled: bool = False
    service_terms_text: str = ""

    @field_validator("login_agreement_text", "service_terms_text")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()


class OAuthProviderSetupConfig(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    callback_url: str = ""
    scope: str = ""
    api_base_url: str = ""

    @field_validator(
        "client_id", "client_secret", "callback_url", "scope", "api_base_url", mode="before"
    )
    @classmethod
    def strip_text(cls, value: str | None) -> str:
        return str(value or "").strip()


class GithubSetupConfig(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    callback_url: str = ""
    scope: str = "read:user user:email read:org"
    admin_org: str = ""
    api_token: str = ""
    metadata_sync_enabled: bool = True
    metadata_sync_interval_seconds: int = Field(default=3600, ge=300, le=86400)

    @field_validator(
        "client_id", "client_secret", "callback_url", "scope", "admin_org", "api_token"
    )
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()


class GithubAppSetupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    enabled: bool = False
    app_id: str = ""
    slug: str = ""
    client_id: str = ""
    callback_url: str = ""

    @model_validator(mode="before")
    @classmethod
    def drop_readonly_status(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        readonly = {
            "configured",
            "client_secret_configured",
            "private_key_configured",
            "webhook_secret_configured",
        }
        return {key: item for key, item in value.items() if key not in readonly}


class PluginGithubRefreshPayload(BaseModel):
    github_token: str = ""
    save_token: bool = False
    refresh_interval_seconds: int | None = Field(default=None, ge=300, le=86400)

    @field_validator("github_token")
    @classmethod
    def strip_token(cls, value: str) -> str:
        return value.strip()


class MarketSetupConfig(BaseModel):
    submissions_enabled: bool = True
    comments_enabled: bool = True
    likes_enabled: bool = True
    review_mode: Literal["off", "manual", "external"] | None = None
    review_auto_approve_enabled: bool | None = None
    plugin_auto_approve_enabled: bool | None = None
    max_plugin_tags: int = Field(default=8, ge=1, le=50)
    api_token: str = ""
    api_token_remove_indexes: list[int] = Field(default_factory=list)
    metadata_sync_enabled: bool = True
    metadata_sync_interval_seconds: int = Field(default=3600, ge=300, le=86400)

    @field_validator("api_token")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("api_token_remove_indexes")
    @classmethod
    def validate_token_remove_indexes(cls, value: list[int]) -> list[int]:
        if any(index < 0 for index in value):
            raise ValueError("token indexes must be non-negative")
        return sorted(set(value))


class SmtpSetupConfig(BaseModel):
    host: str = ""
    port: int = Field(default=587, ge=1, le=65535)
    username: str = ""
    password: str = ""
    from_address: str = ""
    from_name: str = DEFAULT_EMAIL_FROM_NAME
    ssl: bool = False
    encryption: str = ""
    auth_method: str = "auto"
    validate_certs: bool = True

    @field_validator(
        "host",
        "username",
        "password",
        "from_address",
        "from_name",
        "encryption",
        "auth_method",
    )
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def normalize_smtp_options(self) -> "SmtpSetupConfig":
        self.encryption = normalize_smtp_encryption(self.encryption)
        self.auth_method = normalize_smtp_auth_method(self.auth_method)
        self.ssl = self.encryption == "ssl_tls"
        return self


class CloudflareEmailSetupConfig(BaseModel):
    account_id: str = ""
    api_token: str = ""
    from_address: str = ""
    from_name: str = DEFAULT_EMAIL_FROM_NAME

    @field_validator("account_id", "api_token", "from_address", "from_name")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()


class EmailSetupConfig(BaseModel):
    provider: str = "disabled"
    smtp: SmtpSetupConfig = Field(default_factory=SmtpSetupConfig)
    cloudflare: CloudflareEmailSetupConfig = Field(default_factory=CloudflareEmailSetupConfig)
    daily_limit: int = Field(default=0, ge=0)
    verification_daily_limit_per_user: int = Field(default=5, ge=0)

    @field_validator("provider")
    @classmethod
    def normalize_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        if provider not in {"disabled", "smtp", "cloudflare"}:
            raise ValueError("email provider must be disabled, smtp or cloudflare")
        return provider


class _SettingsRequest(BaseModel):
    github_app: GithubAppSetupConfig | None = None

    @model_validator(mode="wrap")
    @classmethod
    def validate_without_echoing_input(
        cls, value: object, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        try:
            return handler(value)
        except ValidationError as exc:
            # Missing fields can expose the entire settings request in validation errors.
            issues = exc.errors(include_input=False, include_context=False, include_url=False)
            for issue in issues:
                loc = issue["loc"]
                if issue["type"] == "extra_forbidden":
                    loc = loc[:-1]
                issue["loc"] = ("body", *loc)
            raise RequestValidationError(issues) from None


class SystemSettingsPayload(_SettingsRequest):
    site: SiteSetupConfig = Field(default_factory=SiteSetupConfig)
    auth: AuthSetupConfig = Field(default_factory=AuthSetupConfig)
    github: GithubSetupConfig = Field(default_factory=GithubSetupConfig)
    gitlab: OAuthProviderSetupConfig = Field(
        default_factory=lambda: OAuthProviderSetupConfig(scope="read_user read_api")
    )
    gitee: OAuthProviderSetupConfig = Field(
        default_factory=lambda: OAuthProviderSetupConfig(scope="user_info projects")
    )
    atomgit: OAuthProviderSetupConfig = Field(
        default_factory=lambda: OAuthProviderSetupConfig(
            scope="read_user read_repository",
            api_base_url="https://api.atomgit.com",
        )
    )
    gitea: OAuthProviderSetupConfig = Field(
        default_factory=lambda: OAuthProviderSetupConfig(
            scope="read:user read:repository read:organization"
        )
    )
    market: MarketSetupConfig = Field(default_factory=MarketSetupConfig)
    email: EmailSetupConfig = Field(default_factory=EmailSetupConfig)


class GithubTokenVerifyPayload(BaseModel):
    index: int = Field(ge=0)


class TestEmailPayload(BaseModel):
    to: str
    subject: str = "AstrBot Community Plugins test email"
    body: str = "This is a test email from AstrBot Community Plugins."

    @field_validator("to", "subject", "body")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()


class SetupConfig(_SettingsRequest):
    postgres: PostgresSetupConfig | None = None
    redis: RedisSetupConfig | None = None
    site: SiteSetupConfig = Field(default_factory=SiteSetupConfig)
    admin: AdminSetupConfig
    auth: AuthSetupConfig = Field(default_factory=AuthSetupConfig)
    github: GithubSetupConfig = Field(default_factory=GithubSetupConfig)
    gitlab: OAuthProviderSetupConfig = Field(
        default_factory=lambda: OAuthProviderSetupConfig(scope="read_user read_api")
    )
    gitee: OAuthProviderSetupConfig = Field(
        default_factory=lambda: OAuthProviderSetupConfig(scope="user_info projects")
    )
    atomgit: OAuthProviderSetupConfig = Field(
        default_factory=lambda: OAuthProviderSetupConfig(
            scope="read_user read_repository",
            api_base_url="https://api.atomgit.com",
        )
    )
    gitea: OAuthProviderSetupConfig = Field(
        default_factory=lambda: OAuthProviderSetupConfig(
            scope="read:user read:repository read:organization"
        )
    )
    market: MarketSetupConfig = Field(default_factory=MarketSetupConfig)
    email: EmailSetupConfig = Field(default_factory=EmailSetupConfig)
