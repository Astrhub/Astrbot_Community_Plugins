from __future__ import annotations

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.artifacts.models import ArtifactStateError
from app.artifacts.repository import PgArtifactRepository
from app.config import load_settings
from app.main import create_app
from app.schema_migrations import apply_schema_migrations
from app.store import SCHEMA_SQL, InMemoryMarketStore
from test_advanced_artifact_postgres import (
    PooledRepositoryStore,
    _configure_json_codec,
    database_url,
)


def _settings(tmp_path: Path) -> Any:
    return load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "missing.env"),
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "artifacts"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "WEB_URL": "https://plugins.example.test",
            "ARTIFACT_SUBMISSION_RPM": "0",
            "DATABASE_URL": "postgresql://example.invalid/market",
            "REDIS_URL": "redis://example.invalid/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
        }
    )


async def _start_pg(
    url: str, app: FastAPI
) -> tuple[asyncpg.Connection, asyncpg.Pool, str, PgArtifactRepository]:
    control = await asyncpg.connect(url)
    schema = f"owner_admin_{uuid.uuid4().hex}"
    pool: asyncpg.Pool | None = None
    try:
        await control.execute(f'CREATE SCHEMA "{schema}"')
        await control.execute(f'SET search_path TO "{schema}"')
        await _configure_json_codec(control)
        await control.execute(SCHEMA_SQL)
        await apply_schema_migrations(control)
        pool = await asyncpg.create_pool(
            url,
            min_size=2,
            max_size=8,
            server_settings={"search_path": schema},
            init=_configure_json_codec,
        )
    except Exception:
        if pool is not None:
            await pool.close()
        await control.close()
        cleanup = await asyncpg.connect(url)
        try:
            await cleanup.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await cleanup.close()
        raise
    repo = PgArtifactRepository(PooledRepositoryStore(pool))
    runtime = app.state.artifact_runtime
    runtime.repository = repo
    runtime.service.repository = repo
    return control, pool, schema, repo


async def _stop_pg(control: asyncpg.Connection, pool: asyncpg.Pool, schema: str) -> None:
    await pool.close()
    await control.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    await control.close()


