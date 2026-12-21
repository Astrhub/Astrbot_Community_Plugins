"""End-to-end acceptance tests (Group 4A) for RBAC, self-approval, policy migration, rereview modes, and precheck suffixes."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import httpx
import pytest

from app.artifacts.policy import review_policy_sha256
from external_review_peer import build_outcome_report
from test_external_review_e2e_protocol import (
    GITHUB_APP_ID,
    HAS_PG_AND_REDIS,
    ORG_ID,
    OWNER_LOGIN,
    PLUGIN_NAME,
    SECOND_INSTALLATION_ID,
    SECOND_PLUGIN_NAME,
    SECOND_REPO_ID,
    _build_plugin_zip,
    _retired_clamav_policy_payload,
    _wall_ts,
    open_e2e_harness,
)

pytestmark = pytest.mark.skipif(
    not HAS_PG_AND_REDIS,
    reason="Set ASTRBOT_TEST_DATABASE_URL and ASTRBOT_TEST_REDIS_URL to run external review E2E tests",
)


def test_e2e_roles_self_approval_and_core_admin_policy_migration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            active_policy = await h.activate_compatible_policy()

            plugin, art, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v1.0.0",
                main_source="print('rbac and policy migration')\n",
            )
            art_req = await h.drive_to_dispatched(art["id"])
            assert art_req["phase"] == "queued"

            # 1. Unprivileged user cannot read private artifact detail, trigger admin review, or migrate policy.
            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["user"],
                trust_env=False,
                timeout=10.0,
            ) as user_client:
                assert (await user_client.get(f"/v1/artifacts/{art['id']}")).status_code == 403
                assert (
                    await user_client.post(
                        f"/v1/admin/artifacts/{art['id']}/review-action",
                        json={
                            "action": "comment",
                            "reason": "unauthorized comment",
                            "archive_sha256": art["archive_sha256"],
                            "confirmed": True,
                            "idempotency_key": f"user-comment-{uuid.uuid4().hex}",
                        },
                    )
                ).status_code == 403
                assert (
                    await user_client.post(
                        f"/v1/core-admin/artifacts/{art['id']}/migrate-policy",
                        json={
                            "target_policy_id": active_policy["id"],
                            "reason": "unauthorized migrate",
                            "idempotency_key": f"user-mig-{uuid.uuid4().hex}",
                        },
                    )
                ).status_code == 403

            # 2. Active collaborator grant allows regular_user to inspect artifact, but not perform admin review.
            user_grant_id = f"grant_{uuid.uuid4().hex[:12]}"
            await h.admin_conn.execute(
                """
                INSERT INTO plugin_management_grants (
                    id, owner_user_id, grantee_user_id, scope, status, note, expires_at, accepted_at
                )
                VALUES ($1, $2, $3, 'selected', 'active', 'collab', now() + interval '30 days', now())
                """,
                user_grant_id,
                h.developer_user["id"],
                h.regular_user["id"],
            )
            await h.admin_conn.execute(
                "INSERT INTO plugin_management_grant_plugins (grant_id, plugin_id) VALUES ($1, $2)",
                user_grant_id,
                plugin["id"],
            )

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["user"],
                trust_env=False,
                timeout=10.0,
            ) as collab_client:
                detail_ok = await collab_client.get(f"/v1/artifacts/{art['id']}")
                assert detail_ok.status_code == 200, detail_ok.text
                assert detail_ok.json()["artifact"]["id"] == art["id"]

                admin_forbidden = await collab_client.post(
                    f"/v1/admin/artifacts/{art['id']}/review-action",
                    json={
                        "action": "manual_approve",
                        "reason": "collaborator cannot approve",
                        "archive_sha256": art["archive_sha256"],
                        "confirmed": True,
                        "idempotency_key": f"collab-approve-{uuid.uuid4().hex}",
                    },
                )
                assert admin_forbidden.status_code == 403

            # 3. Admin with collaborator grant on the plugin is blocked from self-approval and core-admin migration.
            admin_grant_id = f"grant_{uuid.uuid4().hex[:12]}"
            await h.admin_conn.execute(
                """
                INSERT INTO plugin_management_grants (
                    id, owner_user_id, grantee_user_id, scope, status, note, expires_at, accepted_at
                )
                VALUES ($1, $2, $3, 'selected', 'active', 'collab', now() + interval '30 days', now())
                """,
                admin_grant_id,
                h.developer_user["id"],
                h.admin_user["id"],
            )
            await h.admin_conn.execute(
                "INSERT INTO plugin_management_grant_plugins (grant_id, plugin_id) VALUES ($1, $2)",
                admin_grant_id,
                plugin["id"],
            )

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                self_approve = await admin_client.post(
                    f"/v1/admin/artifacts/{art['id']}/review-action",
                    json={
                        "action": "manual_approve",
                        "reason": "admin collaborator self approve",
                        "archive_sha256": art["archive_sha256"],
                        "confirmed": True,
                        "idempotency_key": f"admin-self-approve-{uuid.uuid4().hex}",
                    },
                )
                assert self_approve.status_code == 403, self_approve.text
                assert self_approve.json()["code"] == "self_approval_forbidden"

                mig_forbidden = await admin_client.post(
                    f"/v1/core-admin/artifacts/{art['id']}/migrate-policy",
                    json={
                        "target_policy_id": active_policy["id"],
                        "reason": "normal admin cannot migrate policy",
                        "idempotency_key": f"admin-mig-{uuid.uuid4().hex}",
                    },
                )
                assert mig_forbidden.status_code == 403
                assert set(mig_forbidden.headers.get_list("cache-control", split_commas=True)) == {
                    "private",
                    "no-store",
                }

            # 4. Retired ClamAV+LLM policy snapshot incompatibility & core-admin migration.
            retired_policy = _retired_clamav_policy_payload()
            retired_sha = review_policy_sha256(retired_policy)
            await h.admin_conn.execute(
                """
                INSERT INTO review_policies (
                    id, version, schema_version, status, is_default,
                    policy, policy_sha256, created_by_nickname,
                    validation_summary, validated_at, activated_at, retired_at
                )
                VALUES (
                    'policy-legacy-clamav', 'policy-legacy-v1', '1', 'retired', false,
                    $1::jsonb, $2, 'e2e_core',
                    '{"valid":true,"issues":[]}'::jsonb, now(), now(), now()
                )
                """,
                retired_policy,
                retired_sha,
            )

            # Seed a second non-terminal artifact in pending_review (no active external request)
            # bound to the retired policy so retry_review directly checks policy compatibility.
            _, art_pending, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v1.0.1",
                main_source="print('pending incompatible')\n",
                existing_plugin_id=plugin["id"],
            )
            pending_req = await h.drive_to_dispatched(art_pending["id"])
            pending_peer_state = h.peer.get_request_state(pending_req["request_id"])
            assert pending_peer_state is not None
            cb_pending = await h.peer.send_callback(
                build_outcome_report(
                    "clean_pass",
                    request=pending_peer_state.request,
                    sequence=2,
                    now=h.clock.now(),
                ),
                request_id=pending_req["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_pending.status_code == 200, cb_pending.text
            await h.run_jobs_until_idle()
            pending_row = await h.worker_repo.get_artifact(art_pending["id"])
            assert pending_row is not None and pending_row["review_status"] == "pending_review"

            await h.admin_conn.execute(
                "UPDATE plugin_artifacts SET policy_version_id = 'policy-legacy-clamav' WHERE id = ANY($1::text[])",
                [art["id"], art_pending["id"]],
            )

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                preview_active = await admin_client.get(
                    f"/v1/admin/artifacts/{art['id']}/retry-review-preview"
                )
                assert preview_active.status_code == 200, preview_active.text
                assert preview_active.json()["policy_compatible"] is False

                detail_active = await admin_client.get(f"/v1/artifacts/{art['id']}")
                assert detail_active.status_code == 200, detail_active.text
                assert detail_active.json()["policy_compatible"] is False
                assert detail_active.json()["incompatible_stages"]

                preview_pending = await admin_client.get(
                    f"/v1/admin/artifacts/{art_pending['id']}/retry-review-preview"
                )
                assert preview_pending.status_code == 200, preview_pending.text
                assert preview_pending.json()["policy_compatible"] is False

                retry_incompat = await admin_client.post(
                    f"/v1/admin/artifacts/{art_pending['id']}/review-action",
                    json={
                        "action": "retry_review",
                        "reason": "retry on incompatible policy must fail",
                        "archive_sha256": art_pending["archive_sha256"],
                        "confirmed": True,
                        "idempotency_key": f"retry-incompat-{uuid.uuid4().hex}",
                    },
                )
                assert retry_incompat.status_code == 409, retry_incompat.text
                assert retry_incompat.json()["code"] == "artifact_policy_incompatible"

            jobs_before_migrate = await h.admin_conn.fetchval(
                "SELECT count(*) FROM artifact_jobs WHERE artifact_id = $1",
                art["id"],
            )

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["core_admin"],
                trust_env=False,
                timeout=10.0,
            ) as core_client:
                migrated = await core_client.post(
                    f"/v1/core-admin/artifacts/{art['id']}/migrate-policy",
                    json={
                        "target_policy_id": active_policy["id"],
                        "reason": "Migrate from retired ClamAV/LLM policy",
                        "idempotency_key": f"core-mig-{uuid.uuid4().hex}",
                    },
                )
                assert migrated.status_code == 200, migrated.text
                assert set(migrated.headers.get_list("cache-control", split_commas=True)) == {
                    "private",
                    "no-store",
                }
                assert migrated.json()["artifact"]["policy_version_id"] == active_policy["id"]

                decisions = await h.worker_repo.list_review_decisions(art["id"])
                migrate_decisions = [d for d in decisions if d.get("action") == "policy_migrate"]
                assert len(migrate_decisions) == 1
                mig_meta = migrate_decisions[0]["metadata"]["policy_migration"]
                assert mig_meta["from_policy_version_id"] == "policy-legacy-clamav"
                assert mig_meta["from_policy_sha256"] == retired_sha
                assert mig_meta["to_policy_version_id"] == active_policy["id"]
                assert mig_meta["to_policy_sha256"] == active_policy["policy_sha256"]

                closed_req = await h.worker_repo.get_external_review_request(art_req["request_id"])
                assert closed_req is not None and closed_req["request_state"] != "active"

                jobs_after_migrate = await h.admin_conn.fetchval(
                    "SELECT count(*) FROM artifact_jobs WHERE artifact_id = $1",
                    art["id"],
                )
                assert jobs_after_migrate == jobs_before_migrate

                # 5. Subsequent retry_review by core_admin (non-owner/non-collaborator) succeeds,
                #    dispatches to external peer, and completes routing on clean_pass.
                retry_ok = await core_client.post(
                    f"/v1/admin/artifacts/{art['id']}/review-action",
                    json={
                        "action": "retry_review",
                        "reason": "Retry after migrating to compatible policy",
                        "archive_sha256": art["archive_sha256"],
                        "confirmed": True,
                        "idempotency_key": f"retry-ok-{uuid.uuid4().hex}",
                    },
                )
                assert retry_ok.status_code == 200, retry_ok.text
                assert retry_ok.json()["artifact"]["review_status"] == "scanning"

            new_req = await h.drive_to_dispatched(art["id"])
            assert new_req["request_id"] != art_req["request_id"]
            assert new_req["phase"] == "queued"

            new_peer_state = h.peer.get_request_state(new_req["request_id"])
            assert new_peer_state is not None
            cb_clean = await h.peer.send_callback(
                build_outcome_report(
                    "clean_pass",
                    request=new_peer_state.request,
                    sequence=2,
                    now=h.clock.now(),
                ),
                request_id=new_req["request_id"],
                attempt=new_req["attempt"],
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_clean.status_code == 200, cb_clean.text
            assert cb_clean.json()["applied"] is True

            await h.run_jobs_until_idle()
            routed = await h.worker_repo.get_artifact(art["id"])
            assert routed is not None and routed["review_status"] == "pending_review"

    asyncio.run(scenario())


def test_e2e_author_rereview_modes_precheck_suffixes_idempotency_and_quota(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy()

            # 1. Precheck suffix rules: .wasm is rejected, .pth and .cfg are indexed as text.
            plugin, wasm_art, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v1.0.0",
                extra_files={"native.wasm": b"\x00asm\x01\x00\x00\x00"},
            )
            await h.run_jobs_until_idle()
            rejected_wasm = await h.worker_repo.get_artifact(wasm_art["id"])
            assert rejected_wasm is not None
            assert rejected_wasm["review_status"] == "rejected"
            assert rejected_wasm["rejection_code"] == "native_binary_not_supported"

            _, zip_art, zip_bytes = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v1.1.0",
                existing_plugin_id=plugin["id"],
                extra_files={
                    "hook.pth": "import os\n",
                    "settings.cfg": "[app]\nmode=1\n",
                },
            )
            req1 = await h.drive_to_dispatched(zip_art["id"])
            assert req1["phase"] == "queued"

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as dev_client:
                files_resp = await dev_client.get(f"/v1/artifacts/{zip_art['id']}/files")
                assert files_resp.status_code == 200, files_resp.text
                files_by_path = {item["path"]: item for item in files_resp.json()["items"]}
                assert files_by_path["hook.pth"]["is_text"] is True
                assert files_by_path["settings.cfg"]["is_text"] is True

                # 2. Manual ZIP rereview modes: missing mode or git_refresh -> 400 invalid_rereview_mode.
                peer_state1 = h.peer.get_request_state(req1["request_id"])
                assert peer_state1 is not None
                old_download_path = peer_state1.request.source.download_path
                old_row = await h.worker_repo.get_artifact(zip_art["id"])
                assert old_row is not None
                old_quarantine_key = str(old_row["quarantine_key"])
                plugin_before = await h.worker_store.get_plugin(plugin["id"])
                assert plugin_before is not None

                missing_mode = await dev_client.post(
                    f"/v1/artifacts/{zip_art['id']}/author-rereview",
                    json={"idempotency_key": str(uuid.uuid4())},
                )
                assert missing_mode.status_code == 400, missing_mode.text
                assert missing_mode.json()["code"] == "invalid_rereview_mode"

                git_mode_on_zip = await dev_client.post(
                    f"/v1/artifacts/{zip_art['id']}/author-rereview",
                    json={"idempotency_key": str(uuid.uuid4()), "mode": "git_refresh"},
                )
                assert git_mode_on_zip.status_code == 400, git_mode_on_zip.text
                assert git_mode_on_zip.json()["code"] == "invalid_rereview_mode"

                # 2a. Explicit mode="reuse_existing" while same target is already in progress merges
                #     without withdrawing the active candidate or closing its active external request.
                uuid_merge = str(uuid.uuid4())
                merge_resp = await dev_client.post(
                    f"/v1/artifacts/{zip_art['id']}/author-rereview",
                    json={"idempotency_key": uuid_merge, "mode": "reuse_existing"},
                )
                assert merge_resp.status_code == 202, merge_resp.text
                merge_data = merge_resp.json()
                assert merge_data["mode"] == "reuse_existing"
                assert merge_data["outcome"] == "merged"
                assert merge_data["artifact_id"] == zip_art["id"]
                assert merge_data["source_commit_sha"] == ""
                assert (
                    await h.peer.download_archive(
                        old_download_path,
                        timestamp_override=_wall_ts(),
                    )
                ).status_code == 200

                # 2b. Upload mode="upload_new" with new v1.2.0 ZIP supersedes the active candidate,
                #     creates a new quarantine object, withdraws old candidate, immediately closes its
                #     active external request (download -> 410), and does NOT call accept_observation.
                uuid2 = str(uuid.uuid4())
                v120_zip = _build_plugin_zip(
                    name=PLUGIN_NAME,
                    version="v1.2.0",
                    repo=plugin["repo"],
                    main_source="print('v1.2.0')\n",
                )
                upload_v120 = await dev_client.post(
                    f"/v1/plugins/{plugin['id']}/artifacts/upload",
                    data={
                        "mode": "upload_new",
                        "target_artifact_id": zip_art["id"],
                        "idempotency_key": uuid2,
                    },
                    files={"file": ("plugin-v1.2.0.zip", v120_zip, "application/zip")},
                )
                assert upload_v120.status_code == 202, upload_v120.text
                v120_data = upload_v120.json()
                assert v120_data["mode"] == "upload_new"
                assert v120_data["outcome"] == "new_candidate"
                assert v120_data["normalized_version"] == "1.2.0"
                assert v120_data["source_commit_sha"] == ""
                v120_id = v120_data["artifact_id"]
                v120_row = await h.worker_repo.get_artifact(v120_id)
                assert v120_row is not None
                assert v120_row["quarantine_key"] != old_quarantine_key
                assert (tmp_path / "storage" / "quarantine" / old_quarantine_key).is_file()
                assert (tmp_path / "storage" / "quarantine" / v120_row["quarantine_key"]).is_file()

                withdrawn_old = await h.worker_repo.get_artifact(zip_art["id"])
                assert withdrawn_old is not None and withdrawn_old["review_status"] == "withdrawn"
                closed_req1 = await h.worker_repo.get_external_review_request(req1["request_id"])
                assert closed_req1 is not None and closed_req1["request_state"] != "active"

                dl_after_rereview = await h.peer.download_archive(
                    old_download_path,
                    timestamp_override=_wall_ts(),
                )
                assert dl_after_rereview.status_code == 410

                plugin_after_upload = await h.worker_store.get_plugin(plugin["id"])
                assert plugin_after_upload is not None
                assert plugin_after_upload["repo_version"] == plugin_before["repo_version"]
                assert (
                    plugin_after_upload["version_updated_at"] == plugin_before["version_updated_at"]
                )

                # Drive v1.2.0 through external review to pending_review (no longer in progress).
                req_v120 = await h.drive_to_dispatched(v120_id)
                st_v120 = h.peer.get_request_state(req_v120["request_id"])
                assert st_v120 is not None
                cb_v120 = await h.peer.send_callback(
                    build_outcome_report(
                        "clean_pass",
                        request=st_v120.request,
                        sequence=2,
                        now=h.clock.now(),
                    ),
                    request_id=req_v120["request_id"],
                    attempt=1,
                    sequence=2,
                    timestamp_override=_wall_ts(),
                )
                assert cb_v120.status_code == 200, cb_v120.text
                await h.run_jobs_until_idle()
                v120_pending = await h.worker_repo.get_artifact(v120_id)
                assert (
                    v120_pending is not None and v120_pending["review_status"] == "pending_review"
                )

                # Request changes on v1.2.0 so it leaves in-progress/pending_review state, then
                # explicit mode="reuse_existing" creates a new candidate reusing archive_root_id &
                # quarantine_key, withdraws old candidate, and does NOT call accept_observation.
                async with httpx.AsyncClient(
                    base_url=h.market.base_url,
                    cookies=h.cookies["admin"],
                    trust_env=False,
                    timeout=10.0,
                ) as admin_client:
                    rc_v120 = await admin_client.post(
                        f"/v1/admin/artifacts/{v120_id}/request-changes",
                        json={
                            "reason": "Need recheck on v1.2.0",
                            "idempotency_key": f"rc-{uuid.uuid4().hex}",
                        },
                    )
                    assert rc_v120.status_code == 200, rc_v120.text

                uuid1 = str(uuid.uuid4())
                reuse_resp = await dev_client.post(
                    f"/v1/artifacts/{v120_id}/author-rereview",
                    json={"idempotency_key": uuid1, "mode": "reuse_existing"},
                )
                assert reuse_resp.status_code == 202, reuse_resp.text
                reuse_data = reuse_resp.json()
                assert reuse_data["mode"] == "reuse_existing"
                assert reuse_data["outcome"] == "rescanned"
                assert reuse_data["source_commit_sha"] == ""
                reuse_id = reuse_data["artifact_id"]
                assert reuse_id != v120_id
                reused_row = await h.worker_repo.get_artifact(reuse_id)
                assert reused_row is not None
                assert reused_row["archive_root_id"] == v120_id
                assert reused_row["quarantine_key"] == v120_row["quarantine_key"]
                v120_withdrawn = await h.worker_repo.get_artifact(v120_id)
                assert v120_withdrawn is not None and v120_withdrawn["review_status"] == "withdrawn"

                # Drive reused candidate through review & request-changes, then verify upload_new
                # with identical bytes deduplicates on archive_root_id / quarantine_key without overwriting.
                req_reuse = await h.drive_to_dispatched(reuse_id)
                st_reuse = h.peer.get_request_state(req_reuse["request_id"])
                assert st_reuse is not None
                cb_reuse = await h.peer.send_callback(
                    build_outcome_report(
                        "clean_pass",
                        request=st_reuse.request,
                        sequence=2,
                        now=h.clock.now(),
                    ),
                    request_id=req_reuse["request_id"],
                    attempt=req_reuse["attempt"],
                    sequence=2,
                    timestamp_override=_wall_ts(),
                )
                assert cb_reuse.status_code == 200, cb_reuse.text
                await h.run_jobs_until_idle()
                async with httpx.AsyncClient(
                    base_url=h.market.base_url,
                    cookies=h.cookies["admin"],
                    trust_env=False,
                    timeout=10.0,
                ) as admin_client:
                    rc_reuse = await admin_client.post(
                        f"/v1/admin/artifacts/{reuse_id}/request-changes",
                        json={
                            "reason": "Need recheck on reused candidate",
                            "idempotency_key": f"rc-{uuid.uuid4().hex}",
                        },
                    )
                    assert rc_reuse.status_code == 200, rc_reuse.text

                uuid3 = str(uuid.uuid4())
                upload_same = await dev_client.post(
                    f"/v1/plugins/{plugin['id']}/artifacts/upload",
                    data={
                        "mode": "upload_new",
                        "target_artifact_id": reuse_id,
                        "idempotency_key": uuid3,
                    },
                    files={"file": ("plugin-v1.2.0.zip", v120_zip, "application/zip")},
                )
                assert upload_same.status_code == 202, upload_same.text
                same_data = upload_same.json()
                assert same_data["mode"] == "upload_new"
                assert same_data["outcome"] == "rescanned"
                next_target_id = same_data["artifact_id"]
                same_row = await h.worker_repo.get_artifact(next_target_id)
                assert same_row is not None
                assert same_row["archive_root_id"] == v120_id
                assert same_row["quarantine_key"] == v120_row["quarantine_key"]
                assert (tmp_path / "storage" / "quarantine" / v120_row["quarantine_key"]).is_file()

                # 3. Git source target rereview: second plugin with GitHub App installation + github artifact.
                await h.worker_store.upsert_github_app_installation(
                    {
                        "installation_id": SECOND_INSTALLATION_ID,
                        "app_id": GITHUB_APP_ID,
                        "account_id": ORG_ID,
                        "account_login": OWNER_LOGIN,
                        "account_type": "Organization",
                        "linked_user_id": h.developer_user["id"],
                        "installed_by_github_id": "205",
                        "installed_by_github_login": "org-maintainer",
                        "repository_selection": "selected",
                        "status": "active",
                        "permissions": {"contents": "read"},
                    },
                    repos=[
                        {
                            "installation_id": SECOND_INSTALLATION_ID,
                            "repo_external_id": SECOND_REPO_ID,
                            "normalized_repo": f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                            "repo_url": f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                            "full_name": f"{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                            "owner_id": ORG_ID,
                            "owner_login": OWNER_LOGIN,
                            "is_private": False,
                            "is_archived": False,
                            "active": True,
                        }
                    ],
                )
                reg2 = await dev_client.post(
                    "/v1/plugins/registrations",
                    json={
                        "name": SECOND_PLUGIN_NAME,
                        "display_name": "E2E Git Demo",
                        "desc": "E2E git source plugin",
                        "author": OWNER_LOGIN,
                        "repo": f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                        "tags": [],
                        "category": "other",
                    },
                )
                assert reg2.status_code == 200, reg2.text
                second_plugin = reg2.json()["plugin"]

                gh_sub = await dev_client.post(
                    f"/v1/plugins/{second_plugin['id']}/artifacts/github",
                    json={},
                )
                assert gh_sub.status_code == 202, gh_sub.text
                git_art = gh_sub.json()["artifact"]
                assert git_art["source_type"] == "github"

                reuse_on_git = await dev_client.post(
                    f"/v1/artifacts/{git_art['id']}/author-rereview",
                    json={"idempotency_key": str(uuid.uuid4()), "mode": "reuse_existing"},
                )
                assert reuse_on_git.status_code == 400, reuse_on_git.text
                assert reuse_on_git.json()["code"] == "invalid_rereview_mode"

                h.github_upstream.set_release(
                    "v2.0.0",
                    "2" * 40,
                    main_source="print('git v2')\n",
                )
                uuid4 = str(uuid.uuid4())
                git_refresh_resp = await dev_client.post(
                    f"/v1/artifacts/{git_art['id']}/author-rereview",
                    json={"idempotency_key": uuid4},
                )
                assert git_refresh_resp.status_code == 202, git_refresh_resp.text
                git_refresh_data = git_refresh_resp.json()
                assert git_refresh_data["mode"] == "git_refresh"
                assert git_refresh_data["outcome"] == "new_candidate"
                assert git_refresh_data["normalized_version"] == "2.0.0"
                assert git_refresh_data["source_commit_sha"] == "2" * 40
                git_v2_id = git_refresh_data["artifact_id"]

                # 4. Shared idempotency across modes & plugins, conflict (409), and 5/3600s quota (429).
                # Requests so far: uuid_merge (1), uuid2 (2), uuid1 (3), uuid3 (4), uuid4 (5) = 5 total.
                count_before_replay = await h.admin_conn.fetchval(
                    "SELECT count(*) FROM author_rereview_requests WHERE actor_id = $1",
                    h.developer_user["id"],
                )
                assert count_before_replay == 5

                replay_git = await dev_client.post(
                    f"/v1/artifacts/{git_art['id']}/author-rereview",
                    json={"idempotency_key": uuid4},
                )
                assert replay_git.status_code == 202, replay_git.text
                assert replay_git.json() == git_refresh_data

                replay_upload = await dev_client.post(
                    f"/v1/plugins/{plugin['id']}/artifacts/upload",
                    data={
                        "mode": "upload_new",
                        "target_artifact_id": reuse_id,
                        "idempotency_key": uuid3,
                    },
                    files={"file": ("plugin-v1.2.0.zip", v120_zip, "application/zip")},
                )
                assert replay_upload.status_code == 202, replay_upload.text
                assert replay_upload.json()["artifact_id"] == next_target_id

                assert (
                    await h.admin_conn.fetchval(
                        "SELECT count(*) FROM author_rereview_requests WHERE actor_id = $1",
                        h.developer_user["id"],
                    )
                    == count_before_replay
                )

                # Same (actor_id, request_key) with changed target -> 409
                conflict_target = await dev_client.post(
                    f"/v1/artifacts/{next_target_id}/author-rereview",
                    json={"idempotency_key": uuid4, "mode": "reuse_existing"},
                )
                assert conflict_target.status_code == 409, conflict_target.text
                assert conflict_target.json()["code"] == "idempotency_key_conflict"

                # Same (actor_id, request_key) with changed mode -> 409
                conflict_mode = await dev_client.post(
                    f"/v1/plugins/{plugin['id']}/artifacts/upload",
                    data={
                        "mode": "upload_new",
                        "target_artifact_id": v120_id,
                        "idempotency_key": uuid1,
                    },
                    files={"file": ("plugin-v1.2.0.zip", v120_zip, "application/zip")},
                )
                assert conflict_mode.status_code == 409, conflict_mode.text
                assert conflict_mode.json()["code"] == "idempotency_key_conflict"

                # Same (actor_id, request_key) with changed archive digest -> 409
                v121_zip = _build_plugin_zip(
                    name=PLUGIN_NAME,
                    version="v1.2.1",
                    repo=plugin["repo"],
                    main_source="print('v1.2.1')\n",
                )
                conflict_digest = await dev_client.post(
                    f"/v1/plugins/{plugin['id']}/artifacts/upload",
                    data={
                        "mode": "upload_new",
                        "target_artifact_id": reuse_id,
                        "idempotency_key": uuid3,
                    },
                    files={"file": ("plugin-v1.2.1.zip", v121_zip, "application/zip")},
                )
                assert conflict_digest.status_code == 409, conflict_digest.text
                assert conflict_digest.json()["code"] == "idempotency_key_conflict"

                # 6th rereview within rolling 3600s across plugins returns 429 + Retry-After.
                h.github_upstream.set_release(
                    "v2.1.0",
                    "3" * 40,
                    main_source="print('git v2.1')\n",
                )
                sixth_resp = await dev_client.post(
                    f"/v1/artifacts/{git_v2_id}/author-rereview",
                    json={"idempotency_key": str(uuid.uuid4())},
                )
                assert sixth_resp.status_code == 429, sixth_resp.text
                assert sixth_resp.json()["code"] == "rereview_rate_limited"
                retry_after = sixth_resp.headers.get("retry-after")
                assert retry_after is not None and int(retry_after) > 0

    asyncio.run(scenario())
