from __future__ import annotations

import hashlib
import copy
import json
from typing import Any

import pytest
from pydantic import ValidationError

from app.artifacts.policy import (
    POLICY_SCHEMA_VERSION,
    OcrPolicyConfig,
    ReviewPolicyStage,
    ReviewPolicyV1,
    canonical_policy_json,
    policy_is_external_compatible,
    policy_matches_sha256,
    retired_policy_issues,
    review_policy_json_schema,
    review_policy_sha256,
)

pytestmark = pytest.mark.unit


def policy_payload() -> dict:
    return {
        "schema_version": "1",
        "required_stages": ["static", "runtime", "dependency"],
        "runtime_targets": [
            {"astrbot": "4.26.5", "python": "3.12"},
            {"astrbot": "4.27.0", "python": "3.12"},
        ],
        "limits": {
            "cpu": 1,
            "memory_mb": 768,
            "pids": 128,
            "timeout_seconds": 120,
        },
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {
            "enabled": True,
            "model": "configured-model",
            "max_tokens": 24000,
            "max_cost_microusd": 100000,
            "input_cost_microusd_per_million_tokens": 1000000,
            "output_cost_microusd_per_million_tokens": 4000000,
        },
        "malware": {"clamav": True, "yara_ruleset": "market-v1"},
        "dependency": {"max_severity": "high", "max_data_age_hours": 24},
        "category": {
            "enabled": True,
            "model": "configured-category-model",
            "minimum_confidence": 0.8,
        },
        "routing": {"auto_approve": False, "manual_review_at": "low"},
    }


def test_review_policy_matches_versioned_design_and_is_immutable() -> None:
    policy = ReviewPolicyV1.model_validate(policy_payload())

    assert policy.schema_version == POLICY_SCHEMA_VERSION
    assert policy.required_stages == (
        ReviewPolicyStage.STATIC,
        ReviewPolicyStage.RUNTIME,
        ReviewPolicyStage.DEPENDENCY,
    )
    assert policy.runtime_targets[0].astrbot == "4.26.5"
    assert policy.network_profiles.smoke == "none"
    assert policy.llm.provider_config_ref == "config:llm-default"
    assert policy.category.default_category.value == "other"
    assert policy.category.provider_config_ref == "config:llm-default"
    assert policy.category.prompt_version == "category-prompt-v1"
    assert policy.category.max_output_tokens == 512
    assert policy.malware.max_file_bytes == 8 * 1024 * 1024
    assert policy.malware.max_total_bytes == 128 * 1024 * 1024
    assert policy.malware.max_files == 2000
    assert policy.malware.timeout_seconds == 60
    assert policy.malware.per_file_timeout_seconds == 10
    assert policy.malware.max_matches == 200

    with pytest.raises(ValidationError):
        policy.routing.auto_approve = True


def test_ocr_policy_config_budget_defaults_and_accepts_valid_values() -> None:
    assert OcrPolicyConfig().max_tokens_budget is None
    assert "max_tokens_budget" not in OcrPolicyConfig(mode="optional").model_dump(mode="json")
    for value in (10_000, 30_000, 100_000, 200_000, "100000", 100_000.0):
        assert OcrPolicyConfig.model_validate(
            {"max_tokens_budget": value}
        ).max_tokens_budget == int(value)


