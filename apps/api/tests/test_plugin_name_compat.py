from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import main
from app.artifacts.archive import ArchivePrechecker, PrecheckError
from app.artifacts.external_review_contract import ReviewRequest
from app.artifacts.notifications import ArtifactNotificationDispatcher
from app.artifacts.review_source import ReviewSource
from app.cdn import CdnSubscriptions, process_cdn_reviews
from app.config import load_settings
from app.plugin_name import is_valid_plugin_name
from app.store import InMemoryMarketStore
from tests.github_access_helpers import install_github_access_double
from test_artifact_pipeline import _MemoryRedis, _activate_compatible_policy, byte_stream

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]


def make_zip(name: str, repo: str = "https://github.com/alice/astrbot_plugin_ScoreEcho") -> bytes:
    metadata = "\n".join(
        [
            f"name: {name}",
            "display_name: ScoreEcho",
            "desc: Legacy mixed case plugin",
            "version: 4.0.0",
            "author: Alice",
            f"repo: {repo}",
            "",
        ]
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("metadata.yaml", metadata)
        archive.writestr("main.py", "print('ok')\n")
        archive.writestr("README.md", "# ScoreEcho\n")
    return buffer.getvalue()


@pytest.mark.parametrize(
    "name",
    [
        "astrbot_plugin_ScoreEcho",
        "astrbot_plugin_GraphMemory",
        "astrbot_plugin_getBilibili",
        "AstrBot_Plugin_AstrNa",
        "astrbot_plugin_foo_bar2",
        "astrbot_plugin_" + "A" * 96,
    ],
)
def test_shared_rule_accepts_legacy_case_names(name: str) -> None:
    assert is_valid_plugin_name(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "schedule_assistant",
        "flandora",
        "astrbot_plugin_",
        "astrbot_plugin__leading",
        "astrbot_plugin_foo-bar",
        "astrbot_plugin_bad name",
        "astrbot_plugin_Kelvin",
        "astrbot_plugin_" + "a" * 97,
        "astrbot_plugin_demo\n",
    ],
)
def test_shared_rule_rejects_invalid_names(name: str) -> None:
    assert is_valid_plugin_name(name) is False


def test_precheck_accepts_mixed_case_and_preserves_original_name(tmp_path: Path) -> None:
    cfg = load_settings(
        {
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
            "DATABASE_URL": "postgresql://example.invalid/market",
        }
    )
    checker = ArchivePrechecker(cfg.artifacts)
    path = tmp_path / "scoreecho.zip"
    path.write_bytes(make_zip("astrbot_plugin_ScoreEcho"))

    result = checker.inspect(
        path, expected_repo="https://github.com/alice/astrbot_plugin_ScoreEcho"
    )
    assert result.metadata["name"] == "astrbot_plugin_ScoreEcho"
    assert result.version == "4.0.0"

    for invalid in ("schedule_assistant", "astrbot_plugin_score-echo"):
        bad = tmp_path / f"{invalid}.zip"
        bad.write_bytes(make_zip(invalid))
        with pytest.raises(PrecheckError) as excinfo:
            checker.inspect(bad, expected_repo="https://github.com/alice/astrbot_plugin_ScoreEcho")
        assert excinfo.value.code == "plugin_name_invalid"
        assert "小写命名" not in str(excinfo.value)


def test_external_review_accepts_a_case_only_difference() -> None:
    sample = json.loads(
        (REPO_ROOT / "docs/contracts/external-review/v1.2/examples/review-request.json").read_text(
            encoding="utf-8"
        )
    )
    sample["plugin_id"] = "astrbot_plugin_ScoreEcho"
    sample["metadata"]["name"] = "astrbot_plugin_scoreecho"
    request = ReviewRequest.model_validate(sample)
    assert request.plugin_id == "astrbot_plugin_ScoreEcho"
    assert request.metadata.name == "astrbot_plugin_scoreecho"

    sample["plugin_id"] = "astrbot_plugin_score-echo"
    sample["metadata"]["name"] = "astrbot_plugin_score-echo"
    with pytest.raises(ValidationError):
        ReviewRequest.model_validate(sample)


@pytest.fixture
def market(tmp_path, monkeypatch):
    cfg = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "artifacts"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "DATABASE_URL": "postgresql://unused/market",
            "REDIS_URL": "redis://unused/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "PLUGIN_AUTO_APPROVE_ENABLED": "false",
            "EMAIL_PROVIDER": "disabled",
            "WEB_URL": "https://plugins.example.test",
        }
    )
    store = InMemoryMarketStore()
    app = main.create_app(cfg, store)
    install_github_access_double(app)

    async def metadata(repo, *args, **kwargs):
        return {
            "version": "4.0.0",
            "name": repo.rstrip("/").rsplit("/", 1)[-1],
            "_review_source": ReviewSource(
                repo,
                "default_branch",
                "main",
                "a" * 40,
                repo_external_id="repo-fixture",
            ),
        }

    monkeypatch.setattr(main, "fetch_plugin_github_metadata", AsyncMock(side_effect=metadata))
    with TestClient(app) as client:
        yield client, app, store


