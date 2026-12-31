"""End-to-end acceptance tests (Group 4, Part 2): storage publishing, profiles, whitelist, CDN, cleanup, downloads & feed."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.artifacts.models import JobType
from app.artifacts.quarantine_cleanup import cleanup_failed_quarantine_object
from app.artifacts.storage import ArtifactStorageError, build_published_key
from app.git_sources.credentials import CredentialStore, OAuthTokenSet
from app.object_storage.models import StoragePurpose
from external_review_peer import build_outcome_report
from test_external_review_e2e_protocol import (
    OWNER_LOGIN,
    PLUGIN_NAME,
    _build_plugin_zip,
    _wall_ts,
    open_e2e_harness,
)

pytestmark = pytest.mark.integration


async def _byte_stream(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def _complete_external_review_clean_pass(h, artifact_id: str) -> None:
    req = await h.drive_to_dispatched(artifact_id)
    state = h.peer.get_request_state(req["request_id"])
    assert state is not None
    report = build_outcome_report(
        "clean_pass",
        request=state.request,
        sequence=2,
        now=datetime.now(UTC),
    )
    cb = await h.peer.send_callback(
        report,
        request_id=req["request_id"],
        attempt=req["attempt"],
        sequence=2,
        timestamp_override=_wall_ts(),
    )
    assert cb.status_code == 200, cb.text
    assert cb.json()["applied"] is True
    await h.run_jobs_until_idle()


async def _manual_approve_and_publish(
    h,
    artifact: dict,
    *,
    reason: str,
    idempotency_key: str,
) -> dict:
    async with httpx.AsyncClient(
        base_url=h.market.base_url,
        cookies=h.cookies["admin"],
        trust_env=False,
        timeout=10.0,
    ) as admin_client:
        resp = await admin_client.post(
            f"/v1/admin/artifacts/{artifact['id']}/review-action",
            json={
                "action": "manual_approve",
                "reason": reason,
                "archive_sha256": artifact["archive_sha256"],
                "confirmed": True,
                "idempotency_key": idempotency_key,
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["artifact"]["review_status"] == "approved"
    await h.run_jobs_until_idle()
    published = await h.worker_repo.get_artifact(artifact["id"])
    assert published is not None
    assert published["publication_status"] == "published"
    return published


# ==============================================================================
# 验收组 4（后半部分）：存储发布、同/跨 Profile、历史包下载与 Feed
# ==============================================================================


def test_e2e_same_and_cross_profile_publish_bytes_downloads_and_feed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy()

            # 1. Same-profile publish (legacy local storage): v1.0.0
            plugin, art_v1, zip_v1 = await h.register_and_upload(
                version="v1.0.0",
                main_source="print('same-profile-v1')\n",
            )
            await h.admin_conn.execute(
                "UPDATE market_plugins SET repo_version = 'v1.0.0' WHERE id = $1",
                plugin["id"],
            )
            await _complete_external_review_clean_pass(h, art_v1["id"])
            art_v1_pub = await _manual_approve_and_publish(
                h,
                art_v1,
                reason="Approve v1 same-profile",
                idempotency_key="approve-v1-same-profile",
            )

            pub_key_v1 = str(art_v1_pub["published_key"] or "")
            q_key_v1 = str(art_v1_pub["quarantine_key"] or "")
            assert pub_key_v1
            assert q_key_v1
            q_file_v1 = tmp_path / "storage" / "quarantine" / q_key_v1
            p_file_v1 = tmp_path / "storage" / "published" / pub_key_v1
            assert q_file_v1.is_file() and q_file_v1.read_bytes() == zip_v1
            assert p_file_v1.is_file() and p_file_v1.read_bytes() == zip_v1

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                trust_env=False,
                timeout=10.0,
            ) as anon_client:
                q_leak = await anon_client.get(f"/packages/{q_key_v1}")
                assert q_leak.status_code == 404

            # 2. publish_if_absent invariants: idempotent retry, key conflict, size mismatch
            idem_obj = await h.worker_storage.publish_if_absent(
                q_key_v1,
                pub_key_v1,
                art_v1["archive_sha256"],
                expected_size_bytes=art_v1["size_bytes"],
            )
            assert idem_obj.sha256 == art_v1["archive_sha256"]
            assert idem_obj.size_bytes == art_v1["size_bytes"]

            other_zip = _build_plugin_zip(
                version="v1.0.0",
                main_source="print('conflicting-bytes')\n",
            )
            other_sha = hashlib.sha256(other_zip).hexdigest()
            other_q_key = f"artifacts/conflict-{uuid.uuid4().hex[:8]}/source.zip"
            await h.worker_storage.put_quarantine(
                _byte_stream(other_zip),
                other_q_key,
                max_bytes=1024 * 1024,
                expected_sha256=other_sha,
            )
            try:
                with pytest.raises(ArtifactStorageError) as conflict_exc:
                    await h.worker_storage.publish_if_absent(
                        other_q_key,
                        pub_key_v1,
                        other_sha,
                        expected_size_bytes=len(other_zip),
                    )
                assert conflict_exc.value.code == "published_key_conflict"
                assert p_file_v1.read_bytes() == zip_v1

                wrong_size_pub_key = build_published_key(
                    author_id=str(plugin["owner_user_id"]),
                    repo_name=PLUGIN_NAME,
                    version="v1.0.0",
                    plugin_name=PLUGIN_NAME,
                    suffix="deadbeef",
                )
                with pytest.raises(ArtifactStorageError) as size_exc:
                    await h.worker_storage.publish_if_absent(
                        q_key_v1,
                        wrong_size_pub_key,
                        art_v1["archive_sha256"],
                        expected_size_bytes=art_v1["size_bytes"] + 1,
                    )
                assert size_exc.value.code == "published_size_mismatch"
                assert await h.worker_storage.stat_published(wrong_size_pub_key) is None
            finally:
                await h.worker_storage.delete_quarantine(other_q_key)

            # 3. Cross-profile publish: create two independent local profiles outside repo
            prof_q_dir = tmp_path / "prof_q"
            prof_p_dir = tmp_path / "prof_p"
            prof_q_dir.mkdir(parents=True, exist_ok=True)
            prof_p_dir.mkdir(parents=True, exist_ok=True)

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["core_admin"],
                trust_env=False,
                timeout=10.0,
            ) as core_client:
                create_q = await core_client.post(
                    "/v1/admin/storage/profiles",
                    json={
                        "id": "prof-quarantine",
                        "name": "Quarantine Local",
                        "backend": "local",
                        "config": {"root": str(prof_q_dir)},
                        "secret": {},
                    },
                )
                assert create_q.status_code == 201, create_q.text

                create_p = await core_client.post(
                    "/v1/admin/storage/profiles",
                    json={
                        "id": "prof-published",
                        "name": "Published Local",
                        "backend": "local",
                        "config": {
                            "root": str(prof_p_dir),
                            "public_base_url": h.market.base_url,
                        },
                        "secret": {},
                    },
                )
                assert create_p.status_code == 201, create_p.text

                bind_q = await core_client.put(
                    "/v1/admin/storage/bindings/artifact-quarantine",
                    json={"profile_id": "prof-quarantine", "run_immediately": True},
                )
                assert bind_q.status_code == 200, bind_q.text
                assert bind_q.json()["binding"]["profile_id"] == "prof-quarantine"

                bind_p = await core_client.put(
                    "/v1/admin/storage/bindings/artifact-published",
                    json={"profile_id": "prof-published", "run_immediately": True},
                )
                assert bind_p.status_code == 200, bind_p.text
                assert bind_p.json()["binding"]["profile_id"] == "prof-published"

            await h.worker_storage_manager.refresh()

            # 4. Upload and publish v2.0.0 across prof-quarantine -> prof-published
            await h.admin_conn.execute(
                "UPDATE market_plugins SET repo_version = 'v2.0.0' WHERE id = $1",
                plugin["id"],
            )
            _, art_v2, zip_v2 = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v2.0.0",
                main_source="print('cross-profile-v2')\n",
                existing_plugin_id=plugin["id"],
            )
            assert zip_v2 != zip_v1

            await _complete_external_review_clean_pass(h, art_v2["id"])
            art_v2_pub = await _manual_approve_and_publish(
                h,
                art_v2,
                reason="Approve v2 cross-profile",
                idempotency_key="approve-v2-cross-profile",
            )

            pub_key_v2 = str(art_v2_pub["published_key"] or "")
            q_key_v2 = str(art_v2_pub["quarantine_key"] or "")
            assert pub_key_v2
            assert q_key_v2
            q_file_v2 = prof_q_dir / q_key_v2
            p_file_v2 = prof_p_dir / pub_key_v2
            assert q_file_v2.is_file()
            assert p_file_v2.is_file()
            assert not (prof_p_dir / q_key_v2).exists()
            assert not (prof_q_dir / pub_key_v2).exists()

            assert q_file_v2.read_bytes() == zip_v2
            assert p_file_v2.read_bytes() == zip_v2
            assert hashlib.sha256(p_file_v2.read_bytes()).hexdigest() == art_v2["archive_sha256"]

            # 5. Download current v2.0.0 and historical v1.0.0 over HTTP via artifact download_url
            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as dev_client:
                detail_v2 = await dev_client.get(f"/v1/artifacts/{art_v2['id']}")
                assert detail_v2.status_code == 200, detail_v2.text
                dl_url_v2 = detail_v2.json()["artifact"]["download_url"]
                assert dl_url_v2 == f"/packages/{plugin['id']}/{art_v2['id']}"

                detail_v1 = await dev_client.get(f"/v1/artifacts/{art_v1['id']}")
                assert detail_v1.status_code == 200, detail_v1.text
                dl_url_v1 = detail_v1.json()["artifact"]["download_url"]
                assert dl_url_v1 == f"/packages/{plugin['id']}/{art_v1['id']}"

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                trust_env=False,
                timeout=10.0,
            ) as pub_client:
                pkg_v2 = await pub_client.get(dl_url_v2)
                assert pkg_v2.status_code == 200, pkg_v2.text
                assert pkg_v2.content == zip_v2
                assert pkg_v2.headers.get("cache-control") == "public, max-age=0, must-revalidate"

                pkg_v1 = await pub_client.get(dl_url_v1)
                assert pkg_v1.status_code == 200, pkg_v1.text
                assert pkg_v1.content == zip_v1
                assert pkg_v1.headers.get("cache-control") == "public, max-age=0, must-revalidate"

                # 6. Verify plugin feed endpoints & Cache-Control (HTTPS WEB_URL emits download_url)
                feed_key = f"{OWNER_LOGIN}/{PLUGIN_NAME}"
                public_web_url = "https://market.example.test"
                prev_market_settings = h.market.app.state.settings
                h.market.app.state.settings = prev_market_settings.with_updates(
                    web_url=public_web_url
                )
                try:
                    for feed_path in ("/v1/astrbot/plugins.json", "/plugins.json"):
                        feed_resp = await pub_client.get(feed_path)
                        assert feed_resp.status_code == 200, feed_resp.text
                        assert feed_resp.headers.get("cache-control") == "public, max-age=300"
                        feed_json = feed_resp.json()
                        assert feed_key in feed_json
                        entry = feed_json[feed_key]
                        assert entry["version"] == "v2.0.0"
                        assert entry["download_url"] == f"{public_web_url}{dl_url_v2}"
                finally:
                    h.market.app.state.settings = prev_market_settings

            # 7. Verify outbox_events contain accurate approval & publication events
            outbox_rows = await h.admin_conn.fetch(
                """
                SELECT aggregate_id, event_type, payload
                  FROM outbox_events
                 WHERE aggregate_id = ANY($1::text[])
                 ORDER BY created_at ASC
                """,
                [art_v1["id"], art_v2["id"]],
            )
            by_artifact: dict[str, set[str]] = {}
            for row in outbox_rows:
                by_artifact.setdefault(row["aggregate_id"], set()).add(row["event_type"])
            assert {"artifact_approved", "artifact_published"} <= by_artifact.get(
                art_v1["id"], set()
            )
            assert {"artifact_approved", "artifact_published"} <= by_artifact.get(
                art_v2["id"], set()
            )

    asyncio.run(scenario())


# ==============================================================================
# 验收组 4（后半部分）：白名单权限与回退、CDN 开关、孤儿与隔离对象清理
# ==============================================================================


def test_e2e_whitelist_fallback_cdn_toggle_and_orphan_quarantine_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy()

            # 1. Whitelist permission boundaries
            plugin, art_gen1, zip_gen1 = await h.register_and_upload(
                version="v1.0.0",
                main_source="print('gen1')\n",
            )
            await h.admin_conn.execute(
                "UPDATE market_plugins SET repo_version = 'v1.0.0' WHERE id = $1",
                plugin["id"],
            )

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as dev_client:
                dev_wl = await dev_client.patch(
                    f"/v1/plugins/{plugin['id']}/cdn",
                    json={"enabled": True, "whitelist": True},
                )
                assert dev_wl.status_code == 403, dev_wl.text
                assert dev_wl.json()["code"] == "cdn_whitelist_admin_only"

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                admin_other_wl = await admin_client.patch(
                    f"/v1/plugins/{plugin['id']}/cdn",
                    json={"enabled": True, "whitelist": True},
                )
                assert admin_other_wl.status_code == 403, admin_other_wl.text

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["core_admin"],
                trust_env=False,
                timeout=10.0,
            ) as core_client:
                core_other_wl = await core_client.patch(
                    f"/v1/plugins/{plugin['id']}/cdn",
                    json={"enabled": True, "whitelist": True},
                )
                assert core_other_wl.status_code == 403, core_other_wl.text
                assert core_other_wl.json()["code"] == "cdn_whitelist_admin_owner_required"

            # 2. Admin-owned plugin with whitelist enabled -> revoked -> falls back to normal external review
            wl_owner_login = "admin_wl_owner"
            wl_owner_gh_id = "888"
            wl_plugin_name = "astrbot_plugin_e2e_wl"
            wl_repo_url = f"https://github.com/{wl_owner_login}/{wl_plugin_name}"
            h.github_upstream.repositories[f"{wl_owner_login}/{wl_plugin_name}"] = {
                "id": 88801,
                "name": wl_plugin_name,
                "full_name": f"{wl_owner_login}/{wl_plugin_name}",
                "owner": {"id": int(wl_owner_gh_id), "login": wl_owner_login, "type": "User"},
                "private": False,
                "archived": False,
                "disabled": False,
                "default_branch": "main",
            }
            await h.admin_conn.execute(
                "UPDATE market_users SET github_id = $2 WHERE id = $1",
                h.admin_user["id"],
                wl_owner_gh_id,
            )
            cred_store = CredentialStore(h.worker_store, h.settings.oauth_credential_key)
            cred_ref = await cred_store.save_token_set(
                user_id=h.admin_user["id"],
                token_set=OAuthTokenSet(
                    provider="github",
                    access_token="tok-admin-wl",
                    expires_at=(datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                    provider_user_id=wl_owner_gh_id,
                    provider_login=wl_owner_login,
                ),
            )
            await h.worker_store.upsert_oauth_identity(
                h.admin_user["id"],
                provider="github",
                instance_url="https://github.com",
                provider_user_id=wl_owner_gh_id,
                provider_login=wl_owner_login,
                credential_ref=cred_ref,
            )

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                wl_sub = await admin_client.post(
                    "/v1/plugins/submissions",
                    json={
                        "name": wl_plugin_name,
                        "desc": "Admin whitelist plugin",
                        "author": wl_owner_login,
                        "repo": wl_repo_url,
                        "cdn_enabled": True,
                        "cdn_whitelist": True,
                        "repository_id": "88801",
                    },
                )
                assert wl_sub.status_code == 201, wl_sub.text
                wl_plugin = wl_sub.json()
                assert wl_plugin["cdn_whitelist"] is True

                # Revoke whitelist eligibility while keeping CDN enabled
                wl_off = await admin_client.patch(
                    f"/v1/plugins/{wl_plugin['id']}/cdn",
                    json={"enabled": True, "whitelist": False},
                )
                assert wl_off.status_code == 200, wl_off.text
                assert wl_off.json()["cdn_whitelist"] is False

                await h.admin_conn.execute(
                    "UPDATE market_plugins SET repo_version = 'v1.0.0' WHERE id = $1",
                    wl_plugin["id"],
                )
                wl_zip = _build_plugin_zip(
                    name=wl_plugin_name,
                    version="v1.0.0",
                    repo=wl_repo_url,
                    main_source="print('whitelist-revoked-fallback')\n",
                )
                wl_up = await admin_client.post(
                    f"/v1/plugins/{wl_plugin['id']}/artifacts/upload",
                    files={"file": ("plugin.zip", wl_zip, "application/zip")},
                )
                assert wl_up.status_code == 202, wl_up.text
                wl_art = wl_up.json()["artifact"]

            wl_jobs = await h.worker_repo.list_artifact_jobs(wl_art["id"])
            assert [j["type"] for j in wl_jobs] == [JobType.PRECHECK.value]
            wl_ext_req = await h.drive_to_dispatched(wl_art["id"])
            assert wl_ext_req["request_state"] == "active"
            wl_art_row = await h.worker_repo.get_artifact(wl_art["id"])
            assert wl_art_row is not None
            assert wl_art_row["publication_status"] == "unpublished"

            # Close wl_art external review cleanly
            await _complete_external_review_clean_pass(h, wl_art["id"])

            # 3. Close and reopen CDN -> an ordinary Git artifact keeps its non-CDN publication contract
            await _complete_external_review_clean_pass(h, art_gen1["id"])
            gen1_row = await h.worker_repo.get_artifact(art_gen1["id"])
            assert gen1_row is not None and gen1_row["review_status"] == "pending_review"
            g1 = int(gen1_row["cdn_generation"])

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as dev_client:
                cdn_off = await dev_client.patch(
                    f"/v1/plugins/{plugin['id']}/cdn",
                    json={"enabled": False},
                )
                assert cdn_off.status_code == 200, cdn_off.text
                assert cdn_off.json()["cdn_enabled"] is False

                cdn_on = await dev_client.patch(
                    f"/v1/plugins/{plugin['id']}/cdn",
                    json={"enabled": True},
                )
                assert cdn_on.status_code == 200, cdn_on.text
                assert cdn_on.json()["cdn_enabled"] is True
                g2 = int(cdn_on.json()["cdn_generation"])
                assert g2 > g1

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                stale_approve = await admin_client.post(
                    f"/v1/admin/artifacts/{art_gen1['id']}/review-action",
                    json={
                        "action": "manual_approve",
                        "reason": "普通 Git 制品不继承后续 CDN 代次",
                        "archive_sha256": art_gen1["archive_sha256"],
                        "confirmed": True,
                        "idempotency_key": "approve-stale-gen1",
                    },
                )
                assert stale_approve.status_code == 200, stale_approve.text
                stale_artifact = stale_approve.json()["artifact"]
                assert stale_artifact["review_status"] == "approved"
                stale_jobs = await h.worker_repo.list_artifact_jobs(art_gen1["id"])
                publish_jobs = [job for job in stale_jobs if job["type"] == JobType.PUBLISH.value]
                assert len(publish_jobs) == 1
                assert "cdn_generation" not in publish_jobs[0]["payload"]

            await h.run_jobs_until_idle()
            published_gen1 = await h.worker_repo.get_artifact(art_gen1["id"])
            assert published_gen1 is not None
            assert published_gen1["publication_status"] == "published"
            await h.admin_conn.execute(
                "UPDATE market_plugins SET repo_version = 'v1.0.1' WHERE id = $1",
                plugin["id"],
            )
            # A later ordinary upload after the CDN toggle completes external review and publishes normally
            _, art_gen2, zip_gen2 = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v1.0.1",
                main_source="print('gen2')\n",
                existing_plugin_id=plugin["id"],
            )
            assert zip_gen2 != zip_gen1
            await _complete_external_review_clean_pass(h, art_gen2["id"])
            art_gen2_pub = await _manual_approve_and_publish(
                h,
                art_gen2,
                reason="Approve G2 artifact",
                idempotency_key="approve-gen2",
            )
            pub_key_gen2 = str(art_gen2_pub["published_key"] or "")
            q_key_gen2 = str(art_gen2_pub["quarantine_key"] or "")
            assert pub_key_gen2
            assert q_key_gen2

            # 4. cleanup_orphan: removes unreferenced published_key only, preserves quarantine_key
            q_file_gen2 = tmp_path / "storage" / "quarantine" / q_key_gen2
            p_file_gen2 = tmp_path / "storage" / "published" / pub_key_gen2
            assert q_file_gen2.is_file()
            assert p_file_gen2.is_file()

            orphan_pub_key = build_published_key(
                author_id=str(plugin["owner_user_id"]),
                repo_name=PLUGIN_NAME,
                version="v9.9.9",
                plugin_name=PLUGIN_NAME,
                suffix="cafe1234",
            )
            await h.worker_storage.publish_if_absent(
                q_key_gen2,
                orphan_pub_key,
                art_gen2["archive_sha256"],
                expected_size_bytes=art_gen2["size_bytes"],
            )
            assert await h.worker_storage.stat_published(orphan_pub_key) is not None

            await h.worker_repo.enqueue_job(
                {
                    "artifact_id": art_gen2["id"],
                    "type": JobType.CLEANUP_ORPHAN.value,
                    "payload": {"published_key": orphan_pub_key},
                    "max_attempts": 3,
                    "idempotency_key": f"test-cleanup-orphan:{art_gen2['id']}",
                }
            )
            await h.run_jobs_until_idle()

            assert await h.worker_storage.stat_published(orphan_pub_key) is None
            assert q_file_gen2.is_file() and q_file_gen2.read_bytes() == zip_gen2
            assert p_file_gen2.is_file() and p_file_gen2.read_bytes() == zip_gen2

            # cleanup_orphan on an actively referenced published_key is a safe no-op
            assert await h.worker_repo.cleanup_orphan(
                art_gen2["id"], pub_key_gen2, h.worker_storage.revoke_published
            )
            assert p_file_gen2.is_file()
            assert q_file_gen2.is_file()

            # 5. cleanup_failed_quarantine_object: conservative retention vs zero-reference deletion
            await h.admin_conn.execute(
                "UPDATE market_plugins SET repo_version = 'v2.0.0' WHERE id = $1",
                plugin["id"],
            )
            _, art_v2, zip_v2 = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v2.0.0",
                main_source="print('v2-active-base')\n",
                existing_plugin_id=plugin["id"],
            )
            active_req = await h.drive_to_dispatched(art_v2["id"])
            assert active_req["request_state"] == "active"
            art_v2_db = await h.worker_repo.get_artifact(art_v2["id"])
            assert art_v2_db is not None
            q_key_v2 = str(art_v2_db["quarantine_key"] or "")
            assert q_key_v2
            q_file_v2 = tmp_path / "storage" / "quarantine" / q_key_v2
            assert q_file_v2.is_file()

            # Referenced by plugin_artifacts and active external_review_requests (current & base)
            assert (
                await cleanup_failed_quarantine_object(
                    repository=h.worker_repo,
                    storage=h.worker_storage,
                    quarantine_key=q_key_v2,
                    expected_sha256=art_v2["archive_sha256"],
                    exclude_artifact_id="nonexistent",
                )
                is False
            )
            assert q_file_v2.is_file() and q_file_v2.read_bytes() == zip_v2

            # Even excluding art_v2 itself, active external_review_requests retains current archive
            assert (
                await cleanup_failed_quarantine_object(
                    repository=h.worker_repo,
                    storage=h.worker_storage,
                    quarantine_key=q_key_v2,
                    expected_sha256=art_v2["archive_sha256"],
                    exclude_artifact_id=art_v2["id"],
                )
                is False
            )
            assert q_file_v2.is_file()

            # Base package (art_gen2) referenced by active external_review_requests is also retained
            assert (
                await cleanup_failed_quarantine_object(
                    repository=h.worker_repo,
                    storage=h.worker_storage,
                    quarantine_key=q_key_gen2,
                    expected_sha256=art_gen2["archive_sha256"],
                    exclude_artifact_id=art_gen2["id"],
                )
                is False
            )
            assert q_file_gen2.is_file()

            # Zero-reference orphan quarantine object is deleted and returns True
            orphan_q_bytes = _build_plugin_zip(
                version="v9.9.9",
                main_source="print('zero-ref-orphan')\n",
            )
            orphan_q_sha = hashlib.sha256(orphan_q_bytes).hexdigest()
            orphan_q_key = f"artifacts/orphan-{uuid.uuid4().hex[:8]}/source.zip"
            await h.worker_storage.put_quarantine(
                _byte_stream(orphan_q_bytes),
                orphan_q_key,
                max_bytes=1024 * 1024,
                expected_sha256=orphan_q_sha,
            )
            orphan_q_file = tmp_path / "storage" / "quarantine" / orphan_q_key
            assert orphan_q_file.is_file()

            await h.admin_conn.execute(
                """INSERT INTO author_rereview_requests (
                       id, actor_id, request_key, plugin_id, target_id, listing_version,
                       listing_version_updated_at, state
                   ) VALUES ('unrelated', $1, $2, $3, $4, 'v2.0.0', now(), 'fetching')""",
                h.developer_user["id"],
                uuid.uuid4(),
                plugin["id"],
                art_v2["id"],
            )
            deleted = await cleanup_failed_quarantine_object(
                repository=h.worker_repo,
                storage=h.worker_storage,
                quarantine_key=orphan_q_key,
                expected_sha256=orphan_q_sha,
                exclude_artifact_id="nonexistent",
            )
            assert deleted is True
            assert not orphan_q_file.exists()

            # Clean up active object record state consistency
            rec = await h.worker_storage_manager.repository.find_active_object_by_purpose_and_key(
                purpose=StoragePurpose.ARTIFACT_QUARANTINE,
                key=orphan_q_key,
            )
            assert rec is None

    asyncio.run(scenario())