class _Harness:
    def __init__(
        self,
        kind: str,
        client: TestClient,
        store: InMemoryMarketStore,
        repo: Any,
        pg: tuple[asyncpg.Connection, asyncpg.Pool, str] | None,
    ) -> None:
        self.kind = kind
        self.client = client
        self.portal = client.portal
        self.store = store
        self.repo = repo
        self.pg = pg
        self.pool = pg[1] if pg is not None else None
        self.seq = 0

    def call(self, func: Any, /, *args: Any, **kwargs: Any) -> Any:
        async def _run() -> Any:
            return await func(*args, **kwargs)

        return self.portal.call(_run)

    def review_twice(self, aid: str, kwargs: dict[str, Any]) -> tuple[Any, Any]:
        async def _gather() -> tuple[Any, Any]:
            return await asyncio.gather(
                self.repo.review_action(aid, **kwargs),
                self.repo.review_action(aid, **kwargs),
            )

        return self.portal.call(_gather)

    def headers(self, user: dict[str, Any]) -> dict[str, str]:
        return {"x-dev-github-login": str(user["github_login"])}

    def add_user(self, login: str, role: str = "user") -> dict[str, Any]:
        self.seq += 1
        github_id = str(910000 + self.seq)
        user = self.store.upsert_github_user({"id": github_id, "login": login, "name": login})
        if role != "user":
            user = self.store.update_user_role(user["id"], role)
        if self.pool is not None:
            self.call(
                self.pool.execute,
                "INSERT INTO market_users "
                "(id, github_id, github_login, github_name, role) "
                "VALUES ($1,$2,$3,$4,$5)",
                user["id"],
                github_id,
                login,
                login,
                user["role"],
            )
        return user

    def set_role(self, user: dict[str, Any], role: str) -> dict[str, Any]:
        updated = self.store.update_user_role(user["id"], role)
        assert updated is not None
        if self.pool is not None:
            self.call(
                self.pool.execute,
                "UPDATE market_users SET role=$2 WHERE id=$1",
                updated["id"],
                role,
            )
        return updated

    def add_plugin(self, owner: dict[str, Any], name: str) -> dict[str, Any]:
        login = owner["github_login"]
        plugin = self.store.submit_plugin(
            owner,
            {
                "name": name,
                "display_name": name,
                "desc": "Owner admin approval fixture",
                "author": login,
                "repo": f"https://github.com/{login}/{name}",
                "tags": [],
            },
        )
        plugin = self.store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.0.0"})
        if self.pool is not None:
            self.call(
                self.pool.execute,
                "INSERT INTO market_plugins "
                "(id, name, display_name, desc_text, author, repo, "
                "owner_user_id, owner_github_login, status, repo_version) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'pending',$9)",
                plugin["id"],
                plugin["name"],
                plugin["display_name"],
                "Owner admin approval fixture",
                login,
                plugin["repo"],
                owner["id"],
                login,
                "v1.0.0",
            )
        return plugin

    def add_grant(
        self, owner: dict[str, Any], grantee: dict[str, Any], plugin: dict[str, Any]
    ) -> None:
        if self.pool is None:
            grant = self.store.create_plugin_management_grant(
                owner["id"], grantee["id"], "selected", [plugin["id"]]
            )
            self.store.accept_plugin_management_grant(grant["id"], grantee["id"])
            return
        grant_id = f"grant_{uuid.uuid4().hex[:12]}"
        self.call(
            self.pool.execute,
            "INSERT INTO plugin_management_grants "
            "(id, owner_user_id, grantee_user_id, scope, status, note, expires_at, accepted_at) "
            "VALUES ($1,$2,$3,'selected','active','',now() + interval '30 days',now())",
            grant_id,
            owner["id"],
            grantee["id"],
        )
        self.call(
            self.pool.execute,
            "INSERT INTO plugin_management_grant_plugins (grant_id, plugin_id) VALUES ($1,$2)",
            grant_id,
            plugin["id"],
        )

    def add_pending(
        self, plugin: dict[str, Any], owner: dict[str, Any], version: str = "v1.0.0"
    ) -> dict[str, Any]:
        archive_sha256 = uuid.uuid4().hex * 2
        payload = {
            "plugin_id": plugin["id"],
            "version": version,
            "normalized_version": version.removeprefix("v"),
            "source_type": "upload",
            "source_repo": plugin["repo"],
            "source_ref": version,
            "archive_sha256": archive_sha256,
            "tree_sha256": uuid.uuid4().hex * 2,
            "size_bytes": 128,
            "quarantine_key": f"quarantine/{archive_sha256}.zip",
            "submitted_by": owner["id"],
            "submitted_by_snapshot": {"github_login": owner["github_login"]},
        }
        artifact = self.call(self.repo.create_artifact, payload)
        aid = artifact["id"]

        async def _prepare() -> None:
            for status in ("prechecking", "scanning", "pending_review"):
                await self.repo.transition_review_status(aid, status)
            for run_type in ("precheck", "static"):
                await self.repo.create_review_run(
                    {"artifact_id": aid, "type": run_type, "status": "succeeded"}
                )

        self.call(_prepare)
        current = self.call(self.repo.get_artifact, aid)
        assert current is not None and current["review_status"] == "pending_review"
        return current

    def decisions(self, aid: str, action: str | None = None) -> list[dict[str, Any]]:
        items = self.call(self.repo.list_review_decisions, aid)
        if action is not None:
            items = [item for item in items if item["action"] == action]
        return list(items)

    def publish_jobs(self, aid: str) -> list[Any]:
        if self.pool is not None:
            return list(
                self.call(
                    self.pool.fetch,
                    "SELECT * FROM artifact_jobs WHERE artifact_id=$1 AND type='publish'",
                    aid,
                )
            )
        return [
            job
            for job in self.repo.jobs.values()
            if job["artifact_id"] == aid and job["type"] == "publish"
        ]


