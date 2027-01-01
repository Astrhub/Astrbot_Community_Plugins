"""External Review Protocol v1.2 wire models.

This module is the single source of truth for the protocol. The JSON Schema files, samples
and test vectors under docs/contracts/external-review/v1.2 are generated from these models.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Generic, Literal, Self, TypeVar
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from ..plugin_name import is_valid_plugin_name, plugin_name_key

PROTOCOL_HEADER = "1"
SCHEMA_VERSION = "1.2"
# Name of the directory that stores the published contract documents.
CONTRACT_RELEASE = f"v{SCHEMA_VERSION}"
MARKET_SENDER = "market"
SIGNATURE_LABEL = "v1"
SIGNATURE_PREFIX = "ed25519="

HEADER_PROTOCOL = "x-review-protocol"
HEADER_SENDER = "x-review-sender"
HEADER_KEY_ID = "x-review-key-id"
HEADER_TIMESTAMP = "x-review-timestamp"
HEADER_NONCE = "x-review-nonce"
HEADER_SIGNATURE = "x-review-signature"
HEADER_IDEMPOTENCY_KEY = "x-review-idempotency-key"

DISPATCH_PATH = "/v1/review-requests"
REQUEST_STATUS_PATH = "/v1/review-requests/{request_id}"
CALLBACK_PATH = "/v1/internal/artifacts/review-callback"
HEARTBEAT_PATH = "/v1/internal/artifacts/reviewer-heartbeat"
ARCHIVE_DOWNLOAD_PATH = (
    "/v1/internal/artifacts/review-requests/{request_id}/archives/{archive_sha256}"
)

MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_DISPATCH_BYTES = 64 * 1024
MAX_REPORT_BYTES = 1024 * 1024
MAX_HEARTBEAT_BYTES = 16 * 1024
MAX_TIMESTAMP_SKEW_SECONDS = 300
NONCE_TTL_SECONDS = 900
MAX_ATTEMPT = 100
MAX_SEQUENCE = 2_147_483_647
MAX_META_ENTRIES = 16
MAX_META_KEY_LENGTH = 64
MAX_META_TEXT_LENGTH = 256

DEFAULT_QUEUE_TIMEOUT_SECONDS = 1800
DEFAULT_EXECUTION_TIMEOUT_SECONDS = 300
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15
DEFAULT_HEARTBEAT_STALE_SECONDS = 60
DEFAULT_TOTAL_DEADLINE_SECONDS = 2100
DEFAULT_OCR_MAX_TOKENS_BUDGET = 100_000
MIN_OCR_MAX_TOKENS_BUDGET = 10_000
MAX_OCR_MAX_TOKENS_BUDGET = 200_000

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,95}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_SIGNATURE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{86}$")
_META_KEY = re.compile(rf"^[^\x00-\x1f\x7f]{{1,{MAX_META_KEY_LENGTH}}}$")
_HOSTNAME = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CATEGORY_ID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_RUNTIME_NAME = re.compile(r"^runtime(?::[A-Za-z0-9._-]+){0,2}$")
_ASTRBOT_VERSION = re.compile(r"^(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?$")
_PYTHON_VERSION = re.compile(r"^[0-9]+\.[0-9]+(?:\.[0-9]+)?$")
_IMAGE_DIGEST = re.compile(r"^sha256:[a-f0-9]{64}$")
_COMMIT_SHA = re.compile(r"^[a-f0-9]{7,40}$")
_RULE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_UNSAFE_PATH_CHARACTER = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u2060\ufeff]")


class CheckId(StrEnum):
    ARCHIVE_VERIFY = "archive_verify"
    STATIC_AST_GRAPH = "static_ast_graph"
    YARA_OFFLINE = "yara_offline"
    RUNTIME = "runtime"
    OSV_DEPENDENCY = "osv_dependency"
    EGRESS_OBSERVATION = "egress_observation"
    DECISION_MODEL = "decision_model"
    TRIAGE_SMALL_LLM = "triage_small_llm"
    OCR_DEEP_REVIEW = "ocr_deep_review"
    PYRIGHT_TYPECHECK = "pyright_typecheck"


class CheckStatus(StrEnum):
    COMPLETED = "completed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"
    DEGRADED = "degraded"
    FAILED = "failed"


class ReportStatus(StrEnum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    DEGRADED = "degraded"
    FAILED = "failed"


class Severity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Recommendation(StrEnum):
    APPROVE = "approve"
    MANUAL_REVIEW = "manual_review"
    REJECT = "reject"


TERMINAL_REPORT_STATUSES = frozenset(
    {ReportStatus.COMPLETED, ReportStatus.DEGRADED, ReportStatus.FAILED}
)
PER_TARGET_CHECKS = frozenset({CheckId.RUNTIME, CheckId.OSV_DEPENDENCY})
MODEL_CHECKS = frozenset(
    {CheckId.DECISION_MODEL, CheckId.TRIAGE_SMALL_LLM, CheckId.OCR_DEEP_REVIEW}
)
ADVISORY_OPTIONAL_CHECKS = frozenset({CheckId.PYRIGHT_TYPECHECK})
MAX_ADVISORY_CHECKS = 32
MAX_ADVISORY_EVIDENCE_BYTES = 16 * 1024
MAX_ADVISORY_EVIDENCE_DEPTH = 4
MAX_ADVISORY_EVIDENCE_ENTRIES = 32
MAX_ADVISORY_EVIDENCE_NODES = 128
MAX_ADVISORY_EVIDENCE_TEXT_LENGTH = 1024
# Worst status first; a per-target check takes the worst status of its target results.
_CHECK_STATUS_ORDER = (
    CheckStatus.FAILED,
    CheckStatus.BLOCKED,
    CheckStatus.DEGRADED,
    CheckStatus.SKIPPED,
    CheckStatus.COMPLETED,
)

# An abnormal current or base package. Nothing here proves a reviewer fault, so the market
# never re-dispatches a request that ends with one of these codes.
SOURCE_ANOMALY_CODES = frozenset(
    {"source_unavailable", "source_size_mismatch", "source_digest_mismatch", "source_tree_mismatch"}
)
DEGRADED_CHECK_CODES = frozenset(
    {
        "sandbox_timeout",
        "runtime_target_incomplete",
        "sbom_missing",
        "vulnerability_data_stale",
        "llm_unavailable",
        "ocr_budget_exhausted",
        "ocr_timeout",
        "ocr_partial",
    }
)
# Transient reviewer faults that justify a bounded re-dispatch.
RETRYABLE_REVIEWER_CODES = frozenset(
    {"reviewer_internal_error", "reviewer_busy", "reviewer_restarting"}
)


class ContractModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
        validate_default=True,
    )


def _require_timezone(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must include a timezone offset")
    return value.astimezone(UTC)


def _validate_sha256(value: str, *, allow_empty: bool = False) -> str:
    normalized = value.strip().lower()
    if allow_empty and not normalized:
        return ""
    if not _SHA256.fullmatch(normalized):
        raise ValueError("value must be a lowercase sha256 digest")
    return normalized


def _validate_identifier(value: str) -> str:
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError("value must use identifier characters")
    return value


def _validate_error_code(value: str) -> str:
    if value and not _ERROR_CODE.fullmatch(value):
        raise ValueError("error codes use lowercase snake_case")
    return value


def _validate_member_path(value: str) -> str:
    parsed = PurePosixPath(value)
    if (
        not value
        or len(value) > 512
        or "\\" in value
        or _UNSAFE_PATH_CHARACTER.search(value)
        or parsed.is_absolute()
        or any(part in {"", ".", ".."} for part in parsed.parts)
        or value != parsed.as_posix()
    ):
        raise ValueError("archive member path is unsafe")
    return value


def _validate_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("URL must be absolute with an http or https scheme")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("URL cannot carry credentials, a query string or a fragment")
    if any(character.isspace() for character in value) or len(value) > 2048:
        raise ValueError("URL is malformed or too long")
    return value


def _validate_application_path(value: str) -> str:
    if not value.startswith("/") or "\\" in value or "?" in value or "#" in value:
        raise ValueError("path must be absolute and cannot carry a query or fragment")
    if _UNSAFE_PATH_CHARACTER.search(value) or len(value) > 512:
        raise ValueError("path contains unsupported characters")
    return value


Timestamp = Annotated[datetime, AfterValidator(_require_timezone)]
Sha256 = Annotated[str, AfterValidator(_validate_sha256)]
Identifier = Annotated[str, AfterValidator(_validate_identifier)]
ErrorCode = Annotated[str, AfterValidator(_validate_error_code)]
MemberPath = Annotated[str, AfterValidator(_validate_member_path)]


class Meta(ContractModel):
    """Free-form diagnostic values that never take part in a review decision."""

    model_config = ConfigDict(extra="allow", frozen=True, str_strip_whitespace=True)

    @model_validator(mode="after")
    def validate_entries(self) -> Self:
        entries = self.__pydantic_extra__ or {}
        if len(entries) > MAX_META_ENTRIES:
            raise ValueError(f"meta accepts at most {MAX_META_ENTRIES} entries")
        for key, value in entries.items():
            if not isinstance(key, str) or not _META_KEY.fullmatch(key):
                raise ValueError("meta keys are bounded printable strings")
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                continue
            if isinstance(value, float) and math.isfinite(value):
                continue
            if isinstance(value, str) and len(value) <= MAX_META_TEXT_LENGTH:
                continue
            raise ValueError("meta values are booleans, finite numbers or short strings")
        return self


class RuntimeTargetRef(ContractModel):
    """One runtime target the reviewer exercises, named by the market stage name."""

    name: str = Field(min_length=1, max_length=64)
    role: Literal["fixed", "minimum", "shadow"]
    astrbot: str = Field(min_length=1, max_length=32)
    python: str = Field(min_length=3, max_length=16)
    image_digest: str = Field(default="", max_length=71)
    astrbot_commit: str = Field(default="", max_length=40)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not _RUNTIME_NAME.fullmatch(value):
            raise ValueError("runtime target names use the runtime:<...> stage form")
        return value

    @field_validator("astrbot")
    @classmethod
    def validate_astrbot(cls, value: str) -> str:
        if not _ASTRBOT_VERSION.fullmatch(value):
            raise ValueError("AstrBot target must be an exact stable public release")
        return value

    @field_validator("python")
    @classmethod
    def validate_python(cls, value: str) -> str:
        if not _PYTHON_VERSION.fullmatch(value):
            raise ValueError("Python target must be an exact version")
        return value

    @field_validator("image_digest")
    @classmethod
    def validate_image_digest(cls, value: str) -> str:
        if value and not _IMAGE_DIGEST.fullmatch(value):
            raise ValueError("Runtime image must be pinned by a sha256 digest")
        return value

    @field_validator("astrbot_commit")
    @classmethod
    def validate_astrbot_commit(cls, value: str) -> str:
        if value and not _COMMIT_SHA.fullmatch(value):
            raise ValueError("AstrBot commit must be a lowercase Git SHA")
        return value

    @model_validator(mode="after")
    def validate_minimum_target(self) -> Self:
        if self.role == "minimum" and not self.image_digest:
            raise ValueError("minimum runtime targets require an image digest")
        return self


class ArchiveSource(ContractModel):
    type: Literal["market_archive"]
    download_path: str = Field(min_length=1, max_length=512)
    archive_sha256: Sha256
    tree_sha256: Sha256
    archive_size_bytes: int = Field(gt=0, le=MAX_ARCHIVE_BYTES)

    @field_validator("download_path")
    @classmethod
    def validate_download_path(cls, value: str) -> str:
        return _validate_application_path(value)


class BaseArchiveSource(ArchiveSource):
    artifact_id: Identifier
    version: str = Field(min_length=1, max_length=64)


class RuntimeSelection(ContractModel):
    """The market's own selection of a runtime for this package."""

    mode: Literal["fixed", "shadow", "minimum"]
    constraint: str = Field(default="", max_length=256)
    baseline: str = Field(default="", max_length=32)
    astrbot: str = Field(default="", max_length=32)
    python: str = Field(default="", max_length=16)
    image_digest: str = Field(default="", max_length=71)
    reason: str = Field(default="", max_length=64)
    error: ErrorCode = ""


