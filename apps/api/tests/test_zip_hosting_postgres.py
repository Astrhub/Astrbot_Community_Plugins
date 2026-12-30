"""Exercise ZIP submission and delegated publication against PostgreSQL and local storage."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest

from app.artifacts.jobs import ArtifactJobRunner, JobExecutionError
from app.artifacts.publication_authorization import (
    PublicationAuthorizationClient,
    PublicationAuthorizationError,
)
from app.store import ZipSubmissionConflict, ZipSubmissionReservation
from test_artifact_pipeline import _activate_compatible_policy
from test_author_rereview_postgres import market
from test_zip_plugin_hosting import _zip_assets

pytestmark = pytest.mark.integration


def _headers(m, actor="owner-1"):
    return {"cookie": f"{m.settings.session_cookie_name}={m.sessions[actor]}"}


async def _submit(m, data, key, **fields):
    return await m.client.post(
        "/v1/plugins/zip/submissions",
        headers=_headers(m),
        data={"idempotency_key": key, **fields},
        files={"file": ("plugin.zip", data)},
    )


def test_pg_zip_submission_transaction_and_concurrent_limit(tmp_path, monkeypatch):
    async def run():
        async with market(tmp_path) as m:
            runtime = m.app.state.artifact_runtime
            runtime.config = replace(
                runtime.config, zip_submission_rpm=0, zip_max_pending_plugins_per_user=2
            )
            raw = _zip_assets("1.0.0")
            await m.db.execute(
                """ALTER TABLE market_submissions ADD CONSTRAINT fail_result CHECK (result_json IS NULL)"""
            )
            failed = await _submit(m, raw, "retry")
            assert failed.status_code == 500, failed.text
            for table in (
                "market_submissions",
                "plugin_artifacts",
                "artifact_jobs",
                "outbox_events",
            ):
                assert not await m.db.fetchval(f"SELECT count(*) FROM {table}")
            assert not await m.db.fetchval(
                "SELECT count(*) FROM market_plugins WHERE hosting_mode='zip'"
            )
            assert not list(m.storage.quarantine_root.rglob("source.zip"))
            await m.db.execute("ALTER TABLE market_submissions DROP CONSTRAINT fail_result")
            entered, release = asyncio.Event(), asyncio.Event()
            original = m.storage.put_quarantine

            async def hold(*args, **kwargs):
                entered.set()
                await asyncio.wait_for(release.wait(), 10)
                return await original(*args, **kwargs)

            monkeypatch.setattr(m.storage, "put_quarantine", hold)
            task = asyncio.create_task(_submit(m, raw, "retry"))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                duplicate = await _submit(m, raw, "retry")
                assert (
                    duplicate.status_code == 409
                    and duplicate.json()["code"] == "idempotency_key_in_progress"
                )
                conflict = await _submit(m, _zip_assets("2.0.0"), "retry")
                assert (
                    conflict.status_code == 409
                    and conflict.json()["code"] == "idempotency_key_conflict"
                )
            finally:
                release.set()
                first = await task
            assert first.status_code == 202, first.text
            assert (await _submit(m, raw, "retry")).json() == first.json()
            barrier = asyncio.Barrier(2)

            async def simultaneous(*args, **kwargs):
                await asyncio.wait_for(barrier.wait(), 10)
                return await original(*args, **kwargs)

            monkeypatch.setattr(m.storage, "put_quarantine", simultaneous)
            requests = [
                _submit(m, _zip_assets("1.0.0", name=f"astrbot_plugin_{name}"), name)
                for name in ("a", "b")
            ]
            results = await asyncio.gather(*requests)
            assert sorted(r.status_code for r in results) == [202, 409], [r.text for r in results]
            assert (
                next(r for r in results if r.status_code == 409).json()["code"]
                == "zip_pending_limit_reached"
            )
            assert (
                await m.db.fetchval("SELECT count(*) FROM market_plugins WHERE hosting_mode='zip'")
                == 2
            )
            assert await m.db.fetchval("SELECT count(*) FROM market_submissions") == 2
            assert len(list(m.storage.quarantine_root.rglob("source.zip"))) == 2

    asyncio.run(run())


def test_pg_zip_reclaim_fences_stale_writes_and_protects_referenced_archives(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            raw = _zip_assets("1.0.0")
            response = await _submit(m, raw, "committed")
            assert response.status_code == 202, response.text
            result = response.json()
            key = await m.db.fetchval("SELECT quarantine_key FROM plugin_artifacts")
            assert isinstance(key, str)
            old = await m.store.reserve_zip_submission(
                "owner-1", "expired", "digest", quarantine_key=key
            )
            assert isinstance(old, ZipSubmissionReservation)
            await m.db.execute(
                "UPDATE market_submissions SET lease_expires_at=now() WHERE id=$1", old.id
            )
            current = await m.store.reserve_zip_submission("owner-1", "expired", "digest")
            assert isinstance(current, ZipSubmissionReservation)
            assert current.id == old.id and current.reservation_token != old.reservation_token
            assert not await m.store.pending_zip_cleanup()
            await m.store.record_zip_submission_quarantine(current, "current")
            with pytest.raises(ZipSubmissionConflict):
                await m.store.record_zip_submission_quarantine(old, "stale")
            with pytest.raises(ZipSubmissionConflict):
                await m.store.set_submission_result(m.db, old, {}, result)
            await m.store.release_zip_submission(old)
            row = await m.db.fetchrow("SELECT * FROM market_submissions WHERE id=$1", old.id)
            assert row is not None
            assert row["reservation_token"] == current.reservation_token
            assert row["status"] == "processing" and row["result_json"] is None
            assert row["payload"]["quarantine_key"] == "current"
            await m.db.execute(
                "INSERT INTO zip_quarantine_cleanup (quarantine_key) VALUES ($1)", key
            )
            await _submit(m, b"invalid", "new")
            assert (m.storage.quarantine_root / key).read_bytes() == raw

    asyncio.run(run())


def test_pg_zip_reserve_waits_for_inflight_completion(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            response = await _submit(m, _zip_assets("1.0.0"), "initial")
            assert response.status_code == 202, response.text
            result = response.json()
            reservation = await m.store.reserve_zip_submission("owner-1", "concurrent", "digest")
            assert isinstance(reservation, ZipSubmissionReservation)
            await m.db.execute(
                "UPDATE market_submissions SET lease_expires_at=now() WHERE id=$1", reservation.id
            )
            async with m.db.transaction():
                await m.store.set_submission_result(m.db, reservation, {}, result)
                retry = asyncio.create_task(
                    m.store.reserve_zip_submission("owner-1", "concurrent", "digest")
                )
                done, _ = await asyncio.wait([retry], timeout=0.2)
                assert not done
            assert await asyncio.wait_for(retry, 5) == result
            await m.store.release_zip_submission(reservation)
            assert await m.store.reserve_zip_submission("owner-1", "concurrent", "digest") == result

    asyncio.run(run())


def test_pg_zip_registration_never_persists_git_fields(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            user = await m.store.get_user_by_id("owner-1")
            assert user is not None
            for method in (m.store.register_plugin, m.store.submit_plugin):
                payload = {
                    "name": f"astrbot_plugin_{method.__name__}",
                    "author": "Alice",
                    "desc": "test",
                    "hosting_mode": "zip",
                    "repo": "https://github.com/alice/demo",
                    "normalized_repo": "stale",
                    "repo_provider": "github",
                    "repo_external_id": "123",
                }
                for _ in range(2):
                    plugin = await method(user, payload)
                    row = await m.db.fetchrow(
                        "SELECT repo, normalized_repo, repo_external_id, repo_provider, hosting_mode FROM market_plugins WHERE id=$1",
                        plugin["id"],
                    )
                    assert row is not None
                    assert tuple(row) == ("", "", "", "zip", "zip")

    asyncio.run(run())


class _LocalAuthorization(PublicationAuthorizationClient):
    def __init__(self, m):
        super().__init__("", "")
        self.market = m

    async def verify(self, artifact):
        response = await self.market.client.post(
            f"/v1/internal/artifacts/{artifact['id']}/authorize-publication",
            headers={
                "Authorization": "Bearer " + self.market.settings.artifact_authorization_token
            },
        )
        if response.status_code != 200:
            assert response.status_code == 403, response.text
            raise PublicationAuthorizationError(response.json()["code"], "denied")
        return response.json()


@pytest.mark.parametrize("mode", ["reuse_existing", "upload_new"])
@pytest.mark.parametrize("revoke", [False, True])
def test_pg_zip_collaborator_rereview_approval_and_publication(tmp_path, mode, revoke):
    async def run():
        async with market(tmp_path) as m:
            first = await _submit(m, _zip_assets("1.0.0"), "initial")
            assert first.status_code == 202, first.text
            target = first.json()["artifact"]["id"]
            plugin_id = first.json()["plugin"]["id"]
            helper = await m.store.upsert_github_user(
                {"id": "300", "login": "helper", "name": "Helper"}
            )
            uid = helper["id"]
            m.sessions[uid] = (await m.store.create_session(uid))["token"]
            grant = await m.store.create_plugin_management_grant(
                "owner-1", uid, "selected", [plugin_id]
            )
            await m.store.accept_plugin_management_grant(grant["id"], uid)

            async def rereview():
                if mode == "reuse_existing":
                    return await m.call(target, actor=uid, extra={"mode": mode})
                return await m.client.post(
                    f"/v1/plugins/{plugin_id}/artifacts/upload",
                    headers=_headers(m, uid),
                    data={
                        "mode": mode,
                        "target_artifact_id": target,
                        "idempotency_key": str(uuid4()),
                    },
                    files={
                        "file": (
                            "new.zip",
                            _zip_assets("2.0.0", author=" alice ", name="ASTRBOT_PLUGIN_DEMO"),
                        )
                    },
                )

            await m.db.execute("UPDATE market_plugins SET author='Other' WHERE id=$1", plugin_id)
            mismatch = await rereview()
            assert (
                mismatch.status_code == 400
                and mismatch.json()["code"] == "plugin_identity_mismatch"
            ), mismatch.text
            await m.db.execute("UPDATE market_plugins SET author='Alice' WHERE id=$1", plugin_id)
            response = await rereview()
            assert response.status_code == 202, response.text
            candidate_id = response.json()["artifact_id"]
            candidate = await m.repo.get_artifact(candidate_id)
            assert candidate is not None
            proof = candidate["submitted_by_snapshot"]["repository_authorization"]
            assert proof["mode"] == "zip" and proof["user_id"] == proof["acting_user_id"] == uid
            assert proof["management_grant_id"] == grant["id"]
            await _activate_compatible_policy(m.repo)
            runner = ArtifactJobRunner(
                repository=m.repo,
                storage=m.storage,
                prechecker=m.checker,
                worker_id="zip-test",
                lease_seconds=60,
                poll_seconds=1,
                publication_authorizer=_LocalAuthorization(m),
            )
            await runner._run_review_stage(
                next(
                    j
                    for j in await m.repo.list_artifact_jobs(candidate_id)
                    if j["type"] == "precheck"
                )
            )
            reviewed_candidate = await m.repo.get_artifact(candidate_id)
            assert reviewed_candidate is not None
            assert reviewed_candidate["review_status"] == "scanning"
            await m.repo.review_action(
                candidate_id,
                action="manual_approve",
                actor={"id": "reviewer-1", "role": "admin"},
                archive_sha256=candidate["archive_sha256"],
                confirmed=True,
                reason="checked",
                idempotency_key="approve",
            )
            job = next(
                j for j in await m.repo.list_artifact_jobs(candidate_id) if j["type"] == "publish"
            )
            if revoke:
                await m.store.revoke_plugin_management_grant(grant["id"], "owner-1")
                with pytest.raises(JobExecutionError) as err:
                    await runner._run_publish(job)
                assert err.value.code == "plugin_management_grant_revoked"
                revoked_plugin = await m.store.get_plugin(plugin_id)
                assert revoked_plugin is not None
                assert not revoked_plugin["current_artifact_id"]
                revoked_candidate = await m.repo.get_artifact(candidate_id)
                assert revoked_candidate is not None
                assert not revoked_candidate["published_key"]
                return
            await runner._run_publish(job)
            result = await m.store.get_plugin(plugin_id)
            assert result is not None
            assert result["current_artifact_id"] == candidate_id and result["status"] == "listed"
            assert not await m.store.list_submissions()
            assert (
                await m.db.fetchval(
                    "SELECT status FROM market_submissions WHERE plugin_id=$1", plugin_id
                )
                == "listed"
            )
            assert result["author"] == "Alice" and result["name"] == "astrbot_plugin_demo"
            assert result["version"] == ("2.0.0" if mode == "upload_new" else "1.0.0")
            assert (
                result["short_desc"] == "ZIP short"
                and result["i18n"]["zh-CN"]["metadata"]["desc"] == "中文说明"
            )
            assert (await m.client.get(result["logo"])).status_code == 200
            assert (await m.client.get(f"/v1/plugins/{plugin_id}/readme")).json()[
                "content"
            ] == "# ZIP release\n"
            published_candidate = await m.repo.get_artifact(candidate_id)
            assert published_candidate is not None
            assert await m.storage.stat_published(published_candidate["published_key"])

    asyncio.run(run())
