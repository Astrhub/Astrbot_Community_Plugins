from collections.abc import Mapping
from pathlib import Path

import pytest

from app.artifacts.policy import ReviewPolicyV1, parse_review_policy
from app.artifacts.runtime import _finalize_review_status
from app.config import load_settings

pytestmark = pytest.mark.unit


def test_api_uses_live_worker_health_without_copying_scanner_endpoints(tmp_path: Path) -> None:
    config = load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "absent.env"),
            "ARTIFACT_ADVANCED_REVIEW_ENABLED": "true",
        }
    ).artifacts
    compatible_policy = parse_review_policy(
        {
            "schema_version": "1",
            "required_stages": ["static", "archive_verify", "yara", "dependency"],
            "runtime_targets": [],
            "limits": {"cpu": 1, "memory_mb": 768, "pids": 128, "timeout_seconds": 120},
            "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
            "llm": {"enabled": False},
            "malware": {"clamav": False, "yara_ruleset": "market-v1"},
            "dependency": {"enabled": True, "max_severity": "high"},
            "routing": {"auto_approve": False},
        }
    )

    def status(
        policy_model: ReviewPolicyV1 | None,
        health: Mapping[str, Mapping[str, object]],
        remote: bool,
    ) -> dict[str, object]:
        return _finalize_review_status(
            config.review.public_status(),
            policy={"enabled": True, "ready": True},
            policy_model=policy_model,
            tool_health=health,
            config=config,
            remote_tools=remote,
        )

    ready_health = {
        "static_ast_graph": {"enabled": True, "ready": True},
        "archive_verify": {"enabled": True, "ready": True},
        "yara": {"enabled": True, "ready": True},
        "yara_offline": {"enabled": True, "ready": True},
        "dependency": {"enabled": True, "ready": True},
        "osv_dependency": {"enabled": True, "ready": True},
    }
    assert status(compatible_policy, ready_health, True)["ready"] is True
    assert status(compatible_policy, {}, True)["ready"] is False
    assert (
        status(
            compatible_policy,
            {
                **ready_health,
                "yara": {"enabled": True, "ready": False, "reason": "yara_data_stale"},
            },
            True,
        )["ready"]
        is False
    )
    assert (
        status(
            compatible_policy,
            {**ready_health, "archive_verify": {"enabled": True, "ready": False}},
            True,
        )["ready"]
        is False
    )
    assert status(compatible_policy, ready_health, False)["ready"] is False


def test_retired_clamav_and_legacy_llm_policies_never_report_ready(tmp_path: Path) -> None:
    config = load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "absent.env"),
            "ARTIFACT_ADVANCED_REVIEW_ENABLED": "true",
        }
    ).artifacts
    retired_policy = parse_review_policy(
        {
            "schema_version": "1",
            "required_stages": ["static", "clamav", "llm_package"],
            "runtime_targets": [],
            "limits": {"cpu": 1, "memory_mb": 768, "pids": 128, "timeout_seconds": 120},
            "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
            "llm": {
                "enabled": True,
                "model": "legacy-model",
                "max_tokens": 1000,
                "max_cost_microusd": 1000,
                "input_cost_microusd_per_million_tokens": 1000,
                "output_cost_microusd_per_million_tokens": 1000,
            },
            "malware": {"clamav": True},
            "dependency": {"enabled": False},
            "routing": {"auto_approve": False},
        }
    )

    result = _finalize_review_status(
        config.review.public_status(),
        policy={"enabled": True, "ready": True},
        policy_model=retired_policy,
        tool_health={
            "clamav": {"ready": True},
            "llm": {"ready": True},
            "static_ast_graph": {"enabled": True, "ready": True},
        },
        config=config,
        remote_tools=True,
    )

    payload: Mapping[str, object] = result
    assert payload["ready"] is False
    components = payload["components"]
    assert isinstance(components, Mapping)
    clamav = components["clamav"]
    assert isinstance(clamav, Mapping)
    llm = components["llm"]
    assert isinstance(llm, Mapping)
    assert clamav["reasons"] == ["retired_policy_clamav"]
    assert llm["reasons"] == ["retired_policy_llm"]
