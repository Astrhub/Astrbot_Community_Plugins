from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from functools import partial
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.artifacts.policy import review_policy_sha256
from app.artifacts.policy_service import ReviewPolicyService
from app.artifacts.repository import ArtifactRepository
from app.artifacts.routes import _policy_envelope
from app.config import load_settings
from app.main import create_app
from app.store import InMemoryMarketStore
from tests.support.accounts import fixture_password_hash

pytestmark = pytest.mark.unit


def _policy_payload(*, runtime: bool = False) -> dict:
    return {
        "schema_version": "1",
        "required_stages": ["static", *(["runtime"] if runtime else [])],
        "runtime_targets": ([{"astrbot": "4.26.5", "python": "3.12"}] if runtime else []),
        "limits": {
            "cpu": 1,
            "memory_mb": 768,
            "pids": 128,
            "timeout_seconds": 120,
        },
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False},
        "dependency": {"enabled": False},
        "routing": {"auto_approve": False, "manual_review_at": "low"},
    }


def _client(*, maintenance: bool = False) -> TestClient:
    settings = load_settings(
        {
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "ARTIFACT_LOCAL_ROOT": "/tmp/review-policy-routes",
            "ARTIFACT_ADVANCED_REVIEW_ENABLED": "true",
            "ARTIFACT_RUNTIME_REVIEW_ENABLED": "true",
            "ARTIFACT_RUNTIME_CONTAINER_IMAGE": f"astrbot-runtime@sha256:{'1' * 64}",
            "DATABASE_URL": "postgresql://example.invalid/market",
            "REDIS_URL": "redis://example.invalid/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "ARTIFACT_REVIEW_MAINTENANCE": "true" if maintenance else "false",
        }
    )
    store = InMemoryMarketStore()
    store.create_internal_admin("coreadmin", fixture_password_hash("core-pass-123"))
    store.create_internal_user("reviewer", fixture_password_hash("admin-pass-123"), "admin")
    store.create_internal_user("author", fixture_password_hash("user-pass-123"), "user")
    return TestClient(create_app(settings=settings, store=store), follow_redirects=False)


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/v1/auth/internal/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text


def _register_external_reviewer_heartbeat(
    client: TestClient,
    *,
    runtime_ready: bool = True,
    runtime_reason: str = "",
) -> None:
    app = client.app
    if not isinstance(app, FastAPI):
        raise TypeError("TestClient app is not FastAPI")
    repository = app.state.artifact_runtime.repository
    portal = client.portal
    if portal is None:
        raise RuntimeError("TestClient portal is unavailable")
    portal.call(
        partial(
            repository.upsert_review_worker_heartbeat,
            worker_kind="external_reviewer",
            worker_id="reviewer-route-test",
            components={
                "reviewer": {
                    "ready": True,
                    "reason": "",
                    "version": "reviewer-v1",
                    "data_updated_at": "",
                },
                "static_ast_graph": {
                    "ready": True,
                    "reason": "",
                    "version": "ast-v1",
                    "data_updated_at": "",
                },
                "runtime": {
                    "ready": runtime_ready,
                    "reason": runtime_reason,
                    "version": "runtime-v1",
                    "data_updated_at": "",
                },
            },
            ttl_seconds=60,
            capacity=4,
            active_count=0,
            queue_length=0,
            sampled_at=datetime.now(UTC).isoformat(),
            heartbeat_id="hb-policy-route-1" if runtime_ready else "hb-policy-route-2",
        )
    )


