"""Tests for OpenAPI schema filtering, llms.txt, and native docs disabled."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.store import InMemoryMarketStore
from tests.support.accounts import fixture_password_hash

pytestmark = pytest.mark.unit


def _client_with_store() -> tuple[TestClient, InMemoryMarketStore]:
    store = InMemoryMarketStore()
    store.create_internal_admin("coreadmin", fixture_password_hash("testpass123"))
    store.create_internal_user("regularuser", fixture_password_hash("userpass123"), "user")
    dev_user = store.create_internal_user("devuser", fixture_password_hash("devpass123"), "user")
    store.upsert_oauth_identity(
        user_id=dev_user["id"],
        provider="github",
        instance_url="https://github.com",
        provider_user_id="9001",
        provider_login="devuser_gh",
    )
    store.create_internal_user("adminuser", fixture_password_hash("adminpass123"), "admin")
    app = create_app(store=store)
    return TestClient(app, follow_redirects=False), store


def _login(client: TestClient, username: str, password: str) -> dict:
    resp = client.post(
        "/v1/auth/internal/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_openapi_public_excludes_admin_and_core():
    client, _ = _client_with_store()
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    schema = resp.json()
    paths = schema.get("paths", {})
    # admin/core routes must NOT appear
    assert "/v1/admin/users" not in paths
    assert "/v1/core/users" not in paths
    assert "/v1/admin/settings" not in paths
    assert "/v1/admin/review-policies/active" not in paths
    assert "/v1/core-admin/review-policies" not in paths
    assert "/v1/artifacts/{artifact_id}/files" not in paths
    assert "/v1/artifacts/{artifact_id}/files/{file_id}/content" not in paths
    assert "/v1/plugins/{plugin_id}/view" not in paths
    # public routes MUST appear
    assert "/v1/plugins" in paths
    assert "/v1/plugins/search" in paths
    assert "/v1/site" in paths
    assert "/v1/announcements" in paths


def test_openapi_logged_in_includes_user():
    client, _ = _client_with_store()
    _login(client, "regularuser", "userpass123")
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    paths = resp.json().get("paths", {})
    # registered user routes appear
    assert "/v1/me" in paths
    assert "/v1/me/oauth-identities" in paths
    assert "/v1/me/password" in paths
    # developer & admin routes stay hidden for ordinary registered user
    assert "/v1/me/plugins" not in paths
    assert "/v1/me/github/repositories" not in paths
    assert "/v1/plugins/submissions" not in paths
    assert "/v1/artifacts/{artifact_id}" not in paths
    assert "/v1/admin/users" not in paths
    assert "/v1/core/users" not in paths


def test_openapi_developer_includes_developer_and_submission_routes():
    client, _ = _client_with_store()
    _login(client, "devuser", "devpass123")
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    paths = resp.json().get("paths", {})
    assert "/v1/me" in paths
    assert "/v1/me/plugins" in paths
    assert "/v1/me/github/repositories" in paths
    assert "/v1/plugins/submissions" in paths
    assert "/v1/artifacts/{artifact_id}" in paths
    assert "/v1/admin/users" not in paths
    assert "/v1/core/users" not in paths


def test_openapi_admin_includes_admin_routes():
    client, _ = _client_with_store()
    _login(client, "adminuser", "adminpass123")
    resp = client.get("/openapi.json")
    paths = resp.json().get("paths", {})
    assert "/v1/admin/users" in paths
    assert "/v1/admin/plugins" in paths
    assert "/v1/admin/review-policies/active" in paths
    # core-admin still hidden
    assert "/v1/core/users" not in paths
    assert "/v1/core-admin/review-policies" not in paths
    assert "/v1/core-admin/review-tools/health" not in paths


def test_artifact_report_openapi_is_typed_and_role_filtered():
    client, _ = _client_with_store()
    _login(client, "devuser", "devpass123")
    user_schema = client.get("/openapi.json").json()
    assert "/v1/artifacts/{artifact_id}" in user_schema["paths"]
    assert "/v1/artifacts/{artifact_id}/files" in user_schema["paths"]
    assert "/v1/artifacts/{artifact_id}/files/{file_id}/content" in user_schema["paths"]
    assert "/v1/artifacts/{artifact_id}/diff" in user_schema["paths"]
    assert "/v1/artifacts/{artifact_id}/diff/{diff_id}" in user_schema["paths"]
    assert "/v1/artifacts/{artifact_id}/comments" in user_schema["paths"]
    assert "/v1/artifacts/{artifact_id}/history" in user_schema["paths"]
    assert "/v1/artifacts/{artifact_id}/comments/{thread_id}/replies" in user_schema["paths"]
    assert (
        "/v1/artifacts/{artifact_id}/comments/{thread_id}/author-addressed" in user_schema["paths"]
    )
    assert "/v1/admin/artifacts/{artifact_id}/comments" not in user_schema["paths"]
    assert "/v1/admin/artifacts/{artifact_id}/request-changes" not in user_schema["paths"]
    assert (
        "/v1/admin/artifacts/{artifact_id}/findings/{finding_id}/stable-risk"
        not in user_schema["paths"]
    )
    detail_response = user_schema["paths"]["/v1/artifacts/{artifact_id}"]["get"]["responses"][
        "200"
    ]["content"]["application/json"]["schema"]
    assert detail_response["$ref"].endswith("/ArtifactDetailResponse")
    history_response = user_schema["paths"]["/v1/artifacts/{artifact_id}/history"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]
    assert history_response["$ref"].endswith("/ReviewHistoryResponse")

    _login(client, "adminuser", "adminpass123")
    admin_schema = client.get("/openapi.json").json()
    request_changes = admin_schema["paths"]["/v1/admin/artifacts/{artifact_id}/request-changes"][
        "post"
    ]
    response_schema = request_changes["responses"]["200"]["content"]["application/json"]["schema"]
    assert response_schema["$ref"].endswith("/ArtifactEnvelope")
    assert "/v1/admin/artifacts/{artifact_id}/comments" in admin_schema["paths"]
    stable_risk = admin_schema["paths"][
        "/v1/admin/artifacts/{artifact_id}/findings/{finding_id}/stable-risk"
    ]["post"]
    stable_response = stable_risk["responses"]["200"]["content"]["application/json"]["schema"]
    assert stable_response["$ref"].endswith("/StableRiskResponse")
    for action in ("edit", "resolve", "reopen"):
        assert (
            f"/v1/admin/artifacts/{{artifact_id}}/comments/{{thread_id}}/{action}"
            in admin_schema["paths"]
        )

    schemas = admin_schema["components"]["schemas"]
    run_fields = set(schemas["PublicReviewRun"]["properties"])
    finding_fields = set(schemas["PublicReviewFinding"]["properties"])
    decision_fields = set(schemas["PublicReviewDecision"]["properties"])
    assert {"coverage", "tool_name", "tool_version", "model", "advisory", "label"} <= run_fields
    assert {"source", "deterministic", "advisory", "label"} <= finding_fields
    assert {"policy_version_id", "input_run_ids", "coverage_sha256"} <= decision_fields
    assert {"raw_result", "raw_result_key", "worker_id"}.isdisjoint(run_fields)
    assert "correlation" not in finding_fields
    assert "metadata" in finding_fields
    meta_prop = schemas["PublicReviewFinding"]["properties"]["metadata"]
    meta_ref = meta_prop.get("$ref") or meta_prop["allOf"][0]["$ref"]
    meta_schema = schemas[meta_ref.rsplit("/", 1)[-1]]
    assert set(meta_schema["properties"]) == {
        "check_id",
        "origin",
        "framework_baseline",
        "advisory_side_check",
    }
    assert "idempotency_key" not in decision_fields

    file_fields = set(schemas["PublicArtifactFile"]["properties"])
    diff_fields = set(schemas["PublicArtifactDiff"]["properties"])
    diff_stats_fields = set(schemas["PublicArtifactDiffStats"]["properties"])
    assert {"id", "path", "sha256", "is_text", "graph_status"} <= file_fields
    assert {"id", "path", "change_type", "has_hunks", "stats"} <= diff_fields
    assert {"content_key", "hunks_key", "quarantine_key"}.isdisjoint(file_fields)
    assert {"content_key", "hunks_key", "quarantine_key"}.isdisjoint(diff_fields)
    assert {"hunks_sha256", "hunks_size_bytes", "hunks_key"}.isdisjoint(diff_stats_fields)

    comment_fields = set(schemas["PublicReviewComment"]["properties"])
    comment_event_fields = set(schemas["PublicReviewCommentEvent"]["properties"])
    assert {
        "file_id",
        "file_path",
        "file_sha256",
        "side",
        "line_start",
        "line_end",
        "events",
        "version",
    } <= comment_fields
    assert {"actor_nickname", "actor_role", "expected_version"} <= comment_event_fields
    assert {"reviewer_user_id", "idempotency_key", "content_key"}.isdisjoint(comment_fields)
    assert {"actor_user_id", "idempotency_key", "metadata"}.isdisjoint(comment_event_fields)
    github_fields = set(schemas["GithubArtifactSubmission"]["properties"])
    assert "supersedes_artifact_id" in github_fields
    history_fields = set(schemas["PublicReviewHistoryEvent"]["properties"])
    stable_fields = set(schemas["StableRiskEvidenceResponse"]["properties"])
    assert {"occurred_at", "source", "actor_role", "idempotency_key", "payload"} <= history_fields
    assert {"kind", "deterministic", "stable_artifact_id", "finding_id"} <= stable_fields
    assert {"raw_result", "raw_result_key", "content_key", "published_key"}.isdisjoint(
        history_fields
    )


def test_openapi_core_admin_sees_all():
    client, _ = _client_with_store()
    _login(client, "coreadmin", "testpass123")
    resp = client.get("/openapi.json")
    paths = resp.json().get("paths", {})
    assert "/v1/admin/settings" in paths
    assert "/v1/core/users" in paths
    assert "/v1/setup" in paths
    assert "/v1/admin/review-policies/active" in paths
    assert "/v1/core-admin/review-policies" in paths
    assert "/v1/core-admin/review-policies/{policy_id}/validate" in paths
    assert "/v1/core-admin/review-policies/{policy_id}/activate" in paths
    assert "/v1/core-admin/review-policies/{policy_id}/retire" in paths
    assert "/v1/core-admin/review-policies/{policy_id}/rollback" in paths
    assert "/v1/core-admin/review-tools/health" in paths
    schemas = resp.json()["components"]["schemas"]
    policy_fields = set(schemas["PublicReviewPolicy"]["properties"])
    worker_fields = set(schemas["ReviewWorkerHealth"]["properties"])
    tool_fields = set(schemas["ReviewToolHealth"]["properties"])
    metrics_fields = set(schemas["ReviewOperationsMetrics"]["properties"])
    assert {"policy", "policy_sha256", "validation_summary", "status"} <= policy_fields
    assert {"created_by_user_id", "events", "request_id"}.isdisjoint(policy_fields)
    assert {"kind", "live_instances", "stale_instances", "capacity"} <= worker_fields
    assert {"worker_id", "endpoint", "host"}.isdisjoint(worker_fields)
    assert {"name", "ready", "freshness", "version"} <= tool_fields
    assert {"endpoint", "token", "path", "object_key"}.isdisjoint(tool_fields)
    assert metrics_fields == {
        "available",
        "window_started_at",
        "collected_at",
        "queue",
        "stages",
        "manual_wait",
        "routing",
        "revoke",
    }


def test_openapi_filter_removes_disallowed_methods_on_shared_path():
    from app.openapi_filter import filter_openapi_by_role

    schema = {
        "paths": {
            "/mixed": {
                "get": {"tags": ["admin"]},
                "post": {"tags": ["core-admin"]},
            }
        },
        "tags": [],
    }

    filtered = filter_openapi_by_role(schema, "admin")

    assert set(filtered["paths"]["/mixed"]) == {"get"}


def test_openapi_tags_present_on_operations():
    client, _ = _client_with_store()
    resp = client.get("/openapi.json")
    schema = resp.json()
    for _path, item in schema.get("paths", {}).items():
        for method, op in item.items():
            if method in ("get", "post", "put", "patch", "delete") and isinstance(op, dict):
                assert op.get("tags"), f"{method.upper()} {_path} has no tags"


def test_openapi_summary_present_on_operations():
    client, _ = _client_with_store()
    resp = client.get("/openapi.json")
    schema = resp.json()
    for _path, item in schema.get("paths", {}).items():
        for method, op in item.items():
            if method in ("get", "post", "put", "patch", "delete") and isinstance(op, dict):
                assert op.get("summary"), f"{method.upper()} {_path} has no summary"


def test_docs_disabled_returns_404():
    client, _ = _client_with_store()
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404


def test_llms_txt_public_excludes_personal():
    client, _ = _client_with_store()
    resp = client.get("/llms.txt")
    assert resp.status_code == 200
    content = resp.text
    assert "GET /v1/plugins" in content
    assert "/v1/me/plugins" not in content
    assert "/v1/admin/" not in content


def test_llms_txt_logged_in_includes_personal():
    client, _ = _client_with_store()
    _login(client, "regularuser", "userpass123")
    resp = client.get("/llms.txt")
    content = resp.text
    assert "GET /v1/me" in content
    assert "GET /v1/me/oauth-identities" in content
    assert "GET /v1/me/plugins" not in content
    assert "/v1/admin/" not in content


def test_llms_txt_developer_includes_developer_section():
    client, _ = _client_with_store()
    _login(client, "devuser", "devpass123")
    resp = client.get("/llms.txt")
    content = resp.text
    assert "GET /v1/me/plugins" in content
    assert "POST /v1/plugins/submissions" in content
    assert "/v1/admin/" not in content


def test_llms_txt_admin_includes_admin_section():
    client, _ = _client_with_store()
    _login(client, "adminuser", "adminpass123")
    resp = client.get("/llms.txt")
    content = resp.text
    assert "GET /v1/admin/plugins" in content
    assert "/v1/core/" not in content
    assert "/v1/core-admin/" not in content


def _collect_all_component_refs(node: object, refs: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/"):
            refs.add(ref)
        for value in node.values():
            _collect_all_component_refs(value, refs)
    elif isinstance(node, list):
        for item in node:
            _collect_all_component_refs(item, refs)


def test_openapi_non_core_roles_exclude_setup_and_settings_schemas():
    sensitive_schemas = {
        "SetupConfig",
        "PostgresSetupConfig",
        "RedisSetupConfig",
        "AdminSetupConfig",
        "AuthSetupConfig",
        "SiteSetupConfig",
        "MarketSetupConfig",
        "GithubSetupConfig",
        "OAuthProviderSetupConfig",
        "SmtpSetupConfig",
        "EmailSetupConfig",
        "CloudflareEmailSetupConfig",
        "SystemSettingsPayload",
        "TestEmailPayload",
    }

    for account in (
        None,
        ("regularuser", "userpass123"),
        ("devuser", "devpass123"),
        ("adminuser", "adminpass123"),
    ):
        client, _ = _client_with_store()
        if account is not None:
            _login(client, *account)
        schema = client.get("/openapi.json").json()
        schema_names = set(schema.get("components", {}).get("schemas", {}))
        assert sensitive_schemas.isdisjoint(schema_names), (
            f"Unexpected setup schemas leaked for {account}: {sensitive_schemas & schema_names}"
        )
        if account in (None, ("regularuser", "userpass123")):
            assert "PluginGithubRefreshPayload" not in schema_names
        else:
            assert "PluginGithubRefreshPayload" in schema_names

    core_client, _ = _client_with_store()
    _login(core_client, "coreadmin", "testpass123")
    core_schema_names = set(
        core_client.get("/openapi.json").json().get("components", {}).get("schemas", {})
    )
    assert sensitive_schemas <= core_schema_names


def test_openapi_excludes_debug_login_for_every_role():
    for account in (
        None,
        ("regularuser", "userpass123"),
        ("devuser", "devpass123"),
        ("adminuser", "adminpass123"),
        ("coreadmin", "testpass123"),
    ):
        client, _ = _client_with_store()
        if account is not None:
            _login(client, *account)
        paths = client.get("/openapi.json").json().get("paths", {})
        assert "/v1/auth/debug-login" not in paths


def test_openapi_components_are_self_contained_and_reachable_for_every_role():
    for account in (
        None,
        ("regularuser", "userpass123"),
        ("devuser", "devpass123"),
        ("adminuser", "adminpass123"),
        ("coreadmin", "testpass123"),
    ):
        client, _ = _client_with_store()
        if account is not None:
            _login(client, *account)
        doc = client.get("/openapi.json").json()
        paths = doc["paths"]
        core_admin = account is not None and account[0] == "coreadmin"
        assert ("/v1/core-admin/artifacts/{artifact_id}/migrate-policy" in paths) == core_admin
        assert not any(path.startswith("/v1/internal/artifacts/") for path in paths)
        components = doc.get("components", {})
        assert ("ArtifactPolicyMigratePayload" in components["schemas"]) == core_admin
        all_refs: set[str] = set()
        _collect_all_component_refs(doc.get("paths", {}), all_refs)
        _collect_all_component_refs(components, all_refs)
        for ref in all_refs:
            parts = ref.split("/")
            assert len(parts) >= 4 and parts[0] == "#" and parts[1] == "components"
            section, name = parts[2], parts[3].replace("~1", "/").replace("~0", "~")
            assert name in components.get(section, {}), f"Dangling ref {ref} for {account}"

        path_refs: set[str] = set()
        _collect_all_component_refs(doc.get("paths", {}), path_refs)
        seen: set[tuple[str, str]] = set()
        pending = {
            (r.split("/")[2], r.split("/")[3].replace("~1", "/").replace("~0", "~"))
            for r in path_refs
        }
        while pending:
            section, name = pending.pop()
            if (section, name) in seen:
                continue
            seen.add((section, name))
            nested: set[str] = set()
            _collect_all_component_refs(components[section][name], nested)
            for ref in nested:
                parts = ref.split("/")
                pending.add((parts[2], parts[3].replace("~1", "/").replace("~0", "~")))

        kept_schemas = set(components.get("schemas", {}))
        reachable_schemas = {name for section, name in seen if section == "schemas"}
        assert kept_schemas == reachable_schemas


def test_openapi_filter_prunes_transitive_and_discriminator_refs_without_mutating_source():
    from copy import deepcopy

    from app.openapi_filter import filter_openapi_by_role

    source = {
        "paths": {
            "/public": {
                "get": {
                    "tags": ["plugins"],
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/PublicEnvelope"}
                                }
                            }
                        }
                    },
                }
            },
            "/secret": {
                "post": {
                    "tags": ["core-admin"],
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/SetupConfig"}
                            }
                        }
                    },
                }
            },
        },
        "tags": [{"name": "plugins"}, {"name": "core-admin"}],
        "components": {
            "securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer"}},
            "schemas": {
                "PublicEnvelope": {
                    "type": "object",
                    "properties": {"item": {"$ref": "#/components/schemas/PublicItem"}},
                    "discriminator": {
                        "propertyName": "kind",
                        "mapping": {
                            "a": "#/components/schemas/VariantA",
                            "b": "VariantB",
                        },
                    },
                },
                "PublicItem": {"type": "object"},
                "VariantA": {"type": "object"},
                "VariantB": {"type": "object"},
                "SetupConfig": {
                    "type": "object",
                    "properties": {"db": {"$ref": "#/components/schemas/PostgresSetupConfig"}},
                },
                "PostgresSetupConfig": {"type": "object"},
            },
        },
    }
    snapshot = deepcopy(source)

    filtered = filter_openapi_by_role(source, "public")

    assert source == snapshot
    assert set(filtered["components"]["schemas"]) == {
        "PublicEnvelope",
        "PublicItem",
        "VariantA",
        "VariantB",
    }
    assert filtered["components"]["securitySchemes"] == source["components"]["securitySchemes"]

    empty_filtered = filter_openapi_by_role(
        {
            "paths": {
                "/only-core": {
                    "parameters": [{"$ref": "#/components/parameters/AdminTraceId"}],
                    "get": {"tags": ["core-admin"]},
                }
            },
            "tags": [],
            "components": {
                "parameters": {
                    "AdminTraceId": {
                        "name": "X-Admin-Trace",
                        "in": "header",
                        "schema": {"$ref": "#/components/schemas/AdminTraceSchema"},
                    }
                },
                "schemas": {
                    "SetupConfig": {"type": "object"},
                    "AdminTraceSchema": {"type": "string"},
                },
            },
        },
        "public",
    )
    assert empty_filtered["paths"] == {}
    assert "components" not in empty_filtered

    kept_meta_filtered = filter_openapi_by_role(
        {
            "paths": {
                "/visible": {
                    "parameters": [{"$ref": "#/components/parameters/PublicLocale"}],
                    "get": {"tags": ["plugins"]},
                    "delete": {"tags": ["core-admin"]},
                }
            },
            "tags": [],
            "components": {
                "parameters": {
                    "PublicLocale": {
                        "name": "locale",
                        "in": "query",
                        "schema": {"$ref": "#/components/schemas/LocaleSchema"},
                    }
                },
                "schemas": {
                    "LocaleSchema": {"type": "string"},
                    "UnusedSecretSchema": {"type": "object"},
                },
            },
        },
        "public",
    )
    assert set(kept_meta_filtered["paths"]["/visible"]) == {"parameters", "get"}
    assert set(kept_meta_filtered["components"]["parameters"]) == {"PublicLocale"}
    assert set(kept_meta_filtered["components"]["schemas"]) == {"LocaleSchema"}