def test_stored_ocr_policy_without_budget_preserves_pre_pr_hash() -> None:
    stored = policy_payload()
    stored["ocr"] = {"mode": "optional", "min_skip_confidence": 0.95}
    expected_canonical = (
        '{"category":{"allowed_categories":["utility","ai_context","entertainment",'
        '"game","media","productivity","integration","platform_adapter",'
        '"provider_adapter","other"],"default_category":"other","enabled":true,'
        '"max_input_chars":32000,"max_output_tokens":512,"minimum_confidence":0.8,'
        '"model":"configured-category-model","prompt_version":"category-prompt-v1",'
        '"provider_config_ref":"config:llm-default"},"dependency":{"advisory_config_ref":'
        '"config:dependency-default","allow_direct_urls":false,"allow_vcs":false,'
        '"denied_licenses":[],"enabled":true,"max_data_age_hours":24,"max_severity":"high",'
        '"on_unavailable":"manual_review","private_package_prefixes":[]},"limits":{"cpu":1.0,'
        '"disk_mb":2048,"max_log_bytes":1048576,"memory_mb":768,"pids":128,"timeout_seconds":120,'
        '"tmpfs_mb":512},"llm":{"enabled":true,"input_cost_microusd_per_million_tokens":1000000,'
        '"max_cost_microusd":100000,"max_file_bytes":262144,"max_files":20,"max_retries":2,'
        '"max_tokens":24000,"model":"configured-model","output_cost_microusd_per_million_tokens":'
        '4000000,"prompt_version":"v1","provider_config_ref":"config:llm-default",'
        '"required_files":[],"timeout_seconds":90},"malware":{"clamav":true,"clamav_config_ref":'
        '"config:clamav-default","max_database_age_hours":24,"max_file_bytes":8388608,"max_files":2000,'
        '"max_matches":200,"max_offsets_per_match":16,"max_output_bytes":262144,"max_total_bytes":'
        '134217728,"on_unknown":"fail_closed","per_file_timeout_seconds":10,"subprocess_memory_mb":512,'
        '"timeout_seconds":60,"yara_ruleset":"market-v1"},"network_profiles":{"install":"pypi-only-v1",'
        '"on_unverified":"fail_closed","smoke":"none"},"ocr":{"min_skip_confidence":0.95,'
        '"mode":"optional"},"required_stages":["static","runtime","dependency"],"routing":{'
        '"auto_approve":false,"degraded_action":"manual_review","deterministic_reject_at":"critical",'
        '"manual_review_at":"low","require_complete_coverage":true},"runtime_targets":[{"astrbot":'
        '"4.26.5","python":"3.12"},{"astrbot":"4.27.0","python":"3.12"}],"schema_version":"1"}'
    )
    expected_sha = "4c173068592ca70d6ddf1f555af84638a66addc1b6eb5cab108b9dcd554f62d6"

    assert canonical_policy_json(stored) == expected_canonical
    assert review_policy_sha256(stored) == expected_sha
    assert policy_matches_sha256(stored, expected_sha)

    explicit_hashes = []
    for budget in (100_000, 30_000):
        explicit = copy.deepcopy(stored)
        explicit["ocr"]["max_tokens_budget"] = budget
        explicit_canonical = canonical_policy_json(explicit)
        explicit_hash = review_policy_sha256(explicit)
        assert f'"max_tokens_budget":{budget}' in explicit_canonical
        assert explicit_hash == hashlib.sha256(explicit_canonical.encode()).hexdigest()
        assert explicit_hash != expected_sha
        assert policy_matches_sha256(explicit, explicit_hash)
        explicit_hashes.append(explicit_hash)

    assert explicit_hashes[0] != explicit_hashes[1]


@pytest.mark.parametrize("value", [9_999, 200_001, 100_000.5, True, False])
def test_ocr_policy_config_budget_rejects_invalid_values(value: Any) -> None:
    with pytest.raises(ValidationError):
        OcrPolicyConfig.model_validate({"max_tokens_budget": value})


def test_review_policy_json_schema_is_strict_and_versioned() -> None:
    schema = review_policy_json_schema()

    assert schema["additionalProperties"] is False
    assert schema["properties"]["schema_version"]["const"] == "1"
    assert "schema_version" in schema["required"]
    assert schema["$defs"]["LlmPolicy"]["additionalProperties"] is False
    assert schema["$defs"]["RuntimeTarget"]["additionalProperties"] is False
    assert "api_key" not in json.dumps(schema).lower()


def test_review_policy_requires_an_explicit_supported_schema_version() -> None:
    missing = policy_payload()
    missing.pop("schema_version")
    with pytest.raises(ValidationError, match="Field required"):
        ReviewPolicyV1.model_validate(missing)

    unsupported = policy_payload()
    unsupported["schema_version"] = "2"
    with pytest.raises(ValidationError, match="Input should be '1'"):
        ReviewPolicyV1.model_validate(unsupported)


@pytest.mark.parametrize(
    "version",
    ["latest", ">=4.26.5", "4.26.*", "main", "4.26.5+local"],
)
def test_review_policy_rejects_non_exact_astrbot_versions(version: str) -> None:
    payload = policy_payload()
    payload["runtime_targets"] = [{"astrbot": version, "python": "3.12"}]

    with pytest.raises(ValidationError):
        ReviewPolicyV1.model_validate(payload)


@pytest.mark.parametrize("version", ["latest", ">=3.12", "3.12.*", "3.12rc1"])
def test_review_policy_rejects_non_exact_python_versions(version: str) -> None:
    payload = policy_payload()
    payload["runtime_targets"] = [{"astrbot": "4.26.5", "python": version}]

    with pytest.raises(ValidationError):
        ReviewPolicyV1.model_validate(payload)