@pytest.fixture(params=["memory", "postgres"])
def harness(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    kind = request.param
    url = database_url() if kind == "postgres" else ""
    store = InMemoryMarketStore()
    app = create_app(settings=_settings(tmp_path), store=store)
    with TestClient(app) as client:
        assert client.portal is not None
        pg = None
        control = pool = schema = None
        if kind == "postgres":
            control, pool, schema, repo = client.portal.call(_start_pg, url, app)
            pg = (control, pool, schema)
        else:
            repo = app.state.artifact_runtime.repository
        try:
            yield _Harness(kind, client, store, repo, pg)
        finally:
            if pg is not None:
                client.portal.call(_stop_pg, control, pool, schema)


def test_owner_approve_and_manual_review_rules_match(harness: _Harness) -> None:
    owner = harness.add_user("owneralpha", "user")
    plugin = harness.add_plugin(owner, "astrbot_plugin_owner_role")

    plain = harness.add_pending(plugin, owner, "v1.0.0")
    user_approve = harness.client.post(
        f"/v1/admin/artifacts/{plain['id']}/approve",
        headers=harness.headers(owner),
        json={"reason": "普通用户不可审批", "idempotency_key": "plain-user-approve"},
    )
    assert user_approve.status_code == 403
    assert user_approve.json()["code"] == "admin_required"
    user_manual = harness.client.post(
        f"/v1/admin/artifacts/{plain['id']}/review-action",
        headers=harness.headers(owner),
        json={
            "action": "manual_approve",
            "reason": "普通用户不可审批",
            "archive_sha256": plain["archive_sha256"],
            "confirmed": True,
            "idempotency_key": "plain-user-manual",
        },
    )
    assert user_manual.status_code == 403
    assert harness.decisions(plain["id"]) == []
    assert harness.publish_jobs(plain["id"]) == []
    with pytest.raises(ValueError, match="review_admin_required"):
        harness.call(
            harness.repo.review_action,
            plain["id"],
            action="manual_approve",
            actor={"id": owner["id"], "role": "user"},
            reason="普通用户不可审批",
            archive_sha256=plain["archive_sha256"],
            confirmed=True,
            idempotency_key="plain-user-direct",
        )

    for role, approve_ver, manual_ver in (
        ("admin", "v1.1.0", "v1.1.1"),
        ("core_admin", "v1.2.0", "v1.2.1"),
    ):
        owner = harness.set_role(owner, role)
        art = harness.add_pending(plugin, owner, approve_ver)
        reason = f"{role} 本人批准"
        resp = harness.client.post(
            f"/v1/admin/artifacts/{art['id']}/approve",
            headers=harness.headers(owner),
            json={"reason": reason, "idempotency_key": f"owner-{role}-approve"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["artifact"]["review_status"] == "approved"
        assert resp.json()["artifact"]["id"] == art["id"]
        decisions = harness.decisions(art["id"])
        assert len(decisions) == 1
        assert decisions[0]["action"] == "approve"
        assert decisions[0]["reviewer_user_id"] == owner["id"]
        assert decisions[0]["reason"] == reason
        assert len(harness.publish_jobs(art["id"])) == 1

        manual_art = harness.add_pending(plugin, owner, manual_ver)
        manual_resp = harness.client.post(
            f"/v1/admin/artifacts/{manual_art['id']}/review-action",
            headers=harness.headers(owner),
            json={
                "action": "manual_approve",
                "reason": reason,
                "archive_sha256": manual_art["archive_sha256"],
                "confirmed": True,
                "idempotency_key": f"owner-{role}-manual",
            },
        )
        assert manual_resp.status_code == 200, manual_resp.text
        assert manual_resp.json()["artifact"]["review_status"] == "approved"
        manual_decisions = harness.decisions(manual_art["id"])
        assert len(manual_decisions) == 1
        assert manual_decisions[0]["action"] == "manual_approve"
        assert manual_decisions[0]["reviewer_user_id"] == owner["id"]
        assert len(harness.publish_jobs(manual_art["id"])) == 1


def test_approve_artifact_idempotency_concurrency_and_reason(harness: _Harness) -> None:
    owner = harness.add_user("owneridem", "admin")
    plugin = harness.add_plugin(owner, "astrbot_plugin_owner_idem")
    art = harness.add_pending(plugin, owner, "v1.0.0")
    aid = art["id"]
    key = "concurrent-shared-key"
    reason = "并发相同幂等键放行"

    def _approve_once(_: int) -> Any:
        return harness.client.post(
            f"/v1/admin/artifacts/{aid}/approve",
            headers=harness.headers(owner),
            json={"reason": reason, "idempotency_key": key},
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(_approve_once, range(8)))
    assert [item.status_code for item in responses] == [200] * 8
    assert all(item.json()["artifact"]["review_status"] == "approved" for item in responses)
    decisions = harness.decisions(aid)
    assert len(decisions) == 1
    assert decisions[0]["action"] == "approve"
    assert decisions[0]["idempotency_key"] == key
    assert decisions[0]["reviewer_user_id"] == owner["id"]
    assert decisions[0]["reason"] == reason
    assert len(harness.publish_jobs(aid)) == 1

    repeat_resp = harness.client.post(
        f"/v1/admin/artifacts/{aid}/approve",
        headers=harness.headers(owner),
        json={"reason": "不同 key 重复批准", "idempotency_key": "different-repeat-key"},
    )
    assert repeat_resp.status_code == 409
    assert repeat_resp.json()["code"] == "artifact_not_pending_review"
    with pytest.raises(ArtifactStateError) as repeat_exc:
        harness.call(
            harness.repo.approve_artifact,
            aid,
            reviewer=owner,
            reason="仓储不同 key 重复批准",
            expected_version=art["version"],
            expected_archive_sha256=art["archive_sha256"],
            idempotency_key="direct-repeat-key",
        )
    assert repeat_exc.value.code == "artifact_not_pending_review"
    assert len(harness.decisions(aid)) == 1
    assert len(harness.publish_jobs(aid)) == 1

    other = harness.add_pending(plugin, owner, "v1.0.1")
    conflict_resp = harness.client.post(
        f"/v1/admin/artifacts/{other['id']}/approve",
        headers=harness.headers(owner),
        json={"reason": "跨包复用幂等键", "idempotency_key": key},
    )
    assert conflict_resp.status_code == 409
    assert conflict_resp.json()["code"] == "idempotency_key_conflict"
    with pytest.raises(ValueError, match="^idempotency_key_conflict$"):
        harness.call(
            harness.repo.approve_artifact,
            other["id"],
            reviewer=owner,
            reason="仓储跨包复用幂等键",
            expected_version=other["version"],
            expected_archive_sha256=other["archive_sha256"],
            idempotency_key=key,
        )
    assert harness.decisions(other["id"]) == []
    assert harness.publish_jobs(other["id"]) == []
    other_current = harness.call(harness.repo.get_artifact, other["id"])
    assert other_current is not None and other_current["review_status"] == "pending_review"

    long_reason = harness.client.post(
        f"/v1/admin/artifacts/{other['id']}/approve",
        headers=harness.headers(owner),
        json={"reason": "x" * 2001, "idempotency_key": "too-long-reason"},
    )
    assert long_reason.status_code == 422
    empty_reason = harness.client.post(
        f"/v1/admin/artifacts/{other['id']}/approve",
        headers=harness.headers(owner),
        json={"reason": "", "idempotency_key": "empty-reason"},
    )
    assert empty_reason.status_code == 409
    assert empty_reason.json()["code"] == "review_reason_required"
    assert harness.decisions(other["id"], "approve") == []
    assert harness.publish_jobs(other["id"]) == []

    manual_art = harness.add_pending(plugin, owner, "v1.0.2")
    blank_reason = harness.client.post(
        f"/v1/admin/artifacts/{manual_art['id']}/review-action",
        headers=harness.headers(owner),
        json={
            "action": "manual_approve",
            "reason": " ",
            "archive_sha256": manual_art["archive_sha256"],
            "confirmed": True,
            "idempotency_key": "manual-blank-reason",
        },
    )
    assert blank_reason.status_code == 422
    assert harness.decisions(manual_art["id"]) == []

    manual_args = {
        "action": "manual_approve",
        "actor": owner,
        "reason": "工作台首次放行原因",
        "archive_sha256": manual_art["archive_sha256"],
        "confirmed": True,
        "idempotency_key": "manual-shared-key",
    }
    first_manual, replay_manual = harness.review_twice(manual_art["id"], manual_args)
    assert first_manual["review_status"] == replay_manual["review_status"] == "approved"
    with pytest.raises(ValueError, match="idempotency_key_conflict"):
        harness.call(
            harness.repo.review_action,
            manual_art["id"],
            **{**manual_args, "reason": "同一键换原因"},
        )
    assert len(harness.decisions(manual_art["id"], "manual_approve")) == 1
    assert len(harness.publish_jobs(manual_art["id"])) == 1


def test_collaborator_admin_forbidden_and_core_exempt(harness: _Harness) -> None:
    owner = harness.add_user("grantowner", "admin")
    plugin = harness.add_plugin(owner, "astrbot_plugin_grant_scope")
    collab_admin = harness.add_user("collabadmin", "admin")
    harness.add_grant(owner, collab_admin, plugin)

    art = harness.add_pending(plugin, owner, "v1.0.0")
    aid = art["id"]
    approve_resp = harness.client.post(
        f"/v1/admin/artifacts/{aid}/approve",
        headers=harness.headers(collab_admin),
        json={"reason": "协管 admin 代批", "idempotency_key": "collab-approve-403"},
    )
    assert approve_resp.status_code == 403
    assert approve_resp.json()["code"] == "self_approval_forbidden"

    with pytest.raises(ArtifactStateError) as approve_exc:
        harness.call(
            harness.repo.approve_artifact,
            aid,
            reviewer=collab_admin,
            reason="仓储协管 admin 代批",
            expected_version=art["version"],
            expected_archive_sha256=art["archive_sha256"],
            idempotency_key="collab-direct-403",
        )
    assert approve_exc.value.code == "self_approval_forbidden"

    manual_resp = harness.client.post(
        f"/v1/admin/artifacts/{aid}/review-action",
        headers=harness.headers(collab_admin),
        json={
            "action": "manual_approve",
            "reason": "协管 admin 工作台代批",
            "archive_sha256": art["archive_sha256"],
            "confirmed": True,
            "idempotency_key": "collab-manual-403",
        },
    )
    assert manual_resp.status_code == 403
    assert manual_resp.json()["code"] == "self_approval_forbidden"
    assert manual_resp.json()["message"] == "持有该插件协作者授权的管理员不能代为批准"
    with pytest.raises(ValueError, match="self_approval_forbidden"):
        harness.call(
            harness.repo.review_action,
            aid,
            action="manual_approve",
            actor=collab_admin,
            reason="仓储协管 admin 工作台代批",
            archive_sha256=art["archive_sha256"],
            confirmed=True,
            idempotency_key="collab-manual-direct-403",
        )
    assert harness.decisions(aid) == []
    assert harness.publish_jobs(aid) == []
    unchanged = harness.call(harness.repo.get_artifact, aid)
    assert unchanged is not None and unchanged["review_status"] == "pending_review"

    core_user = harness.add_user("collabcore", "core_admin")
    harness.add_grant(owner, core_user, plugin)
    core_art = harness.add_pending(plugin, owner, "v1.0.1")
    core_resp = harness.client.post(
        f"/v1/admin/artifacts/{core_art['id']}/approve",
        headers=harness.headers(core_user),
        json={"reason": "core admin 持协管授权放行", "idempotency_key": "core-collab-approve"},
    )
    assert core_resp.status_code == 200, core_resp.text
    assert core_resp.json()["artifact"]["review_status"] == "approved"
    core_decisions = harness.decisions(core_art["id"], "approve")
    assert len(core_decisions) == 1
    assert core_decisions[0]["reviewer_user_id"] == core_user["id"]
    assert len(harness.publish_jobs(core_art["id"])) == 1

    core_direct_art = harness.add_pending(plugin, owner, "v1.0.2")
    direct = harness.call(
        harness.repo.approve_artifact,
        core_direct_art["id"],
        reviewer=core_user,
        reason="core admin 仓储直调放行",
        expected_version=core_direct_art["version"],
        expected_archive_sha256=core_direct_art["archive_sha256"],
        idempotency_key="core-collab-direct-approve",
    )
    assert direct is not None and direct["review_status"] == "approved"
    assert len(harness.decisions(core_direct_art["id"], "approve")) == 1
    assert len(harness.publish_jobs(core_direct_art["id"])) == 1


def test_terminal_diff_job_is_superseded_and_rebuilt(harness: _Harness) -> None:
    from test_artifact_orchestration import _external_settings

    from app.artifacts.models import JobStatus
    from app.artifacts.orchestration import ReviewOrchestrator, StageState

    owner = harness.add_user("diffbuilder", "user")
    plugin = harness.add_plugin(owner, "astrbot_plugin_diff_rebuild")
    cur = harness.add_pending(plugin, owner, "v1.0.0")
    policy_id = f"pol_{cur['id']}"

    async def scenario() -> None:
        if harness.pool is not None:
            await harness.pool.execute(
                "INSERT INTO review_policies (id, version, schema_version, policy_sha256) "
                "VALUES ($1, $2, 'v1', $3)",
                policy_id,
                policy_id,
                "0" * 64,
            )
            await harness.pool.execute(
                "UPDATE plugin_artifacts SET policy_version_id=$2 WHERE id=$1",
                cur["id"],
                policy_id,
            )
        else:
            harness.repo.artifacts[cur["id"]]["policy_version_id"] = policy_id
        diff_key = f"diff:{cur['id']}:{policy_id}"
        old_job = await harness.repo.enqueue_job(
            {
                "artifact_id": cur["id"],
                "type": "diff_graph",
                "policy_version_id": policy_id,
                "stage_name": "diff",
                "idempotency_key": diff_key,
                "payload": {"stage": "diff", "tool_version": "artifact-diff-v0"},
            }
        )
        if harness.pool is not None:
            await harness.pool.execute(
                "UPDATE artifact_jobs SET status='succeeded' WHERE id=$1", old_job["id"]
            )
        else:
            harness.repo.jobs[old_job["id"]]["status"] = JobStatus.SUCCEEDED.value
        runs = [
            await harness.repo.create_review_run(
                {
                    "artifact_id": cur["id"],
                    "type": "diff",
                    "status": "succeeded",
                    "policy_version_id": policy_id,
                    "tool_version": "artifact-diff-v0",
                    "coverage": {"stage_name": "diff", "outcome": "completed"},
                }
            )
        ]

        orchestrator = ReviewOrchestrator(
            harness.repo, external_review_settings=_external_settings()
        )
        jobs = await harness.repo.list_artifact_jobs(cur["id"])
        result = await orchestrator._reconcile_diff(
            artifact={**cur, "policy_version_id": policy_id},
            policy_version_id=policy_id,
            runs=runs,
            jobs=jobs,
            existing_job_ids={str(j["id"]) for j in jobs},
        )
        assert result.stage_states == {"diff": StageState.RUNNING}
        assert not result.blocked_reason
        remaining = await harness.repo.list_artifact_jobs(cur["id"])
        assert len(remaining) == 1 and remaining[0]["id"] != old_job["id"]
        assert remaining[0]["status"] == JobStatus.QUEUED.value
        assert remaining[0]["idempotency_key"] == diff_key

        jobs = await harness.repo.list_artifact_jobs(cur["id"])
        second = await orchestrator._reconcile_diff(
            artifact={**cur, "policy_version_id": policy_id},
            policy_version_id=policy_id,
            runs=runs,
            jobs=jobs,
            existing_job_ids={str(j["id"]) for j in jobs},
        )
        assert second.stage_states == {"diff": StageState.RUNNING}
        assert len(await harness.repo.list_artifact_jobs(cur["id"])) == 1

    harness.portal.call(scenario)


def test_failed_rebuilt_diff_job_is_not_rebuilt_again(harness: _Harness) -> None:
    from test_artifact_orchestration import _external_settings

    from app.artifacts.models import JobStatus
    from app.artifacts.orchestration import ReviewOrchestrator, StageState

    owner = harness.add_user("difffailed", "user")
    plugin = harness.add_plugin(owner, "astrbot_plugin_diff_failed_once")
    cur = harness.add_pending(plugin, owner, "v1.0.0")
    policy_id = f"pol_{cur['id']}"

    async def scenario() -> None:
        if harness.pool is not None:
            await harness.pool.execute(
                "INSERT INTO review_policies (id, version, schema_version, policy_sha256) "
                "VALUES ($1, $2, 'v1', $3)",
                policy_id,
                policy_id,
                "0" * 64,
            )
            await harness.pool.execute(
                "UPDATE plugin_artifacts SET policy_version_id=$2 WHERE id=$1",
                cur["id"],
                policy_id,
            )
        else:
            harness.repo.artifacts[cur["id"]]["policy_version_id"] = policy_id
        diff_key = f"diff:{cur['id']}:{policy_id}"
        old_job = await harness.repo.enqueue_job(
            {
                "artifact_id": cur["id"],
                "type": "diff_graph",
                "policy_version_id": policy_id,
                "stage_name": "diff",
                "idempotency_key": diff_key,
                "payload": {"stage": "diff", "tool_version": "artifact-diff-v0"},
            }
        )
        if harness.pool is not None:
            await harness.pool.execute(
                "UPDATE artifact_jobs SET status='succeeded' WHERE id=$1", old_job["id"]
            )
        else:
            harness.repo.jobs[old_job["id"]]["status"] = JobStatus.SUCCEEDED.value
        runs = [
            await harness.repo.create_review_run(
                {
                    "artifact_id": cur["id"],
                    "type": "diff",
                    "status": "succeeded",
                    "policy_version_id": policy_id,
                    "tool_version": "artifact-diff-v0",
                    "coverage": {"stage_name": "diff", "outcome": "completed"},
                }
            )
        ]

        orchestrator = ReviewOrchestrator(
            harness.repo, external_review_settings=_external_settings()
        )
        jobs = await harness.repo.list_artifact_jobs(cur["id"])
        first = await orchestrator._reconcile_diff(
            artifact={**cur, "policy_version_id": policy_id},
            policy_version_id=policy_id,
            runs=runs,
            jobs=jobs,
            existing_job_ids={str(j["id"]) for j in jobs},
        )
        assert first.stage_states == {"diff": StageState.RUNNING}
        rebuilt = (await harness.repo.list_artifact_jobs(cur["id"]))[0]
        if harness.pool is not None:
            await harness.pool.execute(
                "UPDATE artifact_jobs SET status='failed' WHERE id=$1", rebuilt["id"]
            )
        else:
            harness.repo.jobs[rebuilt["id"]]["status"] = JobStatus.FAILED.value

        for _ in range(3):
            jobs = await harness.repo.list_artifact_jobs(cur["id"])
            result = await orchestrator._reconcile_diff(
                artifact={**cur, "policy_version_id": policy_id},
                policy_version_id=policy_id,
                runs=runs,
                jobs=jobs,
                existing_job_ids={str(j["id"]) for j in jobs},
            )
            assert result.stage_states == {"diff": StageState.FAILED}
            assert result.blocked_reason == "diff_job_failed_without_run"
            assert result.enqueued_job_ids == ()
            remaining = await harness.repo.list_artifact_jobs(cur["id"])
            assert len(remaining) == 1 and remaining[0]["id"] == rebuilt["id"]
            assert remaining[0]["status"] == JobStatus.FAILED.value

    harness.portal.call(scenario)