def submit_cdn(client: TestClient, name: str, repo: str):
    return client.post(
        "/v1/plugins/submissions",
        headers={"x-dev-github-login": "alice"},
        json={
            "name": name,
            "display_name": "ScoreEcho",
            "repo": repo,
            "desc": "ScoreEcho plugin",
            "author": "Alice",
            "cdn_enabled": True,
        },
    )


async def run_cdn_once(app, store, plugin_id: str, archive_bytes: bytes):
    plugin = store.get_plugin(plugin_id)
    assert plugin is not None
    subscription = await CdnSubscriptions(store).get(plugin["id"])
    assert subscription is not None
    proof = subscription["authorization"]
    loader = AsyncMock(
        return_value={
            "id": proof["id"],
            "owner": {"id": proof["owner_id"]},
            "full_name": plugin["repo"].split("github.com/", 1)[-1],
            "private": False,
            "archived": False,
            "default_branch": "main",
        }
    )
    app.state.artifact_runtime.service.github.stream_archive = Mock(
        side_effect=lambda _: byte_stream(archive_bytes)
    )
    return await process_cdn_reviews(app, repository_loader=loader, limit=5)


def test_submission_patch_and_registration_share_case_rule(market) -> None:
    client, _app, store = market

    created = submit_cdn(
        client,
        "astrbot_plugin_ScoreEcho",
        "https://github.com/alice/astrbot_plugin_ScoreEcho",
    )
    assert created.status_code == 201, created.text
    plugin_id = created.json()["id"]
    stored_plugin = store.get_plugin(plugin_id)
    assert stored_plugin is not None
    assert stored_plugin["name"] == "astrbot_plugin_ScoreEcho"

    dash_submit = submit_cdn(
        client,
        "astrbot_plugin_score-echo2",
        "https://github.com/alice/astrbot_plugin_score-echo2",
    )
    assert dash_submit.status_code == 400

    patched = client.patch(
        f"/v1/plugins/{plugin_id}",
        headers={"x-dev-github-login": "alice"},
        json={"name": "astrbot_plugin_ScoreEchoLegacy"},
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "astrbot_plugin_ScoreEchoLegacy"

    dash_patch = client.patch(
        f"/v1/plugins/{plugin_id}",
        headers={"x-dev-github-login": "alice"},
        json={"name": "astrbot_plugin_dash-name"},
    )
    assert dash_patch.status_code == 400

    registration = {
        "name": "astrbot_plugin_ScoreEchoReg",
        "display_name": "Reg",
        "desc": "Registration check",
        "author": "Alice",
        "repo": "https://github.com/alice/astrbot_plugin_ScoreEchoReg",
        "category": "other",
    }
    reg = client.post(
        "/v1/plugins/registrations", headers={"x-dev-github-login": "alice"}, json=registration
    )
    assert reg.status_code == 200, reg.text
    assert reg.json()["plugin"]["name"] == "astrbot_plugin_ScoreEchoReg"

    repeat = client.post(
        "/v1/plugins/registrations",
        headers={"x-dev-github-login": "alice"},
        json={**registration, "name": "astrbot_plugin_scoreechoreg"},
    )
    assert repeat.status_code == 200
    assert repeat.json()["plugin"]["name"] == "astrbot_plugin_ScoreEchoReg"

    bad_reg = client.post(
        "/v1/plugins/registrations",
        headers={"x-dev-github-login": "alice"},
        json={**registration, "name": "astrbot_plugin_reg-bad", "author": "AliceReg"},
    )
    assert bad_reg.status_code == 400
    detail = bad_reg.json()
    assert detail["code"] == "plugin_name_invalid"
    assert "小写命名" not in detail["message"]


def test_mixed_case_cdn_precheck_creates_artifact_without_blocking(market) -> None:
    client, app, store = market
    repository = app.state.artifact_runtime.repository
    asyncio.run(_activate_compatible_policy(repository))
    app.state.artifact_runtime.job_runner.configure_advanced_review(True)
    repo = "https://github.com/alice/astrbot_plugin_ScoreEcho"
    created = submit_cdn(client, "astrbot_plugin_ScoreEcho", repo)
    assert created.status_code == 201, created.text
    plugin_id = created.json()["id"]

    archive = make_zip("astrbot_plugin_ScoreEcho", repo)
    count = asyncio.run(run_cdn_once(app, store, plugin_id, archive))
    assert count == 1
    row = asyncio.run(CdnSubscriptions(store).get(plugin_id))
    assert row is not None
    assert row["state"] == "submitted", row["last_error_code"]
    artifact_id = row["artifact_id"]
    assert artifact_id in repository.artifacts

    runner = app.state.artifact_runtime.job_runner
    runner.redis_client = _MemoryRedis()
    assert asyncio.run(runner.run_once(limit=1)) == 1
    runs = asyncio.run(repository.list_review_runs(artifact_id))
    precheck_runs = [run for run in runs if run["type"] == "precheck"]
    assert precheck_runs and precheck_runs[0]["status"] == "succeeded", runs
    assert precheck_runs[0]["raw_result"]["metadata"]["name"] == "astrbot_plugin_ScoreEcho"


def test_cdn_blocked_notifies_author_and_exposes_error_code(market, monkeypatch) -> None:
    client, app, store = market
    repo = "https://github.com/alice/astrbot_plugin_demo"
    created = submit_cdn(client, "astrbot_plugin_demo", repo)
    assert created.status_code == 201, created.text
    plugin_id = created.json()["id"]
    owner_id = created.json()["owner_user_id"]
    store.update_user_profile(
        owner_id,
        {"notification_email": "owner@example.com", "email_notify_plugin_review": True},
    )

    archive = make_zip("schedule_assistant", repo)
    count = asyncio.run(run_cdn_once(app, store, plugin_id, archive))
    assert count == 1
    row = asyncio.run(CdnSubscriptions(store).get(plugin_id))
    assert row is not None
    assert row["state"] == "blocked" and row["last_error_code"] == "plugin_name_invalid"
    repository = app.state.artifact_runtime.repository
    assert repository.artifacts == {}

    outbox = [
        event for event in repository.outbox.values() if event["event_type"] == "cdn_review_blocked"
    ]
    assert len(outbox) == 1
    assert outbox[0]["recipient_user_id"] == owner_id

    sent_emails: list[dict[str, str]] = []

    async def fake_send(_settings, **kwargs):
        sent_emails.append(kwargs)

    monkeypatch.setattr("app.artifacts.notifications.send_artifact_status_email", fake_send)
    settings = app.state.settings.with_updates(
        email_provider="smtp", smtp_host="smtp.example.test", smtp_from="market@example.test"
    )
    dispatcher = ArtifactNotificationDispatcher(
        repository=repository,
        store=store,
        settings=settings,
        worker_id="test-worker",
        lease_seconds=60,
    )
    assert asyncio.run(dispatcher.run_once()) == 1
    assert len(sent_emails) == 1
    assert sent_emails[0]["receiver"] == "owner@example.com"
    assert "插件名称不符合规范" in sent_emails[0]["content"]
    assert "https://plugins.example.test/author/alice" in sent_emails[0]["content"]

    notices = store.list_notifications(owner_id, limit=10)
    assert len(notices) == 1
    assert "插件名称不符合规范" in notices[0]["body"]
    assert "astrbot_plugin_demo" in notices[0]["body"]
    assert "4.0.0" in notices[0]["body"]
    assert notices[0]["metadata"]["action_path"] == "/author/alice"
    assert notices[0]["metadata"]["action_label"] == "我的插件"

    # Re-enqueueing the same blocked outcome must dedupe and never re-email.
    asyncio.run(repository.enqueue_outbox(outbox[0]))
    assert asyncio.run(dispatcher.run_once()) == 0
    assert len(sent_emails) == 1

    mine = client.get("/v1/me/plugins", headers={"x-dev-github-login": "alice"})
    assert mine.status_code == 200
    mine_item = next(item for item in mine.json()["items"] if item["id"] == plugin_id)
    assert mine_item["cdn_state"] == "blocked"
    assert mine_item["last_error_code"] == "plugin_name_invalid"

    store.update_plugin_status(plugin_id, "listed", None)
    public_list = client.get("/v1/plugins")
    assert public_list.status_code == 200
    assert "astrbot_plugin_demo" in public_list.text
    assert "last_error_code" not in public_list.text and "cdn_state" not in public_list.text
    public_detail = client.get(f"/v1/plugins/{plugin_id}")
    assert public_detail.status_code == 200, public_detail.text
    assert "last_error_code" not in public_detail.text and "cdn_state" not in public_detail.text


def test_transient_cdn_error_does_not_send_blocked_notification(market) -> None:
    client, app, store = market
    repo = "https://github.com/alice/astrbot_plugin_demo"
    created = submit_cdn(client, "astrbot_plugin_demo", repo)
    assert created.status_code == 201, created.text
    plugin_id = created.json()["id"]
    service = app.state.artifact_runtime.service
    service.submit_review_source = AsyncMock(side_effect=RuntimeError("temporary timeout"))
    assert asyncio.run(run_cdn_once(app, store, plugin_id, b"")) == 1
    row = asyncio.run(CdnSubscriptions(store).get(plugin_id))
    assert row is not None
    assert row["state"] == "error"
    repository = app.state.artifact_runtime.repository
    assert not [e for e in repository.outbox.values() if e["event_type"] == "cdn_review_blocked"]