def test_review_policy_rejects_duplicate_stages_and_targets() -> None:
    duplicate_stage = policy_payload()
    duplicate_stage["required_stages"].append("static")
    with pytest.raises(ValidationError, match="required_stages cannot contain duplicates"):
        ReviewPolicyV1.model_validate(duplicate_stage)

    duplicate_target = policy_payload()
    duplicate_target["runtime_targets"].append({"astrbot": "4.26.5", "python": "3.12.0"})
    with pytest.raises(ValidationError, match="duplicate version pairs"):
        ReviewPolicyV1.model_validate(duplicate_target)


@pytest.mark.parametrize(
    ("stages", "update", "message"),
    [
        (["runtime"], {}, "static must be a required stage"),
        (["static", "runtime"], {"runtime_targets": []}, "exact runtime target"),
        (["static", "category"], {"category": {"enabled": False}}, "must be enabled"),
        (["static", "clamav"], {"malware": {"clamav": False}}, "must be enabled"),
        (["static", "yara"], {"malware": {"clamav": True}}, "needs a ruleset"),
        (
            ["static", "dependency"],
            {"dependency": {"enabled": False}},
            "must be enabled",
        ),
        (["static", "llm_file"], {}, "needs llm_package"),
        (["static", "llm_summary", "llm_package"], {}, "needs llm_package and llm_file"),
        (["static", "import_graph"], {}, "needs diff"),
    ],
)
def test_review_policy_validates_stage_dependencies(
    stages: list[str],
    update: dict,
    message: str,
) -> None:
    payload = policy_payload()
    payload["required_stages"] = stages
    payload.update(copy.deepcopy(update))

    with pytest.raises(ValidationError, match=message):
        ReviewPolicyV1.model_validate(payload)


def test_review_policy_auto_approve_requires_every_enabled_gate() -> None:
    payload = policy_payload()
    payload["routing"]["auto_approve"] = True

    with pytest.raises(ValidationError, match="enabled review gates"):
        ReviewPolicyV1.model_validate(payload)

    payload["required_stages"] = [
        "static",
        "runtime",
        "clamav",
        "yara",
        "dependency",
        "llm_package",
        "llm_file",
        "llm_summary",
    ]
    policy = ReviewPolicyV1.model_validate(payload)
    assert policy.routing.auto_approve is True


def test_review_policy_auto_approve_requires_runtime_and_complete_coverage() -> None:
    payload = policy_payload()
    payload["routing"]["auto_approve"] = True
    payload["llm"] = {"enabled": False}
    payload["malware"] = {"clamav": False}
    payload["dependency"] = {"enabled": False}
    payload["required_stages"] = ["static"]

    with pytest.raises(ValidationError, match="requires runtime"):
        ReviewPolicyV1.model_validate(payload)

    payload["required_stages"] = ["static", "runtime"]
    payload["routing"]["require_complete_coverage"] = False
    with pytest.raises(ValidationError, match="complete review coverage"):
        ReviewPolicyV1.model_validate(payload)


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("llm", "provider_config_ref", "sk-secret-value"),
        ("llm", "provider_config_ref", "https://provider.invalid/key"),
        ("malware", "clamav_config_ref", "token=secret"),
        ("dependency", "advisory_config_ref", "secret"),
        ("category", "provider_config_ref", "env://CATEGORY_KEY"),
    ],
)
def test_review_policy_only_accepts_secret_config_references(
    section: str,
    field: str,
    value: str,
) -> None:
    payload = policy_payload()
    payload[section][field] = value

    with pytest.raises(ValidationError, match="config, env, or secret reference"):
        ReviewPolicyV1.model_validate(payload)


def test_review_policy_rejects_unknown_secret_fields() -> None:
    payload = policy_payload()
    payload["llm"]["api_key"] = "not-allowed"

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ReviewPolicyV1.model_validate(payload)


def test_review_policy_rejects_a_yara_ruleset_url() -> None:
    payload = policy_payload()
    payload["malware"]["yara_ruleset"] = "https://author.invalid/rules"

    with pytest.raises(ValidationError, match="versioned public identifier"):
        ReviewPolicyV1.model_validate(payload)