def _create_static_policy(client: TestClient) -> dict:
    response = client.post(
        "/v1/core-admin/review-policies",
        json={
            "version": "policy-static-v1",
            "policy": _policy_payload(),
            "reason": "Initial static policy",
            "idempotency_key": "policy-static-create",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["policy"]


@pytest.mark.parametrize("maintenance", [False, True])
def test_policy_routes_enforce_roles_idempotency_and_active_snapshot(
    maintenance: bool,
) -> None:
    with _client(maintenance=maintenance) as client:
        _register_external_reviewer_heartbeat(client)
        assert client.get("/v1/admin/review-policies/active").status_code == 401
        _login(client, "author", "user-pass-123")
        assert client.get("/v1/admin/review-policies/active").status_code == 403
        assert client.get("/v1/core-admin/review-policies").status_code == 403

        _login(client, "reviewer", "admin-pass-123")
        empty = client.get("/v1/admin/review-policies/active")
        assert empty.status_code == 200
        assert empty.json() == {"policy": None}
        assert empty.headers["cache-control"] == "no-store, private"
        assert (
            client.post(
                "/v1/core-admin/review-policies",
                json={
                    "version": "admin-denied-v1",
                    "policy": _policy_payload(),
                    "idempotency_key": "admin-denied-create",
                },
            ).status_code
            == 403
        )

        _login(client, "coreadmin", "core-pass-123")
        draft = _create_static_policy(client)
        repeated = client.post(
            "/v1/core-admin/review-policies",
            json={
                "version": "policy-static-v1",
                "policy": _policy_payload(),
                "reason": "Initial static policy",
                "idempotency_key": "policy-static-create",
            },
        )
        assert repeated.status_code == 201
        assert repeated.json()["policy"]["id"] == draft["id"]

        conflict = client.post(
            "/v1/core-admin/review-policies",
            json={
                "version": "policy-static-v1",
                "policy": {**_policy_payload(), "network_profiles": {"install": "mirror-v2"}},
                "idempotency_key": "policy-static-conflict",
            },
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "review_policy_version_conflict"

        validated = client.post(
            f"/v1/core-admin/review-policies/{draft['id']}/validate",
            json={"idempotency_key": "policy-static-validate"},
        )
        assert validated.status_code == 200
        assert validated.json()["policy"]["validation_summary"] == {
            "valid": True,
            "schema_version": "1",
            "policy_sha256": draft["policy_sha256"],
            "readiness_checked": True,
            "issues": [],
        }
        assert validated.json()["diff"]["redacted"] is True

        missing_key = client.post(
            f"/v1/core-admin/review-policies/{draft['id']}/activate",
            json={"reason": "Activate policy"},
        )
        assert missing_key.status_code == 400
        assert missing_key.json()["code"] == "idempotency_key_required"
        activated = client.post(
            f"/v1/core-admin/review-policies/{draft['id']}/activate",
            json={
                "reason": "Activate static policy",
                "idempotency_key": "policy-static-activate",
            },
        )
        assert activated.status_code == 200, activated.text
        assert activated.json()["policy"]["status"] == "active"
        assert "created_by_user_id" not in activated.json()["policy"]

        listed = client.get("/v1/core-admin/review-policies?limit=10&offset=0")
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["items"]] == [draft["id"]]

        _login(client, "reviewer", "admin-pass-123")
        active = client.get("/v1/admin/review-policies/active")
        assert active.status_code == 200
        assert active.json()["policy"]["id"] == draft["id"]
        assert active.json()["policy"]["status"] == "active"
        assert client.get("/v1/core-admin/review-policies").status_code == 403


def test_policy_activation_fails_visible_without_required_external_reviewer_or_runtime() -> None:
    with _client() as client:
        _login(client, "coreadmin", "core-pass-123")
        static = _create_static_policy(client)
        unready = client.post(
            f"/v1/core-admin/review-policies/{static['id']}/validate",
            json={"idempotency_key": "validate-no-heartbeat"},
        )
        assert unready.status_code == 200
        assert {
            (item["path"], item["code"])
            for item in unready.json()["policy"]["validation_summary"]["issues"]
        } == {("tools.external_reviewer", "external_reviewer_heartbeat_missing")}

        _register_external_reviewer_heartbeat(
            client, runtime_ready=False, runtime_reason="runtime_container_missing"
        )
        active = client.post(
            f"/v1/core-admin/review-policies/{static['id']}/activate",
            json={"reason": "Activate base", "idempotency_key": "activate-base"},
        )
        assert active.status_code == 200
        runtime_draft = client.post(
            "/v1/core-admin/review-policies",
            json={
                "version": "policy-runtime-v1",
                "policy": _policy_payload(runtime=True),
                "idempotency_key": "policy-runtime-create",
            },
        ).json()["policy"]

        validation = client.post(
            f"/v1/core-admin/review-policies/{runtime_draft['id']}/validate",
            json={"idempotency_key": "policy-runtime-validate"},
        )
        assert validation.status_code == 200
        summary = validation.json()["policy"]["validation_summary"]
        assert summary["valid"] is False
        assert {(item["path"], item["code"]) for item in summary["issues"]} == {
            ("tools.runtime", "runtime_container_missing"),
            ("tools.osv_dependency", "osv_dependency_missing"),
        }

        rejected = client.post(
            f"/v1/core-admin/review-policies/{runtime_draft['id']}/activate",
            json={
                "reason": "Must not replace active policy",
                "idempotency_key": "policy-runtime-activate",
            },
        )
        assert rejected.status_code == 400
        assert rejected.json()["code"] == "review_policy_invalid"
        current = client.get("/v1/admin/review-policies/active").json()["policy"]
        assert current["id"] == static["id"]


def test_core_health_and_metrics_are_typed_bounded_and_redacted() -> None:
    with _client() as client:
        _register_external_reviewer_heartbeat(client)
        _login(client, "coreadmin", "core-pass-123")
        draft = _create_static_policy(client)
        activated = client.post(
            f"/v1/core-admin/review-policies/{draft['id']}/activate",
            json={"reason": "Health fixture", "idempotency_key": "health-activate"},
        )
        assert activated.status_code == 200
        response = client.get("/v1/core-admin/review-tools/health")

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store, private"
    payload = response.json()
    assert payload["health"]["review"]["components"]["policy"]["ready"] is True
    assert {item["kind"] for item in payload["health"]["workers"]} == {
        "artifact_worker",
        "external_reviewer",
        "runtime_runner",
    }
    assert {item["name"] for item in payload["health"]["tools"]} == {
        "policy",
        "runtime",
        "llm",
        "clamav",
        "yara",
        "dependency",
        "archive_verify",
        "static_ast_graph",
        "yara_offline",
        "osv_dependency",
        "egress_observation",
        "decision_model",
        "triage_small_llm",
        "ocr_deep_review",
        "pyright_typecheck",
    }
    assert payload["metrics"]["available"] is True
    disabled_tools = [item for item in payload["health"]["tools"] if not item["enabled"]]
    assert disabled_tools
    assert {item["freshness"] for item in disabled_tools} == {"not_applicable"}
    assert set(payload["metrics"]) == {
        "available",
        "window_started_at",
        "collected_at",
        "queue",
        "stages",
        "manual_wait",
        "routing",
        "revoke",
    }
    rendered = str(payload).lower()
    for forbidden in ("endpoint", "token", "bucket", "object_key", "worker_id", "/tmp/"):
        assert forbidden not in rendered


def test_policy_envelope_diff_lookup_is_best_effort_after_mutation() -> None:
    class FailingRepository:
        async def get_review_policy(self, policy_id: str) -> dict[str, Any] | None:
            raise RuntimeError(f"unavailable:{policy_id}")

    service = ReviewPolicyService(cast(ArtifactRepository, FailingRepository()))
    timestamp = "2026-07-17T00:00:00Z"
    policy = {
        "id": "policy-draft",
        "version": "policy-v2",
        "schema_version": "1",
        "status": "draft",
        "policy": _policy_payload(),
        "policy_sha256": "a" * 64,
        "base_policy_id": "policy-active",
        "created_by_nickname": "coreadmin",
        "created_at": timestamp,
        "updated_at": timestamp,
    }

    result = asyncio.run(_policy_envelope(service, policy))

    assert result["policy"]["id"] == "policy-draft"
    assert result["diff"]["before_sha256"] == ""
    assert result["diff"]["path_count"] > 0


def test_internal_protocol_and_migration_errors_are_private() -> None:
    with _client() as client:
        prefix = "/v1/internal/artifacts"
        for response in (
            client.get(f"{prefix}/review-requests/xrv_test/archives/{'a' * 64}"),
            client.post(f"{prefix}/review-callback", json={}),
            client.post(f"{prefix}/reviewer-heartbeat", json={}),
        ):
            assert response.status_code == 401
            assert response.headers["cache-control"] == "private, no-store"
        _login(client, "reviewer", "admin-pass-123")
        denied = client.post(
            "/v1/core-admin/artifacts/example/migrate-policy",
            json={"target_policy_id": "active", "reason": "migrate", "idempotency_key": "test"},
        )
        assert denied.status_code == 403
        assert denied.headers["cache-control"] == "private, no-store"


def test_retired_policies_are_readable_via_get_but_rejected_on_mutations() -> None:
    legacy_payload = {
        **_policy_payload(),
        "required_stages": ["static", "clamav", "llm_package"],
        "malware": {"clamav": True},
        "llm": {
            "enabled": True,
            "model": "legacy-model",
            "max_tokens": 1000,
            "max_cost_microusd": 1000,
            "input_cost_microusd_per_million_tokens": 1000,
            "output_cost_microusd_per_million_tokens": 1000,
        },
    }

    with _client() as client:
        _register_external_reviewer_heartbeat(client)
        app = client.app
        if not isinstance(app, FastAPI):
            raise TypeError("TestClient app is not FastAPI")
        repo = app.state.artifact_runtime.repository
        portal = client.portal
        if portal is None:
            raise RuntimeError("TestClient portal is unavailable")
        legacy_row = portal.call(
            repo.create_review_policy,
            {
                "version": "legacy-retired-v1",
                "schema_version": "1",
                "status": "retired",
                "is_default": True,
                "policy": legacy_payload,
                "policy_sha256": review_policy_sha256(legacy_payload),
                "validation_summary": {"valid": True},
            },
        )

        _login(client, "coreadmin", "core-pass-123")
        listed = client.get("/v1/core-admin/review-policies?limit=10&offset=0")
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["items"]] == [legacy_row["id"]]

        for name, options in (
            ("llm", legacy_payload["llm"]),
            ("category", {"enabled": True, "model": "legacy-model"}),
        ):
            rejected = client.post(
                "/v1/core-admin/review-policies",
                json={
                    "version": f"legacy-{name}",
                    "policy": {**_policy_payload(), name: options},
                    "idempotency_key": f"legacy-{name}",
                },
            )
            assert rejected.status_code == 400
            assert rejected.json()["code"] == "review_policy_invalid"

        created = client.post(
            "/v1/core-admin/review-policies",
            json={
                "version": "new-clamav-denied-v1",
                "policy": legacy_payload,
                "idempotency_key": "create-retired-denied",
            },
        )
        assert created.status_code == 400
        assert created.json()["code"] == "review_policy_invalid"

        validated = client.post(
            f"/v1/core-admin/review-policies/{legacy_row['id']}/validate",
            json={"idempotency_key": "validate-retired"},
        )
        assert validated.status_code == 200
        assert validated.json()["policy"]["validation_summary"]["valid"] is False

        for action, key in (("activate", "act-retired"), ("rollback", "rb-retired")):
            resp = client.post(
                f"/v1/core-admin/review-policies/{legacy_row['id']}/{action}",
                json={"reason": "Should fail", "idempotency_key": key},
            )
            assert resp.status_code == 400
            assert resp.json()["code"] == "review_policy_invalid"