class OcrPolicy(ContractModel):
    mode: Literal["disabled", "optional", "required"]
    max_tokens_budget: int = Field(
        default=DEFAULT_OCR_MAX_TOKENS_BUDGET,
        ge=MIN_OCR_MAX_TOKENS_BUDGET,
        le=MAX_OCR_MAX_TOKENS_BUDGET,
    )
    review_effort: Literal["low"] = "low"
    min_skip_confidence: float = Field(default=0.95, ge=0, le=1, allow_inf_nan=False)

    @field_validator("max_tokens_budget", mode="before")
    @classmethod
    def reject_boolean_budget(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("max_tokens_budget must be an integer")
        return value


class EgressObservationPolicy(ContractModel):
    enabled: bool
    install_profile: str = Field(default="", max_length=64)
    smoke_profile: Literal["none"] = "none"
    on_unverified: Literal["manual_review", "fail_closed"] = "fail_closed"

    @field_validator("install_profile")
    @classmethod
    def validate_install_profile(cls, value: str) -> str:
        if value and not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", value):
            raise ValueError("install_profile must be a versioned identifier")
        return value

    @model_validator(mode="after")
    def validate_enabled_profile(self) -> Self:
        if self.enabled and not self.install_profile:
            raise ValueError("enabled egress observation requires an install profile")
        return self


class TimeLimits(ContractModel):
    queue_timeout_seconds: int = Field(default=DEFAULT_QUEUE_TIMEOUT_SECONDS, ge=30, le=7200)
    execution_timeout_seconds: int = Field(
        default=DEFAULT_EXECUTION_TIMEOUT_SECONDS, ge=30, le=3600
    )
    heartbeat_interval_seconds: int = Field(
        default=DEFAULT_HEARTBEAT_INTERVAL_SECONDS, ge=5, le=120
    )
    heartbeat_stale_seconds: int = Field(default=DEFAULT_HEARTBEAT_STALE_SECONDS, ge=15, le=600)
    deadline_at: Timestamp

    @model_validator(mode="after")
    def validate_related_limits(self) -> Self:
        if self.heartbeat_stale_seconds <= self.heartbeat_interval_seconds:
            raise ValueError("heartbeat_stale_seconds must exceed heartbeat_interval_seconds")
        if self.execution_timeout_seconds >= self.queue_timeout_seconds:
            raise ValueError("execution_timeout_seconds must be shorter than the queue timeout")
        return self


class PluginMetadata(ContractModel):
    name: str = Field(min_length=16, max_length=112)
    display_name: str = Field(default="", max_length=120)
    desc: str = Field(default="", max_length=500)
    version: str = Field(min_length=1, max_length=64)
    author: str = Field(default="", max_length=120)
    repo: str = Field(default="", max_length=500)
    astrbot_version: str = Field(default="", max_length=128)
    tags: tuple[str, ...] = Field(default=(), max_length=20)
    category: str = Field(default="", max_length=32)


class TechnicalContext(ContractModel):
    runtime_targets: tuple[RuntimeTargetRef, ...] = Field(default=(), max_length=16)
    runtime_selection: RuntimeSelection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    required_checks: tuple[CheckId, ...] = Field(
        min_length=1,
        max_length=9,
        json_schema_extra={
            "not": {
                "allOf": [
                    {"contains": {"const": "decision_model"}},
                    {"contains": {"const": "triage_small_llm"}},
                ]
            }
        },
    )
    full_review_required: bool
    allowed_categories: tuple[str, ...] = Field(min_length=1, max_length=20)
    ocr_policy: OcrPolicy
    egress_observation: EgressObservationPolicy
    declared_egress_domains: tuple[str, ...] = Field(default=(), max_length=50)
    time_limits: TimeLimits

    @field_validator("required_checks")
    @classmethod
    def validate_required_checks(cls, value: tuple[CheckId, ...]) -> tuple[CheckId, ...]:
        if CheckId.DECISION_MODEL in value and CheckId.TRIAGE_SMALL_LLM in value:
            raise ValueError("decision_model and triage_small_llm are mutually exclusive routers")
        if len(set(value)) != len(value):
            raise ValueError("required_checks cannot contain duplicates")
        if (set(value) & PER_TARGET_CHECKS) and not (PER_TARGET_CHECKS <= set(value)):
            raise ValueError("runtime and osv_dependency are verified as a pair")
        return value

    @field_validator("allowed_categories")
    @classmethod
    def validate_allowed_categories(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not _CATEGORY_ID.fullmatch(item) for item in value):
            raise ValueError("allowed_categories use policy category IDs")
        if len(set(value)) != len(value):
            raise ValueError("allowed_categories cannot contain duplicates")
        return value

    @field_validator("declared_egress_domains")
    @classmethod
    def validate_declared_domains(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(item.rstrip(".") for item in value)
        if any(not _HOSTNAME.fullmatch(item) for item in normalized):
            raise ValueError("declared egress domains are lowercase hostnames")
        if len(set(normalized)) != len(normalized):
            raise ValueError("declared_egress_domains cannot contain duplicates")
        return tuple(sorted(normalized))

    @model_validator(mode="after")
    def validate_targets(self) -> Self:
        names = [target.name for target in self.runtime_targets]
        if len(set(names)) != len(names):
            raise ValueError("runtime target names must be unique")
        required = set(self.required_checks)
        official = [target for target in self.runtime_targets if target.role != "shadow"]
        if (required & PER_TARGET_CHECKS) and not official:
            raise ValueError("per-target checks require at least one non-shadow runtime target")
        if not (required & PER_TARGET_CHECKS) and self.runtime_targets:
            raise ValueError("runtime targets require the runtime and osv_dependency checks")
        if (self.ocr_policy.mode == "required") != (CheckId.OCR_DEEP_REVIEW in required):
            raise ValueError("a required OCR policy and a required OCR check are equivalent")
        if CheckId.EGRESS_OBSERVATION in required and not self.egress_observation.enabled:
            raise ValueError("a required egress observation needs the policy enabled")
        return self


class ReviewRequest(ContractModel):
    """Dispatch payload for POST /v1/review-requests."""

    schema_version: Literal["1.2"]
    request_id: Identifier
    attempt: int = Field(ge=1, le=MAX_ATTEMPT)
    artifact_id: Identifier
    policy_version_id: Identifier
    plugin_id: str = Field(min_length=16, max_length=112)
    version: str = Field(min_length=1, max_length=64)
    normalized_version: str = Field(min_length=1, max_length=64)
    origin_kind: Literal["git_release", "git_commit", "upload"]
    metadata: PluginMetadata
    technical_context: TechnicalContext
    callback_url: str = Field(min_length=1, max_length=2048)
    source: ArchiveSource
    base_source: BaseArchiveSource | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("plugin_id")
    @classmethod
    def validate_plugin_id(cls, value: str) -> str:
        if not is_valid_plugin_name(value):
            raise ValueError("Plugin name must use the astrbot_plugin_<name> format")
        return value

    @field_validator("callback_url")
    @classmethod
    def validate_callback_url(cls, value: str) -> str:
        return _validate_url(value)

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if not is_valid_plugin_name(self.metadata.name):
            raise ValueError("Invalid metadata plugin name")
        same_name = plugin_name_key(self.metadata.name) == plugin_name_key(self.plugin_id)
        if not same_name or self.metadata.version != self.version:
            raise ValueError("metadata must echo the plugin identity of the request")
        if self.base_source is not None and (
            self.base_source.archive_sha256 == self.source.archive_sha256
        ):
            raise ValueError("base_source must differ from the current package")
        return self


class ReviewRequestAccepted(ContractModel):
    """202 response of POST /v1/review-requests, also returned for resent requests."""

    schema_version: Literal["1.2"]
    request_id: Identifier
    attempt: int = Field(ge=1, le=MAX_ATTEMPT)
    external_job_id: str = Field(min_length=1, max_length=128)
    status: Literal["queued", "running", "completed", "degraded", "failed"]
    accepted_at: Timestamp
    deadline_at: Timestamp
    queue_position: int | None = Field(default=None, ge=1, le=100_000)

    @model_validator(mode="after")
    def validate_acceptance(self) -> Self:
        if (self.status == "queued") != (self.queue_position is not None):
            raise ValueError("only queued acceptances carry a queue position")
        return self


class EngineSnapshot(ContractModel):
    meta: Meta = Field(default_factory=Meta)


class Engine(ContractModel):
    name: str = Field(min_length=1, max_length=64)
    version: str = Field(min_length=1, max_length=64)
    snapshot: EngineSnapshot = Field(default_factory=EngineSnapshot)


class Progress(ContractModel):
    """Queue and execution progress; queueing never consumes the execution budget."""

    phase: Literal["queued", "running"]
    queue_position: int | None = Field(default=None, ge=1, le=100_000)
    queued_at: Timestamp
    started_at: Timestamp | None = Field(default=None, exclude_if=lambda value: value is None)
    last_heartbeat_at: Timestamp
    message: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def validate_phase(self) -> Self:
        if self.phase == "queued":
            if self.queue_position is None or self.started_at is not None:
                raise ValueError("queued progress carries a queue position and no start time")
        elif self.queue_position is not None or self.started_at is None:
            raise ValueError("running progress carries a fixed start time and no queue position")
        if self.last_heartbeat_at < self.queued_at:
            raise ValueError("last_heartbeat_at cannot precede queued_at")
        if self.started_at is not None and self.started_at < self.queued_at:
            raise ValueError("started_at cannot precede queued_at")
        return self


class SourceVerification(ContractModel):
    """Digests the reviewer measured itself; the market compares them with the dispatch."""

    archive_sha256: str | None = None
    tree_sha256: str | None = None
    archive_size_bytes: int | None = Field(default=None, ge=0, le=MAX_ARCHIVE_BYTES)
    base_archive_sha256: str | None = None
    base_tree_sha256: str | None = None
    scope: Literal["full", "incremental", "unverified"]

    @field_validator("archive_sha256", "tree_sha256", "base_archive_sha256", "base_tree_sha256")
    @classmethod
    def validate_digests(cls, value: str | None) -> str | None:
        return _validate_sha256(value) if value is not None else None


class ReportFinding(ContractModel):
    """One finding; the market re-checks it against its own file manifest before storing."""

    check_id: CheckId
    rule_id: str = Field(min_length=1, max_length=96)
    severity: Severity
    category: str = Field(min_length=1, max_length=96)
    message: str = Field(min_length=1, max_length=500)
    suggestion: str = Field(default="", max_length=500)
    path: MemberPath | None = None
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    file_sha256: str | None = None
    evidence_excerpt: str = Field(default="", max_length=2000)
    deterministic: bool
    confidence: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    target: RuntimeTargetRef | None = Field(default=None, exclude_if=lambda value: value is None)
    event_id: str | None = Field(default=None, max_length=128)
    advisory_id: str | None = Field(default=None, max_length=128)
    package_name: str | None = Field(default=None, max_length=128)
    package_version: str | None = Field(default=None, max_length=128)
    dependency_origin: Literal["framework", "plugin"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("rule_id")
    @classmethod
    def validate_rule_id(cls, value: str) -> str:
        if not _RULE_ID.fullmatch(value):
            raise ValueError("rule_id must be a bounded public identifier")
        return value

    @field_validator("file_sha256")
    @classmethod
    def validate_file_digest(cls, value: str | None) -> str | None:
        return _validate_sha256(value) if value is not None else None

    @model_validator(mode="after")
    def validate_finding(self) -> Self:
        if (self.line_start is None) != (self.line_end is None):
            raise ValueError("line_start and line_end are provided together")
        if (
            self.line_start is not None
            and self.line_end is not None
            and self.line_end < self.line_start
        ):
            raise ValueError("line_end cannot precede line_start")
        if self.check_id in PER_TARGET_CHECKS and self.target is None:
            raise ValueError("runtime and dependency findings carry their runtime target")
        if self.target is not None and self.check_id not in PER_TARGET_CHECKS:
            raise ValueError("only runtime and dependency findings carry a runtime target")
        if self.check_id in MODEL_CHECKS:
            if self.deterministic or self.confidence is None:
                raise ValueError("model findings are non-deterministic and carry a confidence")
        elif not self.deterministic:
            raise ValueError("deterministic checks report deterministic findings")
        if self.check_id is CheckId.PYRIGHT_TYPECHECK and (
            self.severity is not Severity.INFO or not self.deterministic
        ):
            raise ValueError("pyright_typecheck findings must be info and deterministic")
        if self.dependency_origin is not None and self.check_id is not CheckId.OSV_DEPENDENCY:
            raise ValueError("dependency_origin is only allowed on osv_dependency findings")
        if self.event_id is not None and self.check_id is not CheckId.EGRESS_OBSERVATION:
            raise ValueError("only egress findings carry an event ID")
        if self.rule_id == "EGRESS001" and (
            self.check_id is not CheckId.EGRESS_OBSERVATION or not self.event_id
        ):
            raise ValueError("EGRESS001 findings reference an observed egress event")
        return self


class EvidenceBase(ContractModel):
    meta: Meta = Field(default_factory=Meta)


class ArchiveVerifyEvidence(EvidenceBase):
    scope: Literal["full", "incremental", "unverified"]
    archive_sha256: str | None = None
    tree_sha256: str | None = None
    archive_size_bytes: int | None = Field(default=None, ge=0, le=MAX_ARCHIVE_BYTES)
    base_archive_sha256: str | None = None
    base_tree_sha256: str | None = None
    changed_path_count: int = Field(default=0, ge=0, le=5000)
    changed_paths: tuple[MemberPath, ...] = Field(default=(), max_length=200)

    @field_validator("archive_sha256", "tree_sha256", "base_archive_sha256", "base_tree_sha256")
    @classmethod
    def validate_digests(cls, value: str | None) -> str | None:
        return _validate_sha256(value) if value is not None else None


class StaticEvidence(ContractModel):
    ruleset_version: str = Field(min_length=1, max_length=64)
    scanned_file_count: int = Field(default=0, ge=0, le=5000)
    finding_count: int = Field(default=0, ge=0, le=5000)
    entrypoints: tuple[MemberPath, ...] = Field(default=(), max_length=32)


class ImportGraphEvidence(ContractModel):
    tool_version: str = Field(min_length=1, max_length=64)
    complete: bool = False
    node_count: int = Field(default=0, ge=0, le=5000)
    edge_count: int = Field(default=0, ge=0, le=100_000)
    reachable_path_count: int = Field(default=0, ge=0, le=5000)
    unreachable_path_count: int = Field(default=0, ge=0, le=5000)
    entrypoints: tuple[MemberPath, ...] = Field(default=(), max_length=32)


class StaticAstGraphEvidence(EvidenceBase):
    static: StaticEvidence
    import_graph: ImportGraphEvidence


class YaraOfflineEvidence(EvidenceBase):
    ruleset_version: str = Field(default="", max_length=128)
    ruleset_sha256: str = ""
    ruleset_activated_at: Timestamp | None = None
    scanned_file_count: int = Field(default=0, ge=0, le=5000)
    match_count: int = Field(default=0, ge=0, le=5000)

    @field_validator("ruleset_sha256")
    @classmethod
    def validate_ruleset_digest(cls, value: str) -> str:
        return _validate_sha256(value, allow_empty=True)


class RuntimeEvidence(EvidenceBase):
    astrbot_version: str = Field(default="", max_length=32)
    python_version: str = Field(default="", max_length=16)
    resolved_python_version: str = Field(default="", max_length=16)
    container_image_digest: str = Field(default="", max_length=71)
    astrbot_commit: str = Field(default="", max_length=40)
    install: Literal["passed", "failed", "skipped", "timed_out"]
    smoke: Literal["passed", "failed", "skipped", "timed_out"]
    network: Literal["passed", "failed", "unknown", "skipped"]
    install_profile: str = Field(default="", max_length=64)
    smoke_profile: Literal["none"] = "none"
    violation_count: int = Field(default=0, ge=0, le=100_000)
    install_message: str = Field(default="", max_length=500)
    smoke_message: str = Field(default="", max_length=500)
    sbom_sha256: str | None = None

    @field_validator("container_image_digest")
    @classmethod
    def validate_image_digest(cls, value: str) -> str:
        if value and not _IMAGE_DIGEST.fullmatch(value):
            raise ValueError("Runtime image must be pinned by a sha256 digest")
        return value

    @field_validator("sbom_sha256")
    @classmethod
    def validate_sbom_digest(cls, value: str | None) -> str | None:
        return _validate_sha256(value) if value is not None else None


class OsvDependencyEvidence(EvidenceBase):
    astrbot_version: str = Field(default="", max_length=32)
    python_version: str = Field(default="", max_length=16)
    advisory_source: str = Field(default="", max_length=128)
    advisory_generated_at: Timestamp | None = None
    advisory_sha256: str = ""
    sbom_sha256: str | None = None
    package_count: int = Field(default=0, ge=0, le=5000)
    vulnerability_count: int = Field(default=0, ge=0, le=5000)
    denied_license_count: int = Field(default=0, ge=0, le=5000)
    dependency_conflict_count: int = Field(default=0, ge=0, le=5000)
    direct_url_count: int = Field(default=0, ge=0, le=5000)
    vcs_count: int = Field(default=0, ge=0, le=5000)
    framework_package_count: int | None = Field(
        default=None, ge=0, le=5000, exclude_if=lambda value: value is None
    )
    plugin_package_count: int | None = Field(
        default=None, ge=0, le=5000, exclude_if=lambda value: value is None
    )
    framework_vulnerability_count: int | None = Field(
        default=None, ge=0, le=5000, exclude_if=lambda value: value is None
    )
    plugin_vulnerability_count: int | None = Field(
        default=None, ge=0, le=5000, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_attribution_counts(self) -> Self:
        package_sum = (self.framework_package_count or 0) + (self.plugin_package_count or 0)
        if (
            self.framework_package_count is not None or self.plugin_package_count is not None
        ) and package_sum > self.package_count:
            raise ValueError("attributed package counts cannot exceed package_count")
        vulnerability_sum = (self.framework_vulnerability_count or 0) + (
            self.plugin_vulnerability_count or 0
        )
        if (
            self.framework_vulnerability_count is not None
            or self.plugin_vulnerability_count is not None
        ) and vulnerability_sum != self.vulnerability_count:
            raise ValueError(
                "framework and plugin vulnerability counts must sum to vulnerability_count"
            )
        return self

    @field_validator("advisory_source")
    @classmethod
    def validate_advisory_source(cls, value: str) -> str:
        if value and not re.fullmatch(r"[a-z0-9][a-z0-9._/-]{0,127}", value):
            raise ValueError("advisory_source must be a public identifier")
        return value

    @field_validator("advisory_sha256")
    @classmethod
    def validate_advisory_digest(cls, value: str) -> str:
        return _validate_sha256(value, allow_empty=True)

    @field_validator("sbom_sha256")
    @classmethod
    def validate_sbom_digest(cls, value: str | None) -> str | None:
        return _validate_sha256(value) if value is not None else None


class EgressEvent(ContractModel):
    event_id: str = Field(min_length=1, max_length=128)
    phase: Literal["install", "smoke", "cleanup"]
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535)
    protocol: Literal["tcp", "udp", "dns"]
    allowed: bool
    observed_at: Timestamp


class EgressObservationEvidence(EvidenceBase):
    install_profile: str = Field(min_length=1, max_length=64)
    observed_domain_count: int = Field(default=0, ge=0, le=500)
    violation_count: int = Field(default=0, ge=0, le=100_000)
    event_count: int = Field(default=0, ge=0, le=100_000)
    events: tuple[EgressEvent, ...] = Field(default=(), max_length=200)

    @field_validator("events")
    @classmethod
    def validate_events(cls, value: tuple[EgressEvent, ...]) -> tuple[EgressEvent, ...]:
        if len({event.event_id for event in value}) != len(value):
            raise ValueError("egress event IDs are unique within a report")
        return value

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        if len(self.events) > self.event_count:
            raise ValueError("events cannot exceed event_count")
        if self.violation_count > self.event_count:
            raise ValueError("violation_count cannot exceed event_count")
        if sum(1 for event in self.events if not event.allowed) > self.violation_count:
            raise ValueError("denied events cannot exceed violation_count")
        return self


class TriageSmallLlmEvidence(EvidenceBase):
    model: str = Field(default="", max_length=128)
    prompt_version: str = Field(default="", max_length=64)
    deterministic: Literal[False] = False
    input_tokens: int = Field(default=0, ge=0, le=10_000_000)
    output_tokens: int = Field(default=0, ge=0, le=10_000_000)
    cost_microusd: int = Field(default=0, ge=0, le=10_000_000)
    truncated: bool = False


class DecisionModelEvidence(EvidenceBase):
    model: str = Field(default="", max_length=128)
    deterministic: Literal[False] = False
    input_tokens: int = Field(default=0, ge=0, le=10_000_000)
    truncated: bool = False
    needs_ocr: bool | None = None
    needs_ocr_probability: float | None = Field(default=None, ge=0, le=1)
    confidence: float | None = Field(default=None, ge=0, le=1)
    suggested_category: str | None = None
    category_confidence: float | None = Field(default=None, ge=0, le=1)
    category_probabilities: dict[str, Annotated[float, Field(ge=0, le=1)]] = Field(
        default_factory=dict
    )

    @field_validator("needs_ocr_probability", "confidence", "category_confidence", mode="before")
    @classmethod
    def reject_boolean_probability(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("probabilities cannot be boolean")
        return value

    @field_validator("category_probabilities", mode="before")
    @classmethod
    def reject_boolean_category_probabilities(cls, value: object) -> object:
        if isinstance(value, Mapping) and any(isinstance(item, bool) for item in value.values()):
            raise ValueError("category probabilities cannot be boolean")
        return value

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        if (self.needs_ocr is None) != (self.needs_ocr_probability is None):
            raise ValueError("decision OCR answer and probability must be paired")
        if self.needs_ocr is not None and self.needs_ocr_probability is not None:
            if self.needs_ocr != (self.needs_ocr_probability >= 0.5):
                raise ValueError("decision OCR answer does not match probability")
        if (self.needs_ocr is None) != (self.confidence is None):
            raise ValueError("decision OCR confidence must match its answer")
        if (self.suggested_category is None) != (self.category_confidence is None):
            raise ValueError("decision category and confidence must be paired")
        if self.suggested_category is None:
            if self.category_probabilities:
                raise ValueError("category probabilities require a category")
        else:
            if not _CATEGORY_ID.fullmatch(self.suggested_category):
                raise ValueError("decision category uses a policy category ID")
            if (
                "other" not in self.category_probabilities
                or self.suggested_category not in self.category_probabilities
            ):
                raise ValueError(
                    "decision category probabilities must include the selected category and other"
                )
            if abs(sum(self.category_probabilities.values()) - 1.0) > 0.01:
                raise ValueError("decision category probabilities must sum to one")
            if any(
                not 0 <= probability <= 1 for probability in self.category_probabilities.values()
            ):
                raise ValueError("decision category probabilities must be bounded")
            if self.category_probabilities[self.suggested_category] < max(
                self.category_probabilities.values()
            ):
                raise ValueError("decision category must have the highest probability")
        return self


class OcrDeepReviewEvidence(EvidenceBase):
    model: str = Field(default="", max_length=128)
    prompt_version: str = Field(default="", max_length=64)
    deterministic: Literal[False] = False
    command: Literal["scan", "review"] | None = None
    input_tokens: int = Field(default=0, ge=0, le=10_000_000)
    output_tokens: int = Field(default=0, ge=0, le=10_000_000)
    expected_files: int = Field(default=0, ge=0, le=5000)
    reviewed_files: int = Field(default=0, ge=0, le=5000)
    partial: bool = False
    budget_exhausted: bool = False


class PyrightTypecheckEvidence(EvidenceBase):
    mode: Literal["basic", "standard", "strict"] = "basic"
    config_source: Literal["default_basic", "repo_sanitized", "repo_upgraded_to_basic"] = (
        "default_basic"
    )
    venv_mode: Literal["runtime_venv", "no_venv_fallback"] = "no_venv_fallback"
    checked_file_count: int = Field(default=0, ge=0, le=5000)
    error_count: int = Field(default=0, ge=0, le=100_000)
    warning_count: int = Field(default=0, ge=0, le=100_000)
    information_count: int = Field(default=0, ge=0, le=100_000)
    truncated: bool = False
    config_warnings: tuple[str, ...] = Field(default=(), max_length=32)

    @field_validator("config_warnings")
    @classmethod
    def validate_config_warnings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(len(item) > 256 or _CONTROL_CHARACTER.search(item) for item in value):
            raise ValueError("config_warnings items are at most 256 printable characters")
        return value


CheckIdT = TypeVar("CheckIdT", bound=CheckId)
EvidenceT = TypeVar("EvidenceT", bound=EvidenceBase)


class CheckResultBase(ContractModel, Generic[CheckIdT, EvidenceT]):
    id: CheckIdT
    status: CheckStatus
    duration_ms: int = Field(default=0, ge=0, le=7_200_000)
    version: str = Field(min_length=1, max_length=64)
    reason: ErrorCode = ""
    evidence: EvidenceT

    @model_validator(mode="after")
    def validate_status(self) -> Self:
        if (self.status is not CheckStatus.COMPLETED) != bool(self.reason):
            raise ValueError("only checks that did not complete carry a reason")
        return self


class ArchiveVerifyCheck(CheckResultBase[Literal[CheckId.ARCHIVE_VERIFY], ArchiveVerifyEvidence]):
    @model_validator(mode="after")
    def verify_completed(self) -> Self:
        if self.status is CheckStatus.COMPLETED and (
            not self.evidence.archive_sha256
            or not self.evidence.tree_sha256
            or self.evidence.archive_size_bytes is None
            or self.evidence.scope == "unverified"
        ):
            raise ValueError("completed archive verification carries measured digests and a scope")
        return self


class StaticAstGraphCheck(
    CheckResultBase[Literal[CheckId.STATIC_AST_GRAPH], StaticAstGraphEvidence]
):
    """Static rules and the Python import graph are reported as two separate evidences."""

    @model_validator(mode="after")
    def verify_completed(self) -> Self:
        if self.status is CheckStatus.COMPLETED and not self.evidence.import_graph.complete:
            raise ValueError("completed static evidence requires a complete import graph")
        return self


class YaraOfflineCheck(CheckResultBase[Literal[CheckId.YARA_OFFLINE], YaraOfflineEvidence]):
    @model_validator(mode="after")
    def verify_completed(self) -> Self:
        if self.status is CheckStatus.COMPLETED and not (
            self.evidence.ruleset_version
            and self.evidence.ruleset_sha256
            and self.evidence.ruleset_activated_at
        ):
            raise ValueError("completed YARA evidence identifies its ruleset")
        return self


class RuntimeCheck(CheckResultBase[Literal[CheckId.RUNTIME], RuntimeEvidence]):
    """Install, smoke and network evidence of one runtime target."""

    target: RuntimeTargetRef

    @model_validator(mode="after")
    def verify_completed(self) -> Self:
        if self.status is CheckStatus.COMPLETED and (
            self.evidence.install != "passed"
            or self.evidence.smoke != "passed"
            or self.evidence.network != "passed"
            or not self.evidence.container_image_digest
            or not self.evidence.astrbot_version
            or not self.evidence.resolved_python_version
            or self.evidence.sbom_sha256 is None
        ):
            raise ValueError("completed runtime evidence requires every probe to pass")
        return self


class OsvDependencyCheck(CheckResultBase[Literal[CheckId.OSV_DEPENDENCY], OsvDependencyEvidence]):
    """Dependency audit of one runtime target against a pinned advisory snapshot."""

    target: RuntimeTargetRef

    @model_validator(mode="after")
    def verify_completed(self) -> Self:
        if self.status is CheckStatus.COMPLETED and not (
            self.evidence.advisory_source
            and self.evidence.advisory_generated_at is not None
            and self.evidence.advisory_sha256
            and self.evidence.sbom_sha256 is not None
        ):
            raise ValueError("completed dependency evidence identifies its advisory snapshot")
        return self


class EgressObservationCheck(
    CheckResultBase[Literal[CheckId.EGRESS_OBSERVATION], EgressObservationEvidence]
):
    """Observed network egress; declared domains never grant access by themselves."""


class DecisionModelCheck(CheckResultBase[Literal[CheckId.DECISION_MODEL], DecisionModelEvidence]):
    @model_validator(mode="after")
    def verify_completed(self) -> Self:
        if self.status is CheckStatus.COMPLETED and self.evidence.needs_ocr is None:
            raise ValueError("completed decision evidence requires an OCR route")
        if (
            self.status is not CheckStatus.COMPLETED
            and self.evidence.suggested_category is not None
        ):
            raise ValueError("uncompleted decision evidence cannot suggest a category")
        return self


class TriageSmallLlmCheck(
    CheckResultBase[Literal[CheckId.TRIAGE_SMALL_LLM], TriageSmallLlmEvidence]
):
    pass


class OcrDeepReviewCheck(CheckResultBase[Literal[CheckId.OCR_DEEP_REVIEW], OcrDeepReviewEvidence]):
    @model_validator(mode="after")
    def verify_completed(self) -> Self:
        if self.status is CheckStatus.COMPLETED and (
            self.evidence.command is None
            or not self.evidence.model
            or self.evidence.expected_files <= 0
            or self.evidence.reviewed_files != self.evidence.expected_files
            or self.evidence.partial
            or self.evidence.budget_exhausted
        ):
            raise ValueError("completed OCR review reports its command and a complete file set")
        return self


class PyrightTypecheckCheck(
    CheckResultBase[Literal[CheckId.PYRIGHT_TYPECHECK], PyrightTypecheckEvidence]
):
    pass


CheckResult = Annotated[
    ArchiveVerifyCheck
    | StaticAstGraphCheck
    | YaraOfflineCheck
    | RuntimeCheck
    | OsvDependencyCheck
    | EgressObservationCheck
    | DecisionModelCheck
    | TriageSmallLlmCheck
    | OcrDeepReviewCheck
    | PyrightTypecheckCheck,
    Field(discriminator="id"),
]


def _validate_advisory_evidence(value: dict[str, object]) -> dict[str, object]:
    """Validate the bounded JSON object carried by an advisory check."""
    nodes = 0

    def visit(item: object, depth: int) -> None:
        nonlocal nodes
        if depth > MAX_ADVISORY_EVIDENCE_DEPTH:
            raise ValueError("advisory evidence is too deeply nested")
        nodes += 1
        if nodes > MAX_ADVISORY_EVIDENCE_NODES:
            raise ValueError("advisory evidence has too many values")
        if isinstance(item, Mapping):
            if len(item) > MAX_ADVISORY_EVIDENCE_ENTRIES:
                raise ValueError("advisory evidence objects are too large")
            for key, child in item.items():
                if not isinstance(key, str) or not _META_KEY.fullmatch(key):
                    raise ValueError("advisory evidence keys are bounded printable strings")
                visit(child, depth + 1)
        elif isinstance(item, list):
            if len(item) > MAX_ADVISORY_EVIDENCE_ENTRIES:
                raise ValueError("advisory evidence arrays are too large")
            for child in item:
                visit(child, depth + 1)
        elif isinstance(item, str):
            if len(item) > MAX_ADVISORY_EVIDENCE_TEXT_LENGTH or _CONTROL_CHARACTER.search(item):
                raise ValueError(
                    "advisory evidence text is too long or contains control characters"
                )
        elif item is None or isinstance(item, (bool, int)):
            return
        elif isinstance(item, float) and math.isfinite(item):
            return
        else:
            raise ValueError("advisory evidence contains an unsupported value")

    visit(value, 0)
    encoded = json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    if len(encoded) > MAX_ADVISORY_EVIDENCE_BYTES:
        raise ValueError("advisory evidence is too large")
    return value


class AdvisoryCheckResult(ContractModel):
    """One bounded check result that never participates in review gates."""

    id: Identifier
    status: CheckStatus
    duration_ms: int = Field(default=0, ge=0, le=7_200_000)
    version: str = Field(min_length=1, max_length=64)
    reason: ErrorCode = ""
    evidence: dict[str, object] = Field(
        max_length=MAX_ADVISORY_EVIDENCE_ENTRIES,
        description=(
            "Bounded JSON evidence: at most 16 KiB, depth 4, 128 values and "
            "1024 characters per text value."
        ),
    )

    @field_validator("evidence")
    @classmethod
    def validate_evidence(cls, value: dict[str, object]) -> dict[str, object]:
        return _validate_advisory_evidence(value)

    @model_validator(mode="after")
    def validate_status(self) -> Self:
        if (self.status is not CheckStatus.COMPLETED) != bool(self.reason):
            raise ValueError("only advisory checks that did not complete carry a reason")
        return self


class TargetCoverage(ContractModel):
    target: RuntimeTargetRef
    checks: dict[CheckId, CheckStatus] = Field(min_length=1, max_length=8)


class ReportCoverage(ContractModel):
    """The reviewer's own coverage summary; the market recomputes coverage and risk."""

    required_checks: tuple[CheckId, ...] = Field(min_length=1, max_length=9)
    completed: tuple[CheckId, ...] = Field(default=(), max_length=10)
    blocked: tuple[CheckId, ...] = Field(default=(), max_length=10)
    skipped: tuple[CheckId, ...] = Field(default=(), max_length=10)
    degraded: tuple[CheckId, ...] = Field(default=(), max_length=10)
    failed: tuple[CheckId, ...] = Field(default=(), max_length=10)
    complete: bool
    targets: tuple[TargetCoverage, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def validate_buckets(self) -> Self:
        required = set(self.required_checks)
        if len(required) != len(self.required_checks):
            raise ValueError("required_checks cannot contain duplicates")
        buckets = {
            CheckStatus.COMPLETED: self.completed,
            CheckStatus.BLOCKED: self.blocked,
            CheckStatus.SKIPPED: self.skipped,
            CheckStatus.DEGRADED: self.degraded,
            CheckStatus.FAILED: self.failed,
        }
        seen: set[CheckId] = set()
        for bucket in buckets.values():
            if len(set(bucket)) != len(bucket) or seen & set(bucket):
                raise ValueError("each check appears in exactly one coverage bucket")
            seen.update(bucket)
        # Required checks must be reported; optional checks are reported when the reviewer ran them.
        if not required <= seen:
            raise ValueError("every required check appears in a coverage bucket")
        if self.complete != (required <= set(self.completed)):
            raise ValueError("complete is true only when every required check completed")
        names = [item.target.name for item in self.targets]
        if len(set(names)) != len(names):
            raise ValueError("coverage targets are unique")
        for item in self.targets:
            if set(item.checks) - PER_TARGET_CHECKS:
                raise ValueError("target coverage lists per-target checks only")
            if not set(item.checks) <= seen:
                raise ValueError("target coverage only lists reported checks")
        return self


class ReviewReport(ContractModel):
    """Callback and status body; a terminal report is the final sequence of a request."""

    schema_version: Literal["1.2"]
    request_id: Identifier
    attempt: int = Field(ge=1, le=MAX_ATTEMPT)
    artifact_id: Identifier
    policy_version_id: Identifier
    archive_sha256: Sha256
    sequence: int = Field(ge=1, le=MAX_SEQUENCE)
    status: ReportStatus
    error_code: ErrorCode = ""
    engine: Engine
    progress: Progress | None = Field(default=None, exclude_if=lambda value: value is None)
    started_at: Timestamp | None = Field(default=None, exclude_if=lambda value: value is None)
    completed_at: Timestamp | None = Field(default=None, exclude_if=lambda value: value is None)
    source_verification: SourceVerification | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    checks: tuple[CheckResult, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None, max_length=128
    )
    advisory_checks: tuple[AdvisoryCheckResult, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None, max_length=MAX_ADVISORY_CHECKS
    )
    coverage: ReportCoverage | None = Field(default=None, exclude_if=lambda value: value is None)
    findings: tuple[ReportFinding, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None, max_length=2000
    )
    suggested_category: str | None = Field(default=None, exclude_if=lambda value: value is None)
    category_confidence: float | None = Field(
        default=None, ge=0, le=1, exclude_if=lambda value: value is None
    )
    category_reason: str | None = Field(
        default=None, max_length=500, exclude_if=lambda value: value is None
    )
    risk_level: Severity | None = Field(default=None, exclude_if=lambda value: value is None)
    recommendation: Recommendation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    summary: str | None = Field(default=None, exclude_if=lambda value: value is None)
    key_points: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None, max_length=20
    )

    @field_validator("advisory_checks")
    @classmethod
    def validate_advisory_check_ids(
        cls, value: tuple[AdvisoryCheckResult, ...] | None
    ) -> tuple[AdvisoryCheckResult, ...] | None:
        if value is not None and len({item.id for item in value}) != len(value):
            raise ValueError("advisory check IDs must be unique")
        return value

    @field_validator("suggested_category")
    @classmethod
    def validate_category(cls, value: str | None) -> str | None:
        if value is not None and not _CATEGORY_ID.fullmatch(value):
            raise ValueError("suggested_category uses policy category IDs")
        return value

    @field_validator("category_confidence", mode="before")
    @classmethod
    def reject_boolean_category_confidence(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("category_confidence cannot be boolean")
        return value

    @field_validator("summary")
    @classmethod
    def validate_summary(cls, value: str | None) -> str | None:
        if value is not None and len(value) > 2000:
            raise ValueError("summary is limited to 2000 characters")
        return value

    @field_validator("key_points")
    @classmethod
    def validate_key_points(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is not None and any(len(item) > 500 for item in value):
            raise ValueError("each key point is limited to 500 characters")
        return value

    @model_validator(mode="after")
    def validate_report(self) -> Self:
        if self.status not in TERMINAL_REPORT_STATUSES:
            return self._validate_progress_report()
        return self._validate_terminal_report()

    def _validate_progress_report(self) -> Self:
        terminal_values = (
            self.started_at,
            self.completed_at,
            self.source_verification,
            self.checks,
            self.coverage,
            self.advisory_checks,
            self.findings,
            self.suggested_category,
            self.category_confidence,
            self.category_reason,
            self.risk_level,
            self.recommendation,
            self.summary,
            self.key_points,
        )
        if self.progress is None:
            raise ValueError("progress reports carry a progress object")
        if any(value is not None for value in terminal_values):
            raise ValueError("progress reports do not carry terminal report fields")
        if self.error_code:
            raise ValueError("progress reports do not carry an error code")
        expected_phase = "queued" if self.status is ReportStatus.QUEUED else "running"
        if self.progress.phase != expected_phase:
            raise ValueError("progress phase must match the report status")
        return self

    def _validate_terminal_report(self) -> Self:
        terminal_values = (
            self.completed_at,
            self.source_verification,
            self.checks,
            self.coverage,
            self.findings,
            self.suggested_category,
            self.risk_level,
            self.recommendation,
            self.summary,
            self.key_points,
        )
        if any(value is None for value in terminal_values):
            raise ValueError(
                "terminal reports carry times, checks, coverage, findings and a verdict"
            )
        coverage = self.coverage
        if coverage is None:
            raise ValueError(
                "terminal reports carry times, checks, coverage, findings and a verdict"
            )
        if self.progress is not None:
            raise ValueError("terminal reports do not carry a progress object")
        unstarted_queue_timeout = (
            self.status is ReportStatus.FAILED
            and self.error_code == "queue_timeout"
            and self.source_verification is not None
            and self.source_verification.scope == "unverified"
        )
        if self.started_at is None and not unstarted_queue_timeout:
            raise ValueError("only unstarted queue_timeout failures omit started_at")
        assert self.completed_at is not None
        if self.started_at is not None and self.completed_at < self.started_at:
            raise ValueError("completed_at cannot precede started_at")
        checks = self.checks or ()
        completed_routers = {
            check.id
            for check in checks
            if check.id in {CheckId.DECISION_MODEL, CheckId.TRIAGE_SMALL_LLM}
            and check.status is CheckStatus.COMPLETED
        }
        if len(completed_routers) > 1:
            raise ValueError("decision_model and triage_small_llm cannot both complete")
        decision_checks = [check for check in checks if isinstance(check, DecisionModelCheck)]
        has_category_suggestion = (
            self.suggested_category is not None or self.category_confidence is not None
        )
        decision_category_suggestion = (
            len(decision_checks) == 1
            and decision_checks[0].status is CheckStatus.COMPLETED
            and (
                decision_checks[0].evidence.suggested_category is not None
                or decision_checks[0].evidence.category_confidence is not None
            )
        )
        if (
            (has_category_suggestion or decision_category_suggestion)
            and len(decision_checks) == 1
            and decision_checks[0].status is CheckStatus.COMPLETED
            and self.source_verification is not None
            and self.source_verification.scope != "unverified"
        ):
            decision = decision_checks[0].evidence
            if (
                self.suggested_category is None
                or self.category_confidence is None
                or decision.suggested_category != self.suggested_category
                or decision.category_confidence is None
                or not math.isclose(decision.category_confidence, self.category_confidence)
            ):
                raise ValueError("category suggestion must match decision model evidence")

        if self.status is ReportStatus.FAILED and not self.error_code:
            raise ValueError("failed reports carry an error code")
        if self.status is ReportStatus.COMPLETED and self.error_code:
            raise ValueError("completed reports do not carry an error code")
        if self.status is ReportStatus.DEGRADED and not (
            self.error_code
            or any(check.status in {CheckStatus.DEGRADED, CheckStatus.SKIPPED} for check in checks)
        ):
            raise ValueError("degraded reports name a degraded check or an error code")
        self._validate_check_uniqueness(checks)
        self._validate_coverage_buckets(checks, coverage)
        self._validate_target_coverage(checks, coverage)
        self._validate_egress_findings(self.findings or (), checks)
        if self.started_at is None:
            if (
                any(
                    check.status is not CheckStatus.SKIPPED or check.reason != "queue_timeout"
                    for check in checks
                )
                or coverage.complete
                or coverage.completed
                or coverage.blocked
                or coverage.degraded
                or coverage.failed
                or self.findings
                or self.advisory_checks
            ):
                raise ValueError(
                    "unstarted queue_timeout reports allow only queue_timeout skipped "
                    "checks and empty findings"
                )
            self._validate_unstarted_evidence(checks)
            measured = self.source_verification
            assert measured is not None
            if any(
                value is not None
                for value in (
                    measured.archive_sha256,
                    measured.tree_sha256,
                    measured.archive_size_bytes,
                    measured.base_archive_sha256,
                    measured.base_tree_sha256,
                )
            ):
                raise ValueError(
                    "unstarted queue_timeout reports must not carry measured source fields"
                )
        if self.status is ReportStatus.COMPLETED:
            required = set(coverage.required_checks)
            for check in checks:
                if check.id in required and check.status is not CheckStatus.COMPLETED:
                    raise ValueError("completed reports complete every required check")
                if (
                    check.id not in required
                    and check.id not in ADVISORY_OPTIONAL_CHECKS
                    and check.status not in {CheckStatus.COMPLETED, CheckStatus.SKIPPED}
                ):
                    raise ValueError(
                        "optional checks are completed or skipped in a completed report"
                    )
        return self

    @staticmethod
    def _validate_unstarted_evidence(checks: tuple[CheckResult, ...]) -> None:
        for check in checks:
            ev = check.evidence
            unexecuted = True
            if isinstance(ev, ArchiveVerifyEvidence):
                unexecuted = (
                    ev.scope == "unverified"
                    and ev.archive_sha256 is None
                    and ev.tree_sha256 is None
                    and ev.archive_size_bytes is None
                    and ev.base_archive_sha256 is None
                    and ev.base_tree_sha256 is None
                    and ev.changed_path_count == 0
                    and not ev.changed_paths
                )
            elif isinstance(ev, RuntimeEvidence):
                unexecuted = (
                    ev.install == "skipped"
                    and ev.smoke == "skipped"
                    and ev.network == "skipped"
                    and ev.violation_count == 0
                    and ev.sbom_sha256 is None
                )
            elif isinstance(ev, StaticAstGraphEvidence):
                unexecuted = (
                    ev.static.scanned_file_count == 0
                    and ev.static.finding_count == 0
                    and ev.import_graph.complete is False
                    and ev.import_graph.node_count == 0
                    and ev.import_graph.edge_count == 0
                    and ev.import_graph.reachable_path_count == 0
                    and ev.import_graph.unreachable_path_count == 0
                )
            elif isinstance(ev, YaraOfflineEvidence):
                unexecuted = ev.scanned_file_count == 0 and ev.match_count == 0
            elif isinstance(ev, OsvDependencyEvidence):
                unexecuted = (
                    ev.sbom_sha256 is None
                    and ev.package_count == 0
                    and ev.vulnerability_count == 0
                    and ev.denied_license_count == 0
                    and ev.dependency_conflict_count == 0
                    and ev.direct_url_count == 0
                    and ev.vcs_count == 0
                    and (ev.framework_package_count or 0) == 0
                    and (ev.plugin_package_count or 0) == 0
                    and (ev.framework_vulnerability_count or 0) == 0
                    and (ev.plugin_vulnerability_count or 0) == 0
                )
            elif isinstance(ev, EgressObservationEvidence):
                unexecuted = (
                    ev.observed_domain_count == 0
                    and ev.violation_count == 0
                    and ev.event_count == 0
                    and not ev.events
                )
            elif isinstance(ev, DecisionModelEvidence):
                unexecuted = (
                    ev.input_tokens == 0
                    and ev.needs_ocr is None
                    and ev.suggested_category is None
                    and not ev.category_probabilities
                    and ev.truncated is False
                )
            elif isinstance(ev, TriageSmallLlmEvidence):
                unexecuted = (
                    ev.input_tokens == 0
                    and ev.output_tokens == 0
                    and ev.cost_microusd == 0
                    and ev.truncated is False
                )
            elif isinstance(ev, OcrDeepReviewEvidence):
                unexecuted = (
                    ev.command is None
                    and ev.reviewed_files == 0
                    and ev.input_tokens == 0
                    and ev.output_tokens == 0
                    and ev.partial is False
                    and ev.budget_exhausted is False
                )
            elif isinstance(ev, PyrightTypecheckEvidence):
                unexecuted = (
                    ev.checked_file_count == 0
                    and ev.error_count == 0
                    and ev.warning_count == 0
                    and ev.information_count == 0
                    and ev.truncated is False
                )
            if check.duration_ms != 0 or not unexecuted:
                raise ValueError("unstarted queue_timeout checks must carry unexecuted evidence")

    @staticmethod
    def _validate_check_uniqueness(checks: tuple[CheckResult, ...]) -> None:
        keys: set[tuple[str, str]] = set()
        for check in checks:
            target = getattr(check, "target", None)
            key = (str(check.id), target.name if target is not None else "")
            if key in keys:
                raise ValueError("check results are unique per check and runtime target")
            keys.add(key)

    @staticmethod
    def _validate_coverage_buckets(
        checks: tuple[CheckResult, ...], coverage: ReportCoverage
    ) -> None:
        worst: dict[str, CheckStatus] = {}
        for check in checks:
            name = str(check.id)
            if name not in worst or _CHECK_STATUS_ORDER.index(
                check.status
            ) < _CHECK_STATUS_ORDER.index(worst[name]):
                worst[name] = check.status
        buckets = {
            CheckStatus.COMPLETED: coverage.completed,
            CheckStatus.BLOCKED: coverage.blocked,
            CheckStatus.SKIPPED: coverage.skipped,
            CheckStatus.DEGRADED: coverage.degraded,
            CheckStatus.FAILED: coverage.failed,
        }
        reported: set[str] = set()
        for status, bucket in buckets.items():
            for check_id in bucket:
                name = str(check_id)
                if name not in worst:
                    raise ValueError("coverage buckets only reference reported checks")
                if worst[name] is not status:
                    raise ValueError("coverage buckets take the worst status of each check")
                reported.add(name)
        if reported != set(worst):
            raise ValueError("every reported check appears in a coverage bucket")

    @staticmethod
    def _validate_target_coverage(
        checks: tuple[CheckResult, ...], coverage: ReportCoverage
    ) -> None:
        grouped: dict[RuntimeTargetRef, dict[CheckId, CheckStatus]] = {}
        for check in checks:
            if isinstance(check, (RuntimeCheck, OsvDependencyCheck)):
                grouped.setdefault(check.target, {})[check.id] = check.status
        for statuses in grouped.values():
            if statuses.keys() != PER_TARGET_CHECKS:
                raise ValueError("runtime and dependency results are reported together per target")
        expected = {item.target: item.checks for item in coverage.targets}
        if grouped != expected:
            raise ValueError("runtime check results match coverage targets exactly")

    @staticmethod
    def _validate_egress_findings(
        findings: tuple[ReportFinding, ...], checks: tuple[CheckResult, ...]
    ) -> None:
        denied = {
            event.event_id
            for check in checks
            if isinstance(check, EgressObservationCheck)
            for event in check.evidence.events
            if not event.allowed
        }
        for finding in findings:
            if finding.rule_id == "EGRESS001" and finding.event_id not in denied:
                raise ValueError("EGRESS001 findings reference a denied event of an egress check")


class ReviewerHeartbeat(ContractModel):
    """Service heartbeat of a reviewer instance; replays never refresh its health window."""

    schema_version: Literal["1.2"]
    reviewer_id: Identifier
    instance_id: Identifier
    heartbeat_id: Identifier
    sampled_at: Timestamp
    capacity: int = Field(ge=0, le=1024)
    active_count: int = Field(ge=0, le=1024)
    queue_length: int = Field(ge=0, le=100_000)
    tool_versions: dict[str, str] = Field(default_factory=dict, max_length=16)
    ready: bool
    reason: ErrorCode = ""
    ruleset_updated_at: Timestamp | None = None
    component_data_updated_at: dict[str, Timestamp] = Field(default_factory=dict, max_length=16)

    @field_validator("tool_versions")
    @classmethod
    def validate_tool_versions(cls, value: dict[str, str]) -> dict[str, str]:
        if any(
            not _TOOL_NAME.fullmatch(name) or not version or len(version) > 64
            for name, version in value.items()
        ):
            raise ValueError("tool_versions maps bounded tool names to versions")
        return value

    @field_validator("component_data_updated_at")
    @classmethod
    def validate_component_data_updated_at(
        cls, value: dict[str, Timestamp]
    ) -> dict[str, Timestamp]:
        if any(not _TOOL_NAME.fullmatch(name) for name in value):
            raise ValueError("component_data_updated_at keys use bounded tool names")
        return value

    @model_validator(mode="after")
    def validate_sample(self) -> Self:
        if self.active_count > self.capacity:
            raise ValueError("active_count cannot exceed capacity")
        if self.ready == bool(self.reason):
            raise ValueError("only samples that are not ready carry a reason")
        return self


class ReviewerHeartbeatResult(ContractModel):
    applied: bool
    reason: Literal["", "replayed", "stale_sample"] = ""


class CallbackResult(ContractModel):
    """Response of the callback endpoint; applied=false reasons end or defer processing."""

    applied: bool
    reason: Literal[
        "",
        "duplicate",
        "out_of_order",
        "stale_request",
        "manual_decided",
        "duplicate_in_progress",
        "already_terminal",
        "superseded",
    ] = ""
    last_applied_sequence: int | None = Field(default=None, ge=1)
    retry_after_seconds: int | None = Field(default=None, ge=1, le=3600)

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if self.applied != (self.reason == ""):
            raise ValueError("applied results carry no reason and unapplied results carry one")
        return self


class ProtocolError(ContractModel):
    error_code: str = Field(min_length=1, max_length=96)
    message: str = Field(default="", max_length=500)
    retry_after_seconds: int | None = Field(default=None, ge=1, le=3600)


class ReviewHeaders(ContractModel):
    """Signature headers in the lowercase names listed at the top of this module."""

    protocol: str = Field(min_length=1, max_length=8)
    sender: Identifier
    key_id: Identifier
    timestamp: str = Field(pattern=r"^[0-9]{1,20}$")
    nonce: str = Field(pattern=_NONCE.pattern)
    signature: str = Field(min_length=1, max_length=200)

    @field_validator("signature")
    @classmethod
    def validate_signature(cls, value: str) -> str:
        token = value[len(SIGNATURE_PREFIX) :] if value.startswith(SIGNATURE_PREFIX) else ""
        if not _SIGNATURE_TOKEN.fullmatch(token):
            raise ValueError("signature uses the ed25519=<base64url_no_pad> form")
        return value

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> ReviewHeaders:
        """Read the signature headers case-insensitively; a missing header fails validation."""

        lowered = {str(key).lower(): str(value).strip() for key, value in headers.items()}

        def header(name: str) -> str:
            return lowered.get(name, "")

        return cls(
            protocol=header(HEADER_PROTOCOL),
            sender=header(HEADER_SENDER),
            key_id=header(HEADER_KEY_ID),
            timestamp=header(HEADER_TIMESTAMP),
            nonce=header(HEADER_NONCE),
            signature=header(HEADER_SIGNATURE),
        )


CONTRACT_SCHEMAS: tuple[tuple[str, type[BaseModel]], ...] = (
    ("review-request", ReviewRequest),
    ("review-request-accepted", ReviewRequestAccepted),
    ("review-report", ReviewReport),
    ("reviewer-heartbeat", ReviewerHeartbeat),
    ("reviewer-heartbeat-result", ReviewerHeartbeatResult),
    ("callback-result", CallbackResult),
    ("protocol-error", ProtocolError),
    ("review-headers", ReviewHeaders),
)


def contract_schemas() -> dict[str, dict[str, object]]:
    """Build the JSON Schema documents of every wire model, keyed by schema file name."""

    schemas: dict[str, dict[str, object]] = {}
    for name, model in CONTRACT_SCHEMAS:
        document = model.model_json_schema(mode="validation")
        document = {
            "$schema": document.get("$schema", "https://json-schema.org/draft/2020-12/schema"),
            "$id": f"urn:astrhub:external-review:{SCHEMA_VERSION}:{name}",
            **{key: value for key, value in document.items() if key != "$schema"},
        }
        schemas[name] = document
    return schemas


def canonical_json_bytes(value: BaseModel | Mapping[str, object]) -> bytes:
    """Serialize a contract model deterministically for hashing, signing and storage."""

    payload = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
    return json.dumps(
        payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def signing_payload(method: str, path: str, timestamp: str, nonce: str, body: bytes) -> bytes:
    """Build the six signed lines: label, method, path, timestamp, nonce and body digest."""

    return "\n".join(
        (SIGNATURE_LABEL, method.upper(), path, timestamp, nonce, body_sha256(body))
    ).encode("utf-8")


def dispatch_idempotency_key(request_id: str, attempt: int) -> str:
    return f"dispatch:{request_id}:{attempt}"


def callback_idempotency_key(request_id: str, attempt: int, sequence: int) -> str:
    return f"callback:{request_id}:{attempt}:{sequence}"


def heartbeat_idempotency_key(reviewer_id: str, heartbeat_id: str) -> str:
    return f"heartbeat:{reviewer_id}:{heartbeat_id}"


def archive_download_path(request_id: str, archive_sha256: str) -> str:
    return ARCHIVE_DOWNLOAD_PATH.format(request_id=request_id, archive_sha256=archive_sha256)


def request_status_path(request_id: str) -> str:
    return REQUEST_STATUS_PATH.format(request_id=request_id)


__all__ = [
    "ARCHIVE_DOWNLOAD_PATH",
    "ArchiveSource",
    "ArchiveVerifyCheck",
    "CONTRACT_RELEASE",
    "CALLBACK_PATH",
    "CallbackResult",
    "CheckId",
    "ADVISORY_OPTIONAL_CHECKS",
    "AdvisoryCheckResult",
    "MAX_ADVISORY_CHECKS",
    "MAX_ADVISORY_EVIDENCE_BYTES",
    "MAX_ADVISORY_EVIDENCE_DEPTH",
    "MAX_ADVISORY_EVIDENCE_ENTRIES",
    "MAX_ADVISORY_EVIDENCE_NODES",
    "MAX_ADVISORY_EVIDENCE_TEXT_LENGTH",
    "PyrightTypecheckCheck",
    "PyrightTypecheckEvidence",
    "CheckResult",
    "CheckStatus",
    "ContractModel",
    "DEGRADED_CHECK_CODES",
    "DISPATCH_PATH",
    "DEFAULT_EXECUTION_TIMEOUT_SECONDS",
    "DEFAULT_HEARTBEAT_INTERVAL_SECONDS",
    "DEFAULT_HEARTBEAT_STALE_SECONDS",
    "DEFAULT_QUEUE_TIMEOUT_SECONDS",
    "DEFAULT_TOTAL_DEADLINE_SECONDS",
    "EgressEvent",
    "EgressObservationCheck",
    "EgressObservationPolicy",
    "Engine",
    "EngineSnapshot",
    "HEADER_IDEMPOTENCY_KEY",
    "HEADER_KEY_ID",
    "HEADER_NONCE",
    "HEADER_PROTOCOL",
    "HEADER_SENDER",
    "HEADER_SIGNATURE",
    "HEADER_TIMESTAMP",
    "HEARTBEAT_PATH",
    "ImportGraphEvidence",
    "MAX_ATTEMPT",
    "MAX_DISPATCH_BYTES",
    "MAX_HEARTBEAT_BYTES",
    "MAX_REPORT_BYTES",
    "MAX_SEQUENCE",
    "MAX_TIMESTAMP_SKEW_SECONDS",
    "MARKET_SENDER",
    "Meta",
    "NONCE_TTL_SECONDS",
    "OcrDeepReviewCheck",
    "OcrPolicy",
    "OsvDependencyCheck",
    "PER_TARGET_CHECKS",
    "PROTOCOL_HEADER",
    "ProtocolError",
    "Progress",
    "RETRYABLE_REVIEWER_CODES",
    "RuntimeCheck",
    "RuntimeSelection",
    "RuntimeTargetRef",
    "ReviewHeaders",
    "ReviewReport",
    "ReviewRequest",
    "ReviewRequestAccepted",
    "ReviewerHeartbeat",
    "ReviewerHeartbeatResult",
    "ReportCoverage",
    "ReportFinding",
    "ReportStatus",
    "SOURCE_ANOMALY_CODES",
    "SCHEMA_VERSION",
    "SIGNATURE_LABEL",
    "SIGNATURE_PREFIX",
    "StaticAstGraphCheck",
    "StaticAstGraphEvidence",
    "StaticEvidence",
    "DecisionModelCheck",
    "DecisionModelEvidence",
    "TriageSmallLlmCheck",
    "YaraOfflineCheck",
    "archive_download_path",
    "body_sha256",
    "callback_idempotency_key",
    "canonical_json_bytes",
    "contract_schemas",
    "dispatch_idempotency_key",
    "heartbeat_idempotency_key",
    "request_status_path",
    "signing_payload",
]
