from __future__ import annotations

import hashlib
import json
import logging
import re

from collections.abc import Awaitable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, Literal, Mapping, Protocol, Self, runtime_checkable

from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

POLICY_SCHEMA_VERSION = "1"
SYSTEM_DISPATCH_POLICY_NAME = "system-dispatch-v1"
SYSTEM_DISPATCH_POLICY_DOCUMENT: dict[str, Any] = {
    "schema_version": POLICY_SCHEMA_VERSION,
    "required_stages": ["archive_verify", "static", "diff", "import_graph"],
    "runtime_targets": [],
    "limits": {
        "cpu": 1.0,
        "memory_mb": 1024,
        "pids": 128,
        "timeout_seconds": 300,
        "disk_mb": 2048,
        "tmpfs_mb": 256,
        "max_log_bytes": 1_048_576,
    },
    "network_profiles": {
        "install": "pypi-only-v1",
        "smoke": "none",
        "on_unverified": "fail_closed",
    },
    "llm": {"enabled": False},
    "malware": {"clamav": False, "yara_ruleset": None},
    "dependency": {"enabled": False},
    "category": {"enabled": False},
    "routing": {
        "auto_approve": False,
        "manual_review_at": "low",
        "deterministic_reject_at": "critical",
        "degraded_action": "manual_review",
        "require_complete_coverage": True,
    },
}

_CONFIG_REFERENCE = re.compile(r"^(?:config|env|secret):[A-Za-z][A-Za-z0-9._/-]{0,127}$")
_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_PROFILE_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_UNSAFE_PATH_CHARACTER = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u2060\ufeff]")


class ReviewPolicyStage(StrEnum):
    STATIC = "static"
    DIFF = "diff"
    IMPORT_GRAPH = "import_graph"
    RUNTIME = "runtime"
    CATEGORY = "category"
    CLAMAV = "clamav"
    YARA = "yara"
    DEPENDENCY = "dependency"
    LLM_PACKAGE = "llm_package"
    LLM_FILE = "llm_file"
    LLM_SUMMARY = "llm_summary"
    ARCHIVE_VERIFY = "archive_verify"
    EGRESS_OBSERVATION = "egress_observation"
    TRIAGE_SMALL_LLM = "triage_small_llm"
    DECISION_MODEL = "decision_model"
    OCR_DEEP_REVIEW = "ocr_deep_review"


RETIRED_POLICY_STAGES = frozenset(
    {
        ReviewPolicyStage.CLAMAV,
        ReviewPolicyStage.CATEGORY,
        ReviewPolicyStage.LLM_PACKAGE,
        ReviewPolicyStage.LLM_FILE,
        ReviewPolicyStage.LLM_SUMMARY,
    }
)


class ToolFailureAction(StrEnum):
    MANUAL_REVIEW = "manual_review"
    FAIL_CLOSED = "fail_closed"


class PolicySeverity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class PluginCategory(StrEnum):
    UTILITY = "utility"
    AI_CONTEXT = "ai_context"
    ENTERTAINMENT = "entertainment"
    GAME = "game"
    MEDIA = "media"
    PRODUCTIVITY = "productivity"
    INTEGRATION = "integration"
    PLATFORM_ADAPTER = "platform_adapter"
    PROVIDER_ADAPTER = "provider_adapter"
    OTHER = "other"


# AstrBot 4.30 起市场分类 ID 与官方推荐值对齐，旧的三个 ID 只在读取历史数据时映射。
LEGACY_PLUGIN_CATEGORIES = {
    "ai_tools": PluginCategory.AI_CONTEXT,
    "integrations": PluginCategory.INTEGRATION,
    "utilities": PluginCategory.UTILITY,
}
_REPORTED_LEGACY_CATEGORIES: set[str] = set()


def resolve_plugin_category(value: Any) -> PluginCategory | None:
    """Resolve a stored category value, mapping legacy IDs with a one-time warning."""
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not normalized:
        return None
    if normalized in _CATEGORY_ORDER:
        return PluginCategory(normalized)
    legacy = LEGACY_PLUGIN_CATEGORIES.get(normalized)
    if legacy is not None:
        if normalized not in _REPORTED_LEGACY_CATEGORIES:
            _REPORTED_LEGACY_CATEGORIES.add(normalized)
            LOGGER.warning(
                "Legacy plugin category %s is mapped to %s; new submissions must use the official category IDs",
                normalized,
                legacy.value,
            )
        return legacy
    return None