@pytest.mark.parametrize(
    ("section", "updates", "message"),
    [
        ("limits", {"tmpfs_mb": 1024, "memory_mb": 768}, "cannot exceed"),
        ("llm", {"enabled": True, "model": "", "max_tokens": 10}, "requires a model"),
        ("llm", {"max_cost_microusd": 0}, "positive cost budget"),
        (
            "llm",
            {"input_cost_microusd_per_million_tokens": 0},
            "versioned token pricing",
        ),
        ("llm", {"enabled": False, "model": "configured", "max_tokens": 0}, "disabled LLM"),
        ("routing", {"manual_review_at": "high"}, "cannot be higher than medium"),
        ("routing", {"deterministic_reject_at": "medium"}, "cannot be lower than high"),
        (
            "malware",
            {"max_file_bytes": 2 * 1024 * 1024, "max_total_bytes": 1024 * 1024},
            "per-file byte limit",
        ),
        (
            "malware",
            {"timeout_seconds": 10, "per_file_timeout_seconds": 11},
            "per-file timeout",
        ),
    ],
)
def test_review_policy_validates_cross_field_thresholds(
    section: str,
    updates: dict,
    message: str,
) -> None:
    payload = policy_payload()
    payload[section].update(updates)

    with pytest.raises(ValidationError, match=message):
        ReviewPolicyV1.model_validate(payload)


def test_review_policy_canonical_json_and_hash_ignore_set_order() -> None:
    first = policy_payload()
    second = copy.deepcopy(first)
    second["required_stages"] = list(reversed(second["required_stages"]))
    second["runtime_targets"] = list(reversed(second["runtime_targets"]))
    second["category"]["allowed_categories"] = [
        "other",
        "provider_adapter",
        "platform_adapter",
        "integration",
        "productivity",
        "media",
        "game",
        "entertainment",
        "ai_context",
        "utility",
    ]

    canonical = canonical_policy_json(first)
    assert canonical == canonical_policy_json(second)
    assert review_policy_sha256(first) == review_policy_sha256(second)
    assert len(review_policy_sha256(first)) == 64
    assert " " not in canonical


def test_review_policy_accepts_legacy_category_ids() -> None:
    payload = policy_payload()
    payload["category"]["allowed_categories"] = ["utilities", "entertainment", "other"]
    payload["category"]["default_category"] = "utilities"

    policy = ReviewPolicyV1.model_validate(payload)

    assert [category.value for category in policy.category.allowed_categories] == [
        "utility",
        "entertainment",
        "other",
    ]
    assert policy.category.default_category.value == "utility"


def test_stored_policy_hash_survives_category_renaming() -> None:
    payload = policy_payload()
    payload["category"]["allowed_categories"] = [
        "ai_tools",
        "entertainment",
        "integrations",
        "productivity",
        "utilities",
        "other",
    ]
    payload["category"]["default_category"] = "ai_tools"
    policy = ReviewPolicyV1.model_validate(payload)

    legacy_document = policy.model_dump(mode="json")
    legacy_document["category"]["allowed_categories"] = [
        "ai_tools",
        "entertainment",
        "integrations",
        "productivity",
        "utilities",
        "other",
    ]
    legacy_document["category"]["default_category"] = "ai_tools"
    legacy_hash = hashlib.sha256(
        json.dumps(
            legacy_document, ensure_ascii=True, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    ).hexdigest()

    assert legacy_hash != review_policy_sha256(policy)
    assert policy_matches_sha256(policy, legacy_hash)
    assert policy_matches_sha256(policy, review_policy_sha256(policy))
    assert not policy_matches_sha256(policy, "0" * 64)


def test_external_compatibility_distinguishes_historical_and_new_policies() -> None:
    historical = ReviewPolicyV1.model_validate(policy_payload())
    compatible, incompatible = policy_is_external_compatible(historical)
    assert compatible is False
    assert set(incompatible) == {"malware.clamav", "llm.enabled", "category.enabled"}
    assert [issue["code"] for issue in retired_policy_issues(historical)] == [
        "retired_policy_clamav",
        "retired_policy_llm",
        "retired_policy_category",
    ]

    modern_doc = {
        "schema_version": "1",
        "required_stages": [
            "static",
            "diff",
            "archive_verify",
            "yara",
            "runtime",
            "dependency",
            "egress_observation",
            "triage_small_llm",
            "ocr_deep_review",
        ],
        "runtime_targets": [{"astrbot": "4.26.5", "python": "3.12"}],
        "limits": {
            "cpu": 1,
            "memory_mb": 768,
            "pids": 128,
            "timeout_seconds": 120,
        },
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False, "yara_ruleset": "market-v1"},
        "dependency": {"enabled": True, "max_severity": "high"},
        "ocr": {"mode": "required", "min_skip_confidence": 0.95},
        "egress_observation": {"enabled": True},
        "routing": {"auto_approve": True, "manual_review_at": "low"},
    }
    modern = ReviewPolicyV1.model_validate(modern_doc)
    assert policy_is_external_compatible(modern) == (True, [])
    assert retired_policy_issues(modern) == []