def resolve_category_field(value: Any) -> Any:
    """Map legacy category values inside pydantic input without rejecting unknown ones."""
    return (
        tuple(resolve_plugin_category(item) or item for item in value)
        if isinstance(value, (list, tuple))
        else resolve_plugin_category(value) or value
    )


_STAGE_ORDER = {stage: index for index, stage in enumerate(ReviewPolicyStage)}
_CATEGORY_ORDER = {category: index for index, category in enumerate(PluginCategory)}
_SEVERITY_ORDER = {severity: index for index, severity in enumerate(PolicySeverity)}
LOGGER = logging.getLogger(__name__)


class FrozenPolicyModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
        validate_default=True,
    )


class RuntimeTarget(FrozenPolicyModel):
    astrbot: str = Field(min_length=1, max_length=64)
    python: str = Field(min_length=1, max_length=16)

    @field_validator("astrbot")
    @classmethod
    def validate_astrbot_version(cls, value: str) -> str:
        normalized = _exact_version(value, "AstrBot")
        if len(Version(normalized).release) < 3:
            raise ValueError("AstrBot version must include major, minor, and patch")
        return normalized

    @field_validator("python")
    @classmethod
    def validate_python_version(cls, value: str) -> str:
        raw = value.strip()
        if not re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", raw):
            raise ValueError("Python version must be an exact major.minor or major.minor.patch")
        normalized = _exact_version(raw, "Python")
        parsed = Version(normalized)
        if parsed.is_prerelease or parsed.is_postrelease or parsed.is_devrelease:
            raise ValueError("Python runtime version must be a final release")
        return normalized


class MetadataRuntimePolicy(RuntimeTarget):
    mode: Literal["shadow", "minimum"]


class ResourceLimits(FrozenPolicyModel):
    cpu: float = Field(gt=0, le=16, allow_inf_nan=False)
    memory_mb: int = Field(ge=128, le=32768)
    pids: int = Field(ge=16, le=4096)
    timeout_seconds: int = Field(ge=10, le=3600)
    disk_mb: int = Field(default=2048, ge=128, le=32768)
    tmpfs_mb: int = Field(default=512, ge=16, le=8192)
    max_log_bytes: int = Field(default=1_048_576, ge=1024, le=16_777_216)

    @model_validator(mode="after")
    def validate_memory_limits(self) -> Self:
        if self.tmpfs_mb > self.memory_mb:
            raise ValueError("tmpfs_mb cannot exceed memory_mb")
        return self


class NetworkProfiles(FrozenPolicyModel):
    install: str = Field(min_length=1, max_length=64)
    smoke: str = Field(default="none", min_length=1, max_length=64)
    on_unverified: ToolFailureAction = ToolFailureAction.FAIL_CLOSED

    @field_validator("install", "smoke")
    @classmethod
    def validate_profile_reference(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not _PROFILE_IDENTIFIER.fullmatch(normalized):
            raise ValueError("network profile must be a versioned identifier")
        return normalized


class LlmPolicy(FrozenPolicyModel):
    enabled: bool = False
    provider_config_ref: str = "config:llm-default"
    model: str = Field(default="", max_length=128)
    prompt_version: str = Field(default="v1", min_length=1, max_length=64)
    max_tokens: int = Field(default=0, ge=0, le=1_000_000)
    max_cost_microusd: int = Field(default=0, ge=0, le=100_000_000)
    input_cost_microusd_per_million_tokens: int = Field(
        default=0,
        ge=0,
        le=100_000_000,
    )
    output_cost_microusd_per_million_tokens: int = Field(
        default=0,
        ge=0,
        le=100_000_000,
    )
    max_files: int = Field(default=20, ge=1, le=500)
    max_file_bytes: int = Field(default=262_144, ge=1024, le=2_097_152)
    required_files: tuple[str, ...] = Field(default=(), max_length=100)
    timeout_seconds: int = Field(default=90, ge=5, le=600)
    max_retries: int = Field(default=2, ge=0, le=5)

    @field_validator("provider_config_ref")
    @classmethod
    def validate_provider_reference(cls, value: str) -> str:
        return _config_reference(value)

    @field_validator("model", "prompt_version")
    @classmethod
    def validate_public_identifier(cls, value: str) -> str:
        normalized = value.strip()
        if normalized and not _SAFE_IDENTIFIER.fullmatch(normalized):
            raise ValueError("value must be a public identifier, not a credential or URL")
        return normalized

    @field_validator("required_files")
    @classmethod
    def validate_required_files(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized: list[str] = []
        for item in value:
            path = item.strip()
            parsed = PurePosixPath(path)
            if (
                not path
                or len(path) > 512
                or "\\" in path
                or _UNSAFE_PATH_CHARACTER.search(path)
                or parsed.is_absolute()
                or any(part in {"", ".", ".."} for part in parsed.parts)
                or path != parsed.as_posix()
            ):
                raise ValueError("required LLM file path is unsafe")
            if path not in normalized:
                normalized.append(path)
        return tuple(sorted(normalized))

    @model_validator(mode="after")
    def validate_enabled_budget(self) -> Self:
        if self.enabled:
            if not self.model:
                raise ValueError("enabled LLM review requires a model identifier")
            if self.max_tokens <= 0:
                raise ValueError("enabled LLM review requires a positive token budget")
            if self.max_cost_microusd <= 0:
                raise ValueError("enabled LLM review requires a positive cost budget")
            if (
                self.input_cost_microusd_per_million_tokens <= 0
                or self.output_cost_microusd_per_million_tokens <= 0
            ):
                raise ValueError("enabled LLM review requires versioned token pricing")
        elif (
            self.model
            or self.max_tokens
            or self.max_cost_microusd
            or self.input_cost_microusd_per_million_tokens
            or self.output_cost_microusd_per_million_tokens
        ):
            raise ValueError("disabled LLM review cannot carry an active model or budget")
        return self


class MalwarePolicy(FrozenPolicyModel):
    clamav: bool = False
    clamav_config_ref: str = "config:clamav-default"
    yara_ruleset: str | None = Field(default=None, max_length=128)
    max_database_age_hours: int = Field(default=24, ge=1, le=720)
    on_unknown: ToolFailureAction = ToolFailureAction.FAIL_CLOSED
    max_files: int = Field(default=2000, ge=1, le=5000)
    max_file_bytes: int = Field(default=8 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)
    max_total_bytes: int = Field(
        default=128 * 1024 * 1024,
        ge=1024,
        le=512 * 1024 * 1024,
    )
    timeout_seconds: int = Field(default=60, ge=5, le=600)
    per_file_timeout_seconds: int = Field(default=10, ge=1, le=120)
    max_matches: int = Field(default=200, ge=1, le=5000)
    max_offsets_per_match: int = Field(default=16, ge=1, le=256)
    max_output_bytes: int = Field(default=256 * 1024, ge=1024, le=4 * 1024 * 1024)
    subprocess_memory_mb: int = Field(default=512, ge=64, le=4096)

    @field_validator("clamav_config_ref")
    @classmethod
    def validate_clamav_reference(cls, value: str) -> str:
        return _config_reference(value)

    @field_validator("yara_ruleset")
    @classmethod
    def validate_yara_ruleset(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not _SAFE_IDENTIFIER.fullmatch(normalized) or "://" in normalized:
            raise ValueError("YARA ruleset must be a versioned public identifier")
        return normalized

    @model_validator(mode="after")
    def validate_scan_limits(self) -> Self:
        if self.max_file_bytes > self.max_total_bytes:
            raise ValueError("malware per-file byte limit cannot exceed total byte limit")
        if self.per_file_timeout_seconds > self.timeout_seconds:
            raise ValueError("malware per-file timeout cannot exceed total timeout")
        return self


class DependencyPolicy(FrozenPolicyModel):
    enabled: bool = True
    advisory_config_ref: str = "config:dependency-default"
    max_severity: PolicySeverity = PolicySeverity.HIGH
    max_data_age_hours: int = Field(default=24, ge=1, le=720)
    on_unavailable: ToolFailureAction = ToolFailureAction.MANUAL_REVIEW
    allow_direct_urls: bool = False
    allow_vcs: bool = False
    denied_licenses: tuple[str, ...] = ()
    private_package_prefixes: tuple[str, ...] = ()

    @field_validator("advisory_config_ref")
    @classmethod
    def validate_advisory_reference(cls, value: str) -> str:
        return _config_reference(value)

    @field_validator("denied_licenses")
    @classmethod
    def normalize_denied_licenses(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(sorted({item.strip() for item in value if item.strip()}))
        if any(
            len(item) > 128 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+()\- ]*", item)
            for item in normalized
        ):
            raise ValueError("denied dependency licenses must be bounded public identifiers")
        return normalized

    @field_validator("private_package_prefixes")
    @classmethod
    def normalize_private_prefixes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(
            sorted(
                {re.sub(r"[-_.]+", "-", item.strip().casefold()) for item in value if item.strip()}
            )
        )
        if any(
            len(item) > 64 or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", item) for item in normalized
        ):
            raise ValueError("private package prefixes must use normalized package characters")
        return normalized

    @model_validator(mode="after")
    def validate_severity_threshold(self) -> Self:
        if self.max_severity is PolicySeverity.INFO:
            raise ValueError("dependency max_severity must be low or higher")
        return self


class CategoryPolicy(FrozenPolicyModel):
    enabled: bool = False
    provider_config_ref: str = "config:llm-default"
    model: str = Field(default="", max_length=128)
    minimum_confidence: float = Field(default=0.8, ge=0, le=1, allow_inf_nan=False)
    allowed_categories: tuple[PluginCategory, ...] = tuple(PluginCategory)
    default_category: PluginCategory = PluginCategory.OTHER
    max_input_chars: int = Field(default=32_000, ge=1024, le=200_000)
    max_output_tokens: int = Field(default=512, ge=64, le=2048)
    prompt_version: str = Field(default="category-prompt-v1", max_length=128)

    @field_validator("provider_config_ref")
    @classmethod
    def validate_provider_reference(cls, value: str) -> str:
        return _config_reference(value)

    @field_validator("model", "prompt_version")
    @classmethod
    def validate_model_identifier(cls, value: str) -> str:
        normalized = value.strip()
        if normalized and not _SAFE_IDENTIFIER.fullmatch(normalized):
            raise ValueError("category model and prompt_version must be public identifiers")
        return normalized

    @field_validator("allowed_categories", "default_category", mode="before")
    @classmethod
    def resolve_legacy_category_values(cls, value: Any) -> Any:
        return resolve_category_field(value)

    @field_validator("allowed_categories")
    @classmethod
    def normalize_allowed_categories(
        cls,
        value: tuple[PluginCategory, ...],
    ) -> tuple[PluginCategory, ...]:
        if not value:
            raise ValueError("allowed_categories cannot be empty")
        if len(set(value)) != len(value):
            raise ValueError("allowed_categories cannot contain duplicates")
        return tuple(sorted(value, key=_CATEGORY_ORDER.__getitem__))

    @model_validator(mode="after")
    def validate_category_configuration(self) -> Self:
        if self.default_category not in self.allowed_categories:
            raise ValueError("default_category must be included in allowed_categories")
        if self.enabled and not self.model:
            raise ValueError("enabled category suggestion requires a model identifier")
        if not self.enabled and self.model:
            raise ValueError("disabled category suggestion cannot carry an active model")
        return self


class OcrPolicyConfig(FrozenPolicyModel):
    mode: Literal["disabled", "optional", "required"] = "disabled"
    max_tokens_budget: int | None = Field(
        default=None,
        ge=10_000,
        le=200_000,
        exclude_if=lambda value: value is None,
    )
    min_skip_confidence: float = Field(default=0.95, ge=0.0, le=1.0, allow_inf_nan=False)

    @field_validator("max_tokens_budget", mode="before")
    @classmethod
    def reject_boolean_budget(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("max_tokens_budget must be an integer")
        return value


class EgressObservationPolicyConfig(FrozenPolicyModel):
    enabled: bool = False


class RoutingPolicy(FrozenPolicyModel):
    auto_approve: bool = False
    manual_review_at: PolicySeverity = PolicySeverity.LOW
    deterministic_reject_at: PolicySeverity = PolicySeverity.CRITICAL
    degraded_action: ToolFailureAction = ToolFailureAction.MANUAL_REVIEW
    require_complete_coverage: bool = True

    @model_validator(mode="after")
    def validate_thresholds(self) -> Self:
        if _SEVERITY_ORDER[self.manual_review_at] > _SEVERITY_ORDER[PolicySeverity.MEDIUM]:
            raise ValueError("manual_review_at cannot be higher than medium")
        if _SEVERITY_ORDER[self.deterministic_reject_at] < _SEVERITY_ORDER[PolicySeverity.HIGH]:
            raise ValueError("deterministic_reject_at cannot be lower than high")
        if _SEVERITY_ORDER[self.manual_review_at] >= _SEVERITY_ORDER[self.deterministic_reject_at]:
            raise ValueError("manual review threshold must be lower than reject threshold")
        return self


class ReviewPolicyV1(FrozenPolicyModel):
    schema_version: Literal["1"]
    required_stages: tuple[ReviewPolicyStage, ...]
    runtime_targets: tuple[RuntimeTarget, ...] = ()
    metadata_runtime: MetadataRuntimePolicy | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    limits: ResourceLimits
    network_profiles: NetworkProfiles
    llm: LlmPolicy
    malware: MalwarePolicy
    dependency: DependencyPolicy
    category: CategoryPolicy = Field(default_factory=CategoryPolicy)
    ocr: OcrPolicyConfig | None = Field(default=None, exclude_if=lambda value: value is None)
    egress_observation: EgressObservationPolicyConfig | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    routing: RoutingPolicy

    @property
    def external_stages(self) -> tuple[ReviewPolicyStage, ...]:
        """Pair runtime and OSV for official targets without changing the saved policy."""
        stages = self.required_stages
        runtime = ReviewPolicyStage.RUNTIME
        dependency = ReviewPolicyStage.DEPENDENCY
        if runtime in stages and dependency not in stages:
            return (*stages, dependency)
        if dependency in stages and self.runtime_targets and runtime not in stages:
            return (*stages, runtime)
        return stages

    @field_validator("required_stages")
    @classmethod
    def normalize_required_stages(
        cls,
        value: tuple[ReviewPolicyStage, ...],
    ) -> tuple[ReviewPolicyStage, ...]:
        if not value:
            raise ValueError("required_stages cannot be empty")
        if len(set(value)) != len(value):
            raise ValueError("required_stages cannot contain duplicates")
        return tuple(sorted(value, key=_STAGE_ORDER.__getitem__))

    @field_validator("runtime_targets")
    @classmethod
    def normalize_runtime_targets(
        cls,
        value: tuple[RuntimeTarget, ...],
    ) -> tuple[RuntimeTarget, ...]:
        keys = [(Version(target.astrbot), Version(target.python)) for target in value]
        if len(set(keys)) != len(keys):
            raise ValueError("runtime_targets cannot contain duplicate version pairs")
        return tuple(
            sorted(value, key=lambda target: (Version(target.astrbot), Version(target.python)))
        )

    @model_validator(mode="after")
    def validate_stage_configuration(self) -> Self:
        required = set(self.required_stages)
        if (
            ReviewPolicyStage.DECISION_MODEL in required
            and ReviewPolicyStage.TRIAGE_SMALL_LLM in required
        ):
            raise ValueError("decision_model and triage_small_llm are mutually exclusive routers")
        if ReviewPolicyStage.STATIC not in required:
            raise ValueError("static must be a required stage")
        if self.metadata_runtime and ReviewPolicyStage.RUNTIME not in required:
            raise ValueError("metadata_runtime requires the runtime stage")
        fixed_gate = not self.metadata_runtime or self.metadata_runtime.mode == "shadow"
        if ReviewPolicyStage.RUNTIME in required and fixed_gate and not self.runtime_targets:
            raise ValueError("required runtime stage needs at least one exact runtime target")
        if ReviewPolicyStage.CATEGORY in required and not self.category.enabled:
            raise ValueError("required category stage must be enabled")
        if ReviewPolicyStage.CLAMAV in required and not self.malware.clamav:
            raise ValueError("required ClamAV stage must be enabled")
        if ReviewPolicyStage.YARA in required and not self.malware.yara_ruleset:
            raise ValueError("required YARA stage needs a ruleset")
        if ReviewPolicyStage.DEPENDENCY in required and not self.dependency.enabled:
            raise ValueError("required dependency stage must be enabled")

        llm_stages = {
            ReviewPolicyStage.LLM_PACKAGE,
            ReviewPolicyStage.LLM_FILE,
            ReviewPolicyStage.LLM_SUMMARY,
        }
        if required & llm_stages and not self.llm.enabled:
            raise ValueError("required LLM stages need LLM review enabled")
        if ReviewPolicyStage.LLM_FILE in required and ReviewPolicyStage.LLM_PACKAGE not in required:
            raise ValueError("required llm_file stage needs llm_package")
        if (
            ReviewPolicyStage.LLM_SUMMARY in required
            and not {
                ReviewPolicyStage.LLM_PACKAGE,
                ReviewPolicyStage.LLM_FILE,
            }
            <= required
        ):
            raise ValueError("required llm_summary stage needs llm_package and llm_file")
        if ReviewPolicyStage.IMPORT_GRAPH in required and ReviewPolicyStage.DIFF not in required:
            raise ValueError("required import_graph stage needs diff")
        if ReviewPolicyStage.OCR_DEEP_REVIEW in required and (
            self.ocr is None or self.ocr.mode == "disabled"
        ):
            raise ValueError("required ocr_deep_review stage needs ocr mode optional or required")
        if (
            self.ocr is not None
            and self.ocr.mode == "required"
            and ReviewPolicyStage.OCR_DEEP_REVIEW not in required
        ):
            raise ValueError("required ocr mode needs ocr_deep_review as a required stage")
        if ReviewPolicyStage.EGRESS_OBSERVATION in required and (
            self.egress_observation is None or not self.egress_observation.enabled
        ):
            raise ValueError("required egress_observation stage must be enabled")

        if self.routing.auto_approve:
            self._validate_auto_approve(required)
        return self

    def _validate_auto_approve(self, required: set[ReviewPolicyStage]) -> None:
        if ReviewPolicyStage.RUNTIME not in required:
            raise ValueError("auto approve requires runtime as a required stage")

        enabled_gates: set[ReviewPolicyStage] = set()
        if self.dependency.enabled:
            enabled_gates.add(ReviewPolicyStage.DEPENDENCY)
        if self.malware.yara_ruleset:
            enabled_gates.add(ReviewPolicyStage.YARA)
        if self.egress_observation is not None and self.egress_observation.enabled:
            enabled_gates.add(ReviewPolicyStage.EGRESS_OBSERVATION)
        if self.ocr is not None and self.ocr.mode == "required":
            enabled_gates.add(ReviewPolicyStage.OCR_DEEP_REVIEW)
        if required & {
            ReviewPolicyStage.EGRESS_OBSERVATION,
            ReviewPolicyStage.TRIAGE_SMALL_LLM,
            ReviewPolicyStage.DECISION_MODEL,
            ReviewPolicyStage.OCR_DEEP_REVIEW,
        }:
            enabled_gates.add(ReviewPolicyStage.ARCHIVE_VERIFY)
        if not enabled_gates <= required:
            missing = sorted((stage.value for stage in enabled_gates - required))
            raise ValueError(f"auto approve requires enabled review gates: {', '.join(missing)}")
        if not self.routing.require_complete_coverage:
            raise ValueError("auto approve requires complete review coverage")


def retired_policy_issues(policy: ReviewPolicyV1) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for stage in policy.required_stages:
        if stage in RETIRED_POLICY_STAGES:
            issues.append(
                {
                    "path": "required_stages",
                    "code": f"retired_policy_stage_{stage.value}",
                    "message": f"Policy stage {stage.value} has been retired",
                }
            )
    if policy.malware.clamav:
        issues.append(
            {
                "path": "malware.clamav",
                "code": "retired_policy_clamav",
                "message": "ClamAV scanning has been retired and cannot be enabled",
            }
        )
    for name in ("llm", "category"):
        if getattr(policy, name).enabled:
            issues.append(
                {
                    "path": f"{name}.enabled",
                    "code": f"retired_policy_{name}",
                    "message": f"Local {name} execution has been retired and cannot be enabled",
                }
            )
    return issues


def policy_is_external_compatible(policy: ReviewPolicyV1) -> tuple[bool, list[str]]:
    incompatible = [
        stage.value for stage in policy.required_stages if stage in RETIRED_POLICY_STAGES
    ]
    for issue in retired_policy_issues(policy):
        path = issue["path"]
        if path == "required_stages" or (path == "malware.clamav" and "clamav" in incompatible):
            continue
        incompatible.append(path)
    return not incompatible, incompatible


def parse_review_policy(payload: Mapping[str, Any] | ReviewPolicyV1) -> ReviewPolicyV1:
    if isinstance(payload, ReviewPolicyV1):
        return payload
    return ReviewPolicyV1.model_validate(dict(payload))


def is_declaration_free_policy(payload: Mapping[str, Any] | ReviewPolicyV1) -> bool:
    """Return True only for the canonical system dispatch policy."""
    policy = parse_review_policy(payload)
    return review_policy_sha256(policy) == review_policy_sha256(SYSTEM_DISPATCH_POLICY_DOCUMENT)


def is_declaration_free_policy_doc(policy_doc: Mapping[str, Any] | None) -> bool:
    if not isinstance(policy_doc, Mapping) or not policy_doc:
        return False
    try:
        return is_declaration_free_policy(policy_doc)
    except Exception:
        return False


def review_mode_is_explicit(settings: Any) -> bool:
    """Return whether the configured review mode was explicitly selected."""
    return bool(getattr(settings, "explicit", False))


def should_use_system_dispatch_policy(mode: str, *, explicit: bool) -> bool:
    """Return whether a new artifact must use the canonical system policy."""
    return mode in {"manual", "off"} or (mode == "external" and explicit)


async def resolve_bound_review_mode(
    repository: Any,
    artifact: Mapping[str, Any],
    configured_mode: str,
) -> str:
    """Keep a bound artifact on its recorded mode and default legacy snapshots to external."""
    coverage = artifact.get("review_coverage")
    if isinstance(coverage, Mapping):
        bound_mode = str(coverage.get("review_mode") or "").strip().lower()
        if bound_mode in {"off", "manual", "external"}:
            return bound_mode

    if artifact.get("policy_version_id"):
        policy = await repository.get_review_policy(str(artifact["policy_version_id"]))
        if policy is not None and not is_declaration_free_policy_doc(policy.get("policy")):
            return "external"
    return configured_mode if configured_mode in {"off", "manual", "external"} else "manual"


@runtime_checkable
class _ReviewPolicyLoader(Protocol):
    def __call__(self, *, limit: int, offset: int) -> Awaitable[list[dict[str, Any]]]:
        raise NotImplementedError


async def ensure_system_dispatch_policy(
    repository: Any,
    *,
    force_activate: bool = False,
) -> dict[str, Any]:
    """Ensure the canonical system policy exists and has a current validation snapshot."""
    del force_activate
    parsed = parse_review_policy(SYSTEM_DISPATCH_POLICY_DOCUMENT)
    policy_payload = parsed.model_dump(mode="json")
    sha = review_policy_sha256(parsed)
    now = datetime.now(UTC)
    validation_summary = {
        "valid": True,
        "policy_sha256": sha,
        "schema_version": parsed.schema_version,
        "issues": [],
        "readiness_checked": False,
    }

    list_policies = getattr(repository, "list_review_policies", None)
    if not isinstance(list_policies, _ReviewPolicyLoader):
        raise ValueError("review_policy_repository_unsupported")

    async def find_existing() -> dict[str, Any] | None:
        offset = 0
        while True:
            rows = await list_policies(limit=200, offset=offset)
            existing = next(
                (
                    row
                    for row in rows
                    if str(row.get("version") or "") == SYSTEM_DISPATCH_POLICY_NAME
                ),
                None,
            )
            if existing is not None or len(rows) < 200:
                return existing
            offset += len(rows)

    existing = await find_existing()
    if existing is None:
        try:
            existing = await repository.create_review_policy(
                {
                    "version": SYSTEM_DISPATCH_POLICY_NAME,
                    "schema_version": parsed.schema_version,
                    "status": "draft",
                    "is_default": True,
                    "policy": policy_payload,
                    "policy_sha256": sha,
                    "created_by_user_id": None,
                    "created_by_nickname": "system",
                    "validation_summary": validation_summary,
                    "validated_at": now,
                }
            )
        except Exception:
            existing = await find_existing()
            if existing is None:
                raise

    if str(existing.get("policy_sha256") or "") != sha:
        raise ValueError("review_policy_version_conflict")
    if str(existing.get("status") or "") == "retired":
        raise ValueError("system_dispatch_policy_retired")

    if (
        (existing.get("validation_summary") or {}).get("valid") is not True
        or str((existing.get("validation_summary") or {}).get("policy_sha256") or "") != sha
        or not existing.get("validated_at")
    ):
        await repository.transition_review_policy(
            str(existing["id"]),
            action="validate",
            expected_policy_sha256=sha,
            expected_active_policy_id=None,
            validation_summary=validation_summary,
            event={
                "action": "validate",
                "actor_user_id": None,
                "actor_nickname": "system",
                "reason": "system dispatch policy validation",
                "request_id": f"sys-validate-{existing['id']}",
                "idempotency_key": f"sys-validate:{existing['id']}:{sha[:16]}",
                "base_version": "",
                "diff": {},
            },
        )
        refreshed = await repository.get_review_policy(str(existing["id"]))
        if refreshed is None:
            raise ValueError("review_policy_unavailable")
        existing = refreshed

    if (existing.get("validation_summary") or {}).get("valid") is not True:
        raise ValueError("review_policy_invalid")
    return existing


def canonical_policy_json(payload: Mapping[str, Any] | ReviewPolicyV1) -> str:
    policy = parse_review_policy(payload)
    return json.dumps(
        policy.model_dump(mode="json"),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )


def review_policy_sha256(payload: Mapping[str, Any] | ReviewPolicyV1) -> str:
    return hashlib.sha256(canonical_policy_json(payload).encode("utf-8")).hexdigest()


_LEGACY_CATEGORY_NAMES = {
    "ai_context": "ai_tools",
    "integration": "integrations",
    "utility": "utilities",
}
_LEGACY_CATEGORY_ORDER = {
    "ai_tools": 0,
    "entertainment": 1,
    "integrations": 2,
    "productivity": 3,
    "utilities": 4,
    "other": 5,
}


def legacy_review_policy_sha256(payload: Mapping[str, Any] | ReviewPolicyV1) -> str:
    """Hash a stored policy the way releases before AstrBot 4.30 did, or return an empty string."""
    document = parse_review_policy(payload).model_dump(mode="json")
    category = document.get("category")
    if not isinstance(category, dict):
        return ""
    allowed = category.get("allowed_categories")
    if not isinstance(allowed, list) or not allowed:
        return ""
    legacy_names = [_LEGACY_CATEGORY_NAMES.get(str(value), str(value)) for value in allowed]
    if any(name not in _LEGACY_CATEGORY_ORDER for name in legacy_names):
        return ""
    category["allowed_categories"] = sorted(legacy_names, key=_LEGACY_CATEGORY_ORDER.__getitem__)
    default_category = str(category.get("default_category") or "")
    category["default_category"] = _LEGACY_CATEGORY_NAMES.get(default_category, default_category)
    serialized = json.dumps(document, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def policy_matches_sha256(payload: Mapping[str, Any] | ReviewPolicyV1, expected: str) -> bool:
    """Accept the current canonical hash or the pre-4.30 category ordering."""
    digest = str(expected or "")
    if not digest:
        return False
    return digest in {review_policy_sha256(payload), legacy_review_policy_sha256(payload)}


def review_policy_json_schema() -> dict[str, Any]:
    return ReviewPolicyV1.model_json_schema()


def _config_reference(value: str) -> str:
    normalized = value.strip()
    if not _CONFIG_REFERENCE.fullmatch(normalized):
        raise ValueError("secret-backed values must use a config, env, or secret reference")
    return normalized


def _exact_version(value: str, label: str) -> str:
    raw = value.strip()
    if not raw or raw.lower() == "latest":
        raise ValueError(f"{label} version must be exact and cannot use latest")
    try:
        parsed = Version(raw)
    except InvalidVersion as exc:
        raise ValueError(f"{label} version must be an exact PEP 440 version") from exc
    if parsed.local is not None:
        raise ValueError(f"{label} version cannot use a local version label")
    return str(parsed)
