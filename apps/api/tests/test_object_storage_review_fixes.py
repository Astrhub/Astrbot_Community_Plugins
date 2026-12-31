"""Regression tests covering all PR #77 review findings (P1-1..P1-5 and P2-1..P2-3)."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.artifacts.storage import create_artifact_storage
from app.config import load_settings
from app.object_storage import (
    ImgBedObjectStorageDriver,
    LocalFilesystemDriver,
    ObjectStorageService,
    create_object_storage_repository,
    ObjectStorageError,
    StorageBackend,
    StorageBinding,
    StorageMigration,
    StorageMigrationItem,
    StorageMigrationItemStatus,
    StorageProfile,
    StorageManager,
    StorageObjectRecord,
    StorageObjectStatus,
    StorageProfileStatus,
    StoragePurpose,
)
from app.object_storage.models import StorageMigrationStatus
from app.store import InMemoryMarketStore, LocalFileMarketStore

from tests.support.storage_client import create_storage_app, storage_client

pytestmark = pytest.mark.unit


@pytest.fixture
def clients() -> Iterator[ExitStack]:
    with ExitStack() as stack:
        yield stack


def _make_app(
    clients: ExitStack,
    *,
    manual_migrations: bool = False,
    store: InMemoryMarketStore | None = None,
    env: dict[str, str] | None = None,
    imgbed_servers: dict[str, httpx.AsyncBaseTransport] | None = None,
) -> tuple[TestClient, FastAPI]:
    app = create_storage_app("review-fixes-master-key-123456", store=store, env=env)
    if imgbed_servers is not None:
        app.state.storage_manager._imgbed_client_factory = lambda profile, _cfg: httpx.AsyncClient(
            transport=imgbed_servers[profile.id]
        )
    client = clients.enter_context(storage_client(app, manual_migrations=manual_migrations))
    login = client.post(
        "/v1/auth/internal/login",
        json={"username": "coreadmin", "password": "corepass123"},
    )
    assert login.status_code == 200
    return client, app


async def _single_chunk(data: bytes) -> AsyncIterator[bytes]:
    yield data


def test_p1_1_legacy_upgrade_backfills_existing_files_and_keeps_unmigrated_reads_working(
    tmp_path: Path,
    clients: ExitStack,
) -> None:
    """P1-1: Pre-existing legacy disk files backfill on startup, stay readable before migration, and migrate cleanly."""
    legacy_root = tmp_path / "legacy-artifacts"
    q_file = legacy_root / "quarantine" / "artifacts" / "art-old" / "source.zip"
    c_file = legacy_root / "content" / "artifacts" / "art-old" / "files" / "f1.txt"
    p_file = legacy_root / "published" / "alice" / "old" / "1.0.0" / "old-1.0.0-11223344.zip"
    for path, content in (
        (q_file, b"PK\x03\x04LEGACY-QUARANTINE-BYTES"),
        (c_file, b"print('legacy scanned text')\n"),
        (p_file, b"PK\x03\x04LEGACY-PUBLISHED-ZIP-BYTES"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    client, app = _make_app(
        clients,
        manual_migrations=True,
        env={
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_STORAGE_BACKEND": "local",
            "ARTIFACT_LOCAL_ROOT": str(legacy_root),
            "ARTIFACT_CDN_BASE_URL": "https://plugins.eloina.cn/packages",
        },
    )
    manager: StorageManager = app.state.storage_manager
    assert client.portal is not None

    # Startup backfills all three legacy objects into market_storage_objects.
    profiles_res = client.get("/v1/admin/storage/profiles")
    assert profiles_res.status_code == 200

    async def verify_backfill() -> None:
        objs = await manager.repository.list_objects(status=StorageObjectStatus.ACTIVE)
        by_locator = {(o.purpose, o.namespace, o.key): o for o in objs}
        q_rec = by_locator[
            (StoragePurpose.ARTIFACT_QUARANTINE, "quarantine", "artifacts/art-old/source.zip")
        ]
        c_rec = by_locator[
            (StoragePurpose.ARTIFACT_QUARANTINE, "content", "artifacts/art-old/files/f1.txt")
        ]
        p_rec = by_locator[
            (
                StoragePurpose.ARTIFACT_PUBLISHED,
                "",
                "alice/old/1.0.0/old-1.0.0-11223344.zip",
            )
        ]
        assert q_rec.sha256 == hashlib.sha256(b"PK\x03\x04LEGACY-QUARANTINE-BYTES").hexdigest()
        assert c_rec.sha256 == hashlib.sha256(b"print('legacy scanned text')\n").hexdigest()
        assert p_rec.sha256 == hashlib.sha256(b"PK\x03\x04LEGACY-PUBLISHED-ZIP-BYTES").hexdigest()

    client.portal.call(verify_backfill)

    # Historical /packages URL is immediately readable even before switching profiles.
    hist_before = client.get("/packages/alice/old/1.0.0/old-1.0.0-11223344.zip")
    assert hist_before.status_code == 200
    assert hist_before.content == b"PK\x03\x04LEGACY-PUBLISHED-ZIP-BYTES"

    # Create target SQLite profiles for quarantine & published.
    for pid, db_name in (("sqlite-q", "q.sqlite3"), ("sqlite-pub", "pub.sqlite3")):
        res = client.post(
            "/v1/admin/storage/profiles",
            json={
                "id": pid,
                "name": pid,
                "backend": "local",
                "config": {"mode": "sqlite", "db_path": str(tmp_path / db_name)},
            },
        )
        assert res.status_code == 201, res.text

    # Switch quarantine WITHOUT running migration yet -> ArtifactStorage facade STILL reads unmigrated files from legacy!
    rebind_q = client.put(
        "/v1/admin/storage/bindings/artifact-quarantine",
        json={"profile_id": "sqlite-q", "run_immediately": False},
    )
    assert rebind_q.status_code == 200, rebind_q.text
    assert rebind_q.json()["migration"]["total_count"] == 2

    async def verify_unmigrated_facade_reads() -> None:
        facade = create_artifact_storage(
            app.state.settings.artifacts,
            object_storage=manager.service,
        )
        downloaded = tmp_path / "dl-quarantine.zip"
        await facade.download_quarantine("artifacts/art-old/source.zip", downloaded)
        assert downloaded.read_bytes() == b"PK\x03\x04LEGACY-QUARANTINE-BYTES"
        scanned = await facade.read_text_content("artifacts/art-old/files/f1.txt", max_bytes=1024)
        assert scanned == b"print('legacy scanned text')\n"

    client.portal.call(verify_unmigrated_facade_reads)

    # Complete quarantine migration, delete old files, and confirm facade reads from sqlite-q.
    mig_q_id = rebind_q.json()["migration"]["id"]
    mig_q_after = client.portal.call(partial(manager.run_migration, mig_q_id))
    assert mig_q_after.status == StorageMigrationStatus.COMPLETED
    q_file.unlink()
    c_file.unlink()
    client.portal.call(verify_unmigrated_facade_reads)

    # Switch published with run_immediately=True -> delete old file -> /packages serves from sqlite-pub!
    rebind_pub = client.put(
        "/v1/admin/storage/bindings/artifact-published",
        json={"profile_id": "sqlite-pub", "run_immediately": True},
    )
    assert rebind_pub.status_code == 200, rebind_pub.text
    assert rebind_pub.json()["migration"]["status"] == "completed"
    p_file.unlink()
    hist_after = client.get("/packages/alice/old/1.0.0/old-1.0.0-11223344.zip")
    assert hist_after.status_code == 200
    assert hist_after.content == b"PK\x03\x04LEGACY-PUBLISHED-ZIP-BYTES"


def test_p1_2_and_p1_3_generation_check_cancels_stale_migration_and_blocks_target_retirement(
    tmp_path: Path,
    clients: ExitStack,
) -> None:
    """P1-2 & P1-3: Rebinding A->B then B->C blocks retiring B while M1 is queued, cancels stale M1 without writing to B, and migrates A->C cleanly."""
    client, app = _make_app(clients, manual_migrations=True)
    manager: StorageManager = app.state.storage_manager
    assert client.portal is not None

    for pid in ("prof-a", "prof-b", "prof-c"):
        res = client.post(
            "/v1/admin/storage/profiles",
            json={
                "id": pid,
                "name": pid,
                "backend": "local",
                "config": {"mode": "sqlite", "db_path": str(tmp_path / f"{pid}.sqlite3")},
            },
        )
        assert res.status_code == 201

    bind_a = client.put(
        "/v1/admin/storage/bindings/artifact-published",
        json={"profile_id": "prof-a"},
    )
    assert bind_a.status_code == 200

    pkg_key = "alice/gen/1.0.0/gen-1.0.0-11223344.zip"
    pkg_bytes = b"PK\x03\x04GENERATION-GUARD-TEST"

    async def seed_on_a() -> str:
        await manager.service.put_object(
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            key=pkg_key,
            data=pkg_bytes,
            content_type="application/zip",
        )
        rec = await manager.repository.find_active_object_by_purpose_and_key(
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            key=pkg_key,
        )
        assert rec is not None
        return rec.id

    obj_id = client.portal.call(seed_on_a)

    # 1. Rebind A -> B (gen 2, M1 queued, not executed yet).
    rebind_b = client.put(
        "/v1/admin/storage/bindings/artifact-published",
        json={"profile_id": "prof-b", "run_immediately": False},
    )
    assert rebind_b.status_code == 200
    m1_id = rebind_b.json()["migration"]["id"]

    # 2. Before M1 runs, rebind B -> C (gen 3, M2 queued and picks up A's unmigrated object!).
    rebind_c = client.put(
        "/v1/admin/storage/bindings/artifact-published",
        json={"profile_id": "prof-c", "run_immediately": False},
    )
    assert rebind_c.status_code == 200
    m2_id = rebind_c.json()["migration"]["id"]

    # P1-3: B now has 0 bindings and 0 registered objects, BUT M1 still targets B -> retire & delete MUST fail (409)!
    retire_b_blocked = client.post("/v1/admin/storage/profiles/prof-b/retire")
    assert retire_b_blocked.status_code == 409
    assert retire_b_blocked.json()["code"] == "storage_profile_has_unfinished_migrations"
    delete_b_blocked = client.delete("/v1/admin/storage/profiles/prof-b")
    assert delete_b_blocked.status_code == 409
    assert delete_b_blocked.json()["code"] == "storage_profile_has_unfinished_migrations"

    # P1-2: Running stale M1 MUST detect gen mismatch, cancel M1, write nothing to B, and leave obj on A!
    m1_after = client.portal.call(partial(manager.run_migration, m1_id))
    assert m1_after.status == StorageMigrationStatus.CANCELLED

    async def verify_b_untouched_and_obj_still_on_a() -> None:
        obj = await manager.repository.get_object(obj_id)
        assert obj is not None
        assert obj.profile_id == "prof-a"
        b_driver = manager.service.driver_for_profile("prof-b")
        assert await b_driver.list_objects() == []

    client.portal.call(verify_b_untouched_and_obj_still_on_a)

    # Now run M2 (gen 3): migrates obj straight from A -> C!
    m2_after = client.portal.call(partial(manager.run_migration, m2_id))
    assert m2_after.status == StorageMigrationStatus.COMPLETED
    assert m2_after.completed_count == 1
    pkg_res = client.get(f"/packages/{pkg_key}")
    assert pkg_res.status_code == 200
    assert pkg_res.content == pkg_bytes

    # After M1 is cancelled and M2 is completed, retiring B now succeeds!
    retire_b_ok = client.post("/v1/admin/storage/profiles/prof-b/retire")
    assert retire_b_ok.status_code == 200
    assert retire_b_ok.json()["status"] == "retired"


def test_p1_4_pending_object_crash_recovery_and_retry_reuse(
    tmp_path: Path, clients: ExitStack
) -> None:
    """P1-4: Mid-write crash leaving pending rows neither blocks retry nor leaves unretirable orphans."""
    client, app = _make_app(clients)
    manager: StorageManager = app.state.storage_manager
    assert client.portal is not None

    res = client.post(
        "/v1/admin/storage/profiles",
        json={
            "id": "local-crash",
            "name": "Crash Test",
            "backend": "local",
            "config": {"mode": "filesystem", "root": str(tmp_path / "crash-fs")},
        },
    )
    assert res.status_code == 201
    bind = client.put(
        "/v1/admin/storage/bindings/artifact-published",
        json={"profile_id": "local-crash"},
    )
    assert bind.status_code == 200

    async def exercise_pending_recovery() -> None:
        # Case A: Simulated crash left a PENDING record with no backend file; retry reuses SAME record ID!
        pending_retry = StorageObjectRecord(
            id="stobj_pending_retry_1",
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            profile_id="local-crash",
            backend="local",
            namespace="",
            key="alice/retry/1.0.0/retry-1.0.0-aabbccdd.zip",
            size_bytes=0,
            sha256="",
            content_type="application/zip",
            status=StorageObjectStatus.PENDING,
            created_at="2020-01-01T00:00:00Z",
            updated_at="2020-01-01T00:00:00Z",
        )
        await manager.repository.upsert_object(pending_retry)

        await manager.service.put_object(
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            key="alice/retry/1.0.0/retry-1.0.0-aabbccdd.zip",
            data=b"RECOVERED-ON-RETRY",
            content_type="application/zip",
        )
        all_for_key = [
            o
            for o in await manager.repository.list_objects(profile_id="local-crash")
            if o.key == "alice/retry/1.0.0/retry-1.0.0-aabbccdd.zip"
        ]
        assert len(all_for_key) == 1
        assert all_for_key[0].id == "stobj_pending_retry_1"
        assert all_for_key[0].status == StorageObjectStatus.ACTIVE

        # Case B: Stale PENDING without backend file (orphan) + stale PENDING whose backend file already landed.
        orphan_pending = StorageObjectRecord(
            id="stobj_pending_orphan",
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            profile_id="local-crash",
            backend="local",
            namespace="",
            key="alice/orphan/1.0.0/orphan-1.0.0-11112222.zip",
            size_bytes=0,
            sha256="",
            content_type="application/zip",
            status=StorageObjectStatus.PENDING,
            created_at="2020-01-01T00:00:00Z",
            updated_at="2020-01-01T00:00:00Z",
        )
        await manager.repository.upsert_object(orphan_pending)

        already_written_key = "alice/written/1.0.0/written-1.0.0-33334444.zip"
        driver = manager.service.driver_for_profile("local-crash")
        await driver.put_object(already_written_key, b"ALREADY-ON-DISK", if_absent=True)
        written_pending = StorageObjectRecord(
            id="stobj_pending_written",
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            profile_id="local-crash",
            backend="local",
            namespace="",
            key=already_written_key,
            size_bytes=0,
            sha256="",
            content_type="application/zip",
            status=StorageObjectStatus.PENDING,
            created_at="2020-01-01T00:00:00Z",
            updated_at="2020-01-01T00:00:00Z",
        )
        await manager.repository.upsert_object(written_pending)

        # Simulate restart recovery.
        summary = await manager.recover_stale_pending_objects(max_age_seconds=60)
        assert summary == {"activated": 1, "deleted": 1}
        assert await manager.repository.get_object("stobj_pending_orphan") is None
        promoted = await manager.repository.get_object("stobj_pending_written")
        assert promoted is not None
        assert promoted.status == StorageObjectStatus.ACTIVE
        assert promoted.sha256 == hashlib.sha256(b"ALREADY-ON-DISK").hexdigest()

    client.portal.call(exercise_pending_recovery)


def test_p1_5_atomic_rebind_rolls_back_on_persistence_failure(
    tmp_path: Path, clients: ExitStack
) -> None:
    """P1-5: Persistence failure during rebind leaves old binding and active source profile untouched."""
    state_file = tmp_path / "atomic-state.json"
    store = LocalFileMarketStore(state_file, 3600)
    client, app = _make_app(clients, store=store)
    manager: StorageManager = app.state.storage_manager
    assert client.portal is not None

    for pid in ("atomic-a", "atomic-b"):
        res = client.post(
            "/v1/admin/storage/profiles",
            json={
                "id": pid,
                "name": pid,
                "backend": "local",
                "config": {"mode": "filesystem", "root": str(tmp_path / pid)},
            },
        )
        assert res.status_code == 201

    bind_atomic = client.put(
        "/v1/admin/storage/bindings/artifact-published",
        json={"profile_id": "atomic-a"},
    )
    assert bind_atomic.status_code == 200

    async def seed_and_fail_rebind() -> None:
        await manager.service.put_object(
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            key="alice/atomic/1.0.0/atomic-1.0.0-12345678.zip",
            data=b"ATOMIC-OBJECT",
            content_type="application/zip",
        )

        def failing_persist() -> None:
            raise OSError("Simulated disk full during rebind commit")

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(store, "persist_object_storage", failing_persist)
        try:
            with pytest.raises(OSError, match="Simulated disk full"):
                await manager.bind_purpose("artifact-published", "atomic-b", actor_id="core-1")
        finally:
            monkeypatch.undo()

        binding = await manager.repository.get_binding(StoragePurpose.ARTIFACT_PUBLISHED)
        assert binding is not None
        assert binding.profile_id == "atomic-a"
        assert binding.generation == 1
        binding_after_failure = manager.service.get_binding(StoragePurpose.ARTIFACT_PUBLISHED)
        assert binding_after_failure is not None
        assert binding_after_failure.profile_id == "atomic-a"
        profile_a = await manager.repository.get_profile("atomic-a")
        assert profile_a is not None
        assert profile_a.status == StorageProfileStatus.ACTIVE
        assert await manager.repository.list_migrations() == []

    client.portal.call(seed_and_fail_rebind)


class _PaginatedImgBedTransport(httpx.AsyncBaseTransport):
    """ImgBed mock with >1000 objects, start/count pagination, FileSizeBytes + decimal MB FileSize."""

    def __init__(self, *, total_files: int, allow_delete: bool) -> None:
        self.allow_delete = allow_delete
        self.uploaded_files: list[str] = []
        self.list_requests: list[tuple[int, int]] = []
        self.records: list[dict[str, Any]] = []
        for idx in range(total_files):
            name = f"astrhub/big/file-{idx:04d}.zip"
            if idx == 0:
                meta: dict[str, Any] = {"FileSize": "0.50", "FileSizeBytes": 524288}
            elif idx == 1:
                meta = {"FileSize": "1.25"}  # Decimal MB string only (no FileSizeBytes)
            elif idx == 2:
                meta = {"FileSize": 4096}  # Integer byte compatibility fallback
            else:
                meta = {"FileSize": "0.01", "FileSizeBytes": 1024 + idx}
            self.records.append({"name": name, "metadata": meta})

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        method = request.method.upper()
        if path == "/" and method == "HEAD":
            return httpx.Response(200, request=request)
        if path == "/upload" and method == "POST":
            self.uploaded_files.append(str(request.url))
            return httpx.Response(
                200, json=[{"src": "/file/astrhub/big/leaked.png"}], request=request
            )
        if path == "/api/manage/list" and method == "GET":
            start = int(request.url.params.get("start", "0"))
            count = int(request.url.params.get("count", "1000"))
            self.list_requests.append((start, count))
            page = self.records[start : start + count]
            return httpx.Response(
                200,
                json={
                    "files": page,
                    "totalCount": len(self.records),
                    "returnedCount": len(page),
                },
                request=request,
            )
        return httpx.Response(404, request=request)


def test_p2_1_and_p2_2_imgbed_pagination_size_parsing_and_zero_leak_probe(
    clients: ExitStack,
) -> None:
    """P2-1 & P2-2: ImgBed paginates beyond 1,000 objects, parses FileSizeBytes & decimal MB, and skips mutating probe when delete scope is absent."""
    transport = _PaginatedImgBedTransport(total_files=1205, allow_delete=False)
    client = httpx.AsyncClient(transport=transport)
    driver = ImgBedObjectStorageDriver(
        profile_id="imgbed-big",
        base_url="https://imgbed.example.com",
        token="tok-list",
        upload_folder="astrhub/big",
        scopes=("upload", "list"),
        client=client,
    )

    async def verify_driver() -> None:
        try:
            listed = await driver.list_objects()
            assert len(listed) == 1205
            assert transport.list_requests == [(0, 1000), (1000, 1000)]
            by_key = {entry.key: entry.size_bytes for entry in listed}
            assert by_key["file-0000.zip"] == 524288
            assert by_key["file-0001.zip"] == round(1.25 * 1024 * 1024)
            assert by_key["file-0002.zip"] == 4096
            assert by_key["file-1204.zip"] == 1024 + 1204
        finally:
            await client.aclose()

    asyncio.run(verify_driver())

    # P2-2: Upload-only ImgBed profile health test leaks ZERO remote files across repeated tests.
    upload_only_transport = _PaginatedImgBedTransport(total_files=0, allow_delete=False)
    api_client, _ = _make_app(clients, imgbed_servers={"imgbed-upload-only": upload_only_transport})
    create_res = api_client.post(
        "/v1/admin/storage/profiles",
        json={
            "id": "imgbed-upload-only",
            "name": "Avatar Upload Only",
            "backend": "imgbed",
            "config": {
                "base_url": "https://imgbed.example.com",
                "upload_folder": "astrhub/avatars",
                "scopes": ["upload"],
            },
            "secret": {"token": "tok-upload-only"},
        },
    )
    assert create_res.status_code == 201

    for _ in range(3):
        probe_res = api_client.post("/v1/admin/storage/profiles/imgbed-upload-only/test")
        assert probe_res.status_code == 200
        payload = probe_res.json()
        assert payload["ok"] is True
        assert payload["checks"]["write_probe_skipped_no_delete_scope"] is True
        assert payload["checks"]["delete"] is False
        assert payload["checks"]["plugin_zip_ready"] is False
    assert upload_only_transport.uploaded_files == []


def test_p2_3_decommission_persistence_failure_preserves_secret_and_active_driver(
    tmp_path: Path,
    clients: ExitStack,
) -> None:
    """P2-3: Persistence failure during retire/delete leaves active profile, encrypted secret, and driver intact."""
    state_file = tmp_path / "decomm-state.json"
    store = LocalFileMarketStore(state_file, 3600)
    client, app = _make_app(clients, store=store)
    manager: StorageManager = app.state.storage_manager
    assert client.portal is not None

    # Create a WebDAV profile with an encrypted secret (no real network call needed for create).
    create_res = client.post(
        "/v1/admin/storage/profiles",
        json={
            "id": "dav-rollback",
            "name": "Rollback WebDAV",
            "backend": "webdav",
            "config": {
                "base_url": "https://dav.example.com/dav",
                "root_path": "pkg",
                "auth_type": "bearer",
            },
            "secret": {"token": "secret-token-must-survive"},
        },
    )
    assert create_res.status_code == 201

    async def verify_rollback() -> None:
        before = await manager.repository.get_profile("dav-rollback")
        assert before is not None and before.secret_ref
        original_secret_ref = before.secret_ref

        def failing_persist() -> None:
            raise OSError("Simulated DB failure on decommission")

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(store, "persist_object_storage", failing_persist)
        try:
            with pytest.raises(OSError, match="Simulated DB failure"):
                await manager.retire_profile("dav-rollback", actor_id="core-1")
            with pytest.raises(OSError, match="Simulated DB failure"):
                await manager.delete_profile("dav-rollback", actor_id="core-1")
        finally:
            monkeypatch.undo()

        after = await manager.repository.get_profile("dav-rollback")
        assert after is not None
        assert after.status == StorageProfileStatus.ACTIVE
        assert after.secret_ref == original_secret_ref
        # Encrypted secret is STILL intact and decryptable, and driver is STILL active!
        decrypted = await manager._load_secret(after)
        assert decrypted["token"] == "secret-token-must-survive"
        assert manager.service.driver_for_profile("dav-rollback") is not None

    client.portal.call(verify_rollback)


def test_p1_1_refresh_loads_persisted_objects_and_public_urls(tmp_path: Path) -> None:
    """P1-1/P1-4: A fresh manager loads persisted bindings, records, and same-origin URLs."""
    store = InMemoryMarketStore()
    settings = load_settings(
        {
            "ARTIFACTS_ENABLED": "false",
            "OAUTH_CREDENTIAL_KEY": "stage1-refresh-master-key",
        }
    )
    profile = StorageProfile(
        id="persisted-published",
        name="Persisted Published",
        backend=StorageBackend.LOCAL,
        config={"mode": "filesystem", "root": str(tmp_path / "published")},
    )
    binding = StorageBinding(
        purpose=StoragePurpose.ARTIFACT_PUBLISHED,
        profile_id=profile.id,
        generation=1,
        updated_by="core-1",
    )

    async def scenario() -> None:
        manager_1 = StorageManager(store=store, settings=settings)
        await manager_1.repository.upsert_profile(profile)
        await manager_1.repository.upsert_binding(binding)
        await manager_1.initialize()
        stored = await manager_1.service.put_object(
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            key="alice/demo/1.0.0/demo.zip",
            data=b"published-bytes",
            content_type="application/zip",
        )

        manager_2 = StorageManager(store=store, settings=settings)
        await manager_2.initialize()
        loaded_binding = manager_2.service.get_binding(StoragePurpose.ARTIFACT_PUBLISHED)
        assert loaded_binding is not None
        assert loaded_binding.profile_id == binding.profile_id
        assert loaded_binding.generation == binding.generation
        record = manager_2.service.find_active_record_by_purpose_and_key(
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            key=stored.key,
        )
        assert record is not None
        assert record.sha256 == stored.sha256
        assert (
            manager_2.service.public_url(
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                key=stored.key,
            )
            == f"/v1/storage/public/{record.id}"
        )

    asyncio.run(scenario())


def test_p1_4_artifact_facade_switches_legacy_namespace_with_binding(
    tmp_path: Path,
) -> None:
    """P1-4: The facade uses legacy namespaces only while the binding targets the legacy profile."""
    service = ObjectStorageService()
    legacy_root = tmp_path / "legacy"
    modern_root = tmp_path / "modern"
    service.register_profile(
        StorageProfile(
            id="legacy-quarantine",
            name="Legacy Quarantine",
            backend=StorageBackend.LOCAL,
            config={"mode": "filesystem", "root": str(legacy_root)},
            legacy=True,
        ),
        LocalFilesystemDriver(profile_id="legacy-quarantine", root=legacy_root),
    )
    service.register_profile(
        StorageProfile(
            id="modern-quarantine",
            name="Modern Quarantine",
            backend=StorageBackend.LOCAL,
            config={"mode": "filesystem", "root": str(modern_root)},
        ),
        LocalFilesystemDriver(profile_id="modern-quarantine", root=modern_root),
    )
    service.bind_purpose(StoragePurpose.ARTIFACT_QUARANTINE, "legacy-quarantine")
    facade = create_artifact_storage(
        load_settings({"ARTIFACTS_ENABLED": "false"}).artifacts,
        object_storage=service,
    )

    async def scenario() -> None:
        await facade.put_quarantine(_single_chunk(b"legacy"), "artifacts/legacy.zip", 1024)
        assert (legacy_root / "quarantine" / "artifacts/legacy.zip").is_file()

        service.bind_purpose(StoragePurpose.ARTIFACT_QUARANTINE, "modern-quarantine")
        await facade.put_quarantine(_single_chunk(b"modern"), "artifacts/modern.zip", 1024)
        assert (modern_root / "artifacts/modern.zip").is_file()
        assert not (modern_root / "quarantine" / "artifacts/modern.zip").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("target_payload", [b"same-version", b"new-version"])
def test_p1_2_target_write_wins_and_preserves_public_alias(
    tmp_path: Path,
    target_payload: bytes,
    clients: ExitStack,
) -> None:
    """P1-2: A target write wins over the stale migration snapshot without a locator conflict."""
    client, app = _make_app(clients, manual_migrations=True)
    manager: StorageManager = app.state.storage_manager
    assert client.portal is not None

    for profile_id in ("migration-source", "migration-target"):
        response = client.post(
            "/v1/admin/storage/profiles",
            json={
                "id": profile_id,
                "name": profile_id,
                "backend": "local",
                "config": {"mode": "filesystem", "root": str(tmp_path / profile_id)},
            },
        )
        assert response.status_code == 201, response.text

    source_key = "alice/target-write/1.0.0/target-write.zip"
    old_payload = b"same-version" if target_payload == b"same-version" else b"old-version"

    async def seed_source() -> str:
        await manager.service.put_object(
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            key=source_key,
            data=old_payload,
            content_type="application/zip",
        )
        record = await manager.repository.find_active_object(
            profile_id="migration-source",
            namespace="",
            key=source_key,
        )
        assert record is not None
        return record.id

    assert (
        client.put(
            "/v1/admin/storage/bindings/artifact-published",
            json={"profile_id": "migration-source"},
        ).status_code
        == 200
    )
    source_object_id = client.portal.call(seed_source)

    rebind = client.put(
        "/v1/admin/storage/bindings/artifact-published",
        json={"profile_id": "migration-target", "run_immediately": False},
    )
    assert rebind.status_code == 200, rebind.text
    migration_id = rebind.json()["migration"]["id"]

    async def seed_target() -> None:
        await manager.service.put_object(
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            key=source_key,
            data=target_payload,
            content_type="application/zip",
        )

    client.portal.call(seed_target)
    migration = client.portal.call(partial(manager.run_migration, migration_id))
    assert migration.status == StorageMigrationStatus.COMPLETED
    assert migration.skipped_count == 1

    detail = client.get(f"/v1/admin/storage/migrations/{migration_id}")
    assert detail.status_code == 200
    assert detail.json()["items"][0]["status"] == "skipped"

    target_record = client.portal.call(
        partial(
            manager.repository.find_active_object,
            profile_id="migration-target",
            namespace="",
            key=source_key,
        )
    )
    assert target_record is not None
    assert target_record.sha256 == hashlib.sha256(target_payload).hexdigest()
    old_record = client.portal.call(partial(manager.repository.get_object, source_object_id))
    assert old_record is not None and old_record.status == StorageObjectStatus.DELETED
    assert client.get(f"/v1/storage/public/{source_object_id}").content == target_payload

    retired = client.post("/v1/admin/storage/profiles/migration-source/retire")
    assert retired.status_code == 200, retired.text


def test_p1_5_deleted_unknown_object_reconciles_and_restores_source(
    tmp_path: Path,
    clients: ExitStack,
) -> None:
    """P1-5: Deleting an unknown source file clears the migration hold and restores active status."""
    client, _ = _make_app(clients, manual_migrations=True)
    source_root = tmp_path / "unknown-source"

    for profile_id, root in (
        ("unknown-source", source_root),
        ("unknown-target", tmp_path / "unknown-target"),
    ):
        response = client.post(
            "/v1/admin/storage/profiles",
            json={
                "id": profile_id,
                "name": profile_id,
                "backend": "local",
                "config": {"mode": "filesystem", "root": str(root)},
            },
        )
        assert response.status_code == 201, response.text

    unknown_file = source_root / "orphan.zip"
    unknown_file.write_bytes(b"unregistered")
    assert (
        client.put(
            "/v1/admin/storage/bindings/artifact-published",
            json={"profile_id": "unknown-source"},
        ).status_code
        == 200
    )
    rebind = client.put(
        "/v1/admin/storage/bindings/artifact-published",
        json={"profile_id": "unknown-target", "run_immediately": False},
    )
    assert rebind.status_code == 200, rebind.text
    migration_id = rebind.json()["migration"]["id"]
    assert rebind.json()["migration"]["unknown_objects"]

    unknown_file.unlink()
    imported = client.post(
        f"/v1/admin/storage/migrations/{migration_id}/import-unknown",
        json={"run_immediately": True},
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["status"] == "completed"
    assert imported.json()["unknown_objects"] == []

    profiles = client.get("/v1/admin/storage/profiles").json()["items"]
    source_profile = next(item for item in profiles if item["id"] == "unknown-source")
    assert source_profile["status"] == "active"


def test_p2_1_initialize_requeues_running_migrations() -> None:
    """P2-1: Startup recovery requeues interrupted migration tasks and items."""
    store = InMemoryMarketStore()
    settings = load_settings(
        {
            "ARTIFACTS_ENABLED": "false",
            "OAUTH_CREDENTIAL_KEY": "stage1-recovery-master-key",
        }
    )
    migration = StorageMigration(
        id="stmig_restart",
        purpose=StoragePurpose.ARTIFACT_PUBLISHED,
        source_profile_id="restart-source",
        target_profile_id="restart-target",
        binding_generation=1,
        status=StorageMigrationStatus.RUNNING,
        total_count=1,
    )
    item = StorageMigrationItem(
        id="stmitem_restart",
        migration_id=migration.id,
        object_id="stobj_restart",
        source_profile_id=migration.source_profile_id,
        source_namespace="",
        source_key="restart/file.zip",
        source_public_url="",
        target_profile_id=migration.target_profile_id,
        target_namespace="",
        target_key="restart/file.zip",
        target_public_url="",
        expected_sha256="",
        status=StorageMigrationItemStatus.RUNNING,
        attempts=1,
    )

    async def scenario() -> None:
        manager = StorageManager(store=store, settings=settings)
        await manager.repository.create_migration(migration, [item])
        await manager.initialize()
        recovered = await manager.repository.get_migration(migration.id)
        assert recovered is not None
        assert recovered.status == StorageMigrationStatus.QUEUED
        recovered_items = await manager.repository.list_migration_items(migration.id)
        assert recovered_items[0].status == StorageMigrationItemStatus.PENDING

    asyncio.run(scenario())


def test_p2_2_profile_update_resets_probe_fields_and_preserves_secret_on_failure(
    tmp_path: Path,
    clients: ExitStack,
) -> None:
    """P2-2: Profile edits cannot inject probes and failed rebuilds keep the old secret and driver."""
    client, app = _make_app(clients)
    manager: StorageManager = app.state.storage_manager
    assert client.portal is not None
    create_res = client.post(
        "/v1/admin/storage/profiles",
        json={
            "id": "webdav-edit",
            "name": "WebDAV Edit",
            "backend": "webdav",
            "config": {
                "base_url": "https://dav.example.com/dav",
                "root_path": "packages",
                "auth_type": "bearer",
            },
            "secret": {"token": "old-token"},
        },
    )
    assert create_res.status_code == 201, create_res.text

    probes = client.patch(
        "/v1/admin/storage/profiles/webdav-edit",
        json={
            "config": {
                "conditional_create_supported": False,
                "range_read_supported": False,
            }
        },
    )
    assert probes.status_code == 200, probes.text
    profile = client.portal.call(partial(manager.repository.get_profile, "webdav-edit"))
    assert profile is not None
    assert "conditional_create_supported" not in profile.config
    assert "range_read_supported" not in profile.config
    driver = manager.service.driver_for_profile("webdav-edit")
    assert driver.capabilities().conditional_create is True
    assert driver.capabilities().range_read is True

    profile_model = client.portal.call(partial(manager.repository.get_profile, "webdav-edit"))
    assert profile_model is not None
    before_secret = client.portal.call(partial(manager._load_secret, profile_model))
    invalid = client.patch(
        "/v1/admin/storage/profiles/webdav-edit",
        json={
            "config": {"base_url": "http://invalid.example.com/dav"},
            "secret": {"token": "new-token"},
        },
    )
    assert invalid.status_code == 400, invalid.text
    profile_model = client.portal.call(partial(manager.repository.get_profile, "webdav-edit"))
    assert profile_model is not None
    after_secret = client.portal.call(partial(manager._load_secret, profile_model))
    assert after_secret == before_secret
    assert manager.service.driver_for_profile("webdav-edit") is driver

    forbidden = client.post(
        "/v1/admin/storage/profiles",
        json={
            "id": "repo-root-profile",
            "name": "Repository Root",
            "backend": "local",
            "config": {"mode": "filesystem", "root": str(Path(__file__).resolve().parents[2])},
        },
    )
    assert forbidden.status_code == 400, forbidden.text
    assert forbidden.json()["code"] == "local_root_inside_forbidden"


def test_storage_manager_skips_unchanged_object_record_scans(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = InMemoryMarketStore()
        settings = load_settings({"OAUTH_CREDENTIAL_KEY": "revision-test-key-123456"})
        manager = StorageManager(store=store, settings=settings)
        manager._initialized = True
        repository = manager.repository
        original_list_objects = repository.list_objects
        list_calls = 0

        async def counted_list_objects(*args: Any, **kwargs: Any) -> list[StorageObjectRecord]:
            nonlocal list_calls
            list_calls += 1
            return await original_list_objects(*args, **kwargs)

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(repository, "list_objects", counted_list_objects)
        record = StorageObjectRecord(
            id="revision-object",
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            profile_id="revision-profile",
            backend="local",
            namespace="",
            key="revision.zip",
            size_bytes=1,
            sha256="a" * 64,
            content_type="application/zip",
            status=StorageObjectStatus.ACTIVE,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )

        await manager.refresh()
        await manager.refresh()
        assert list_calls == 1

        await repository.upsert_object(record)
        await manager.refresh()
        assert list_calls == 2
        assert manager.service.get_object_record(record.id) == record

        metadata_update = replace(
            record,
            key="revision-updated.zip",
            sha256="b" * 64,
            updated_at=record.updated_at,
        )
        await repository.upsert_object(metadata_update)
        await manager.refresh()
        assert list_calls == 3
        assert manager.service.get_object_record(record.id) == metadata_update

        await repository.delete_object_record(record.id)
        await repository.upsert_object(metadata_update)
        await manager.refresh()
        assert list_calls == 4
        assert manager.service.get_object_record(record.id) == metadata_update

        previous_revision = manager._objects_revision
        failed_update = replace(
            metadata_update,
            content_type="application/octet-stream",
            updated_at=metadata_update.updated_at,
        )
        await repository.upsert_object(failed_update)

        async def failing_list_objects(*args: Any, **kwargs: Any) -> list[StorageObjectRecord]:
            nonlocal list_calls
            list_calls += 1
            raise RuntimeError("object scan failed")

        monkeypatch.setattr(repository, "list_objects", failing_list_objects)
        with pytest.raises(RuntimeError, match="object scan failed"):
            await manager.refresh()
        assert manager._objects_revision == previous_revision

        monkeypatch.setattr(repository, "list_objects", counted_list_objects)
        await manager.refresh()
        assert list_calls == 6
        assert manager.service.get_object_record(record.id) == failed_update

        # Persist failure in ObjectStorageService marks cache dirty so refresh recovers even with unchanged revision.
        from app.object_storage.models import StoredObject

        pending = StorageObjectRecord(
            id="object-dirty-cache",
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            profile_id=record.profile_id,
            backend="local",
            namespace="",
            key="dirty.zip",
            size_bytes=0,
            sha256="",
            content_type="application/zip",
            status=StorageObjectStatus.PENDING,
        )
        await repository.upsert_object(pending)
        await manager.refresh()
        assert list_calls == 7
        assert manager.service.has_dirty_object_cache is False

        original_upsert = repository.upsert_object

        async def fail_upsert(*args: Any, **kwargs: Any) -> StorageObjectRecord:
            raise RuntimeError("db write failed")

        monkeypatch.setattr(repository, "upsert_object", fail_upsert)
        with pytest.raises(RuntimeError, match="db write failed"):
            await manager.service._activate_record_async(
                pending.id,
                StoredObject(
                    profile_id=record.profile_id,
                    backend="local",
                    namespace="",
                    key="dirty.zip",
                    size_bytes=12,
                    sha256="d" * 64,
                    content_type="application/zip",
                ),
            )
        assert manager.service.has_dirty_object_cache is True
        active_pending = manager.service.get_object_record(pending.id)
        assert active_pending is not None
        assert active_pending.status == StorageObjectStatus.ACTIVE

        monkeypatch.setattr(repository, "upsert_object", original_upsert)
        await manager.refresh()
        assert list_calls == 8
        assert manager.service.has_dirty_object_cache is False
        restored_pending = manager.service.get_object_record(pending.id)
        assert restored_pending is not None
        assert restored_pending.status == StorageObjectStatus.PENDING

        # Cancellation (BaseException) during persist must also mark cache dirty for refresh recovery.
        async def cancel_upsert(*args: Any, **kwargs: Any) -> StorageObjectRecord:
            raise asyncio.CancelledError()

        monkeypatch.setattr(repository, "upsert_object", cancel_upsert)
        with pytest.raises(asyncio.CancelledError):
            await manager.service._activate_record_async(
                pending.id,
                StoredObject(
                    profile_id=record.profile_id,
                    backend="local",
                    namespace="",
                    key="dirty.zip",
                    size_bytes=12,
                    sha256="e" * 64,
                    content_type="application/zip",
                ),
            )
        assert manager.service.has_dirty_object_cache is True
        active_pending_after_cancel = manager.service.get_object_record(pending.id)
        assert active_pending_after_cancel is not None
        assert active_pending_after_cancel.status == StorageObjectStatus.ACTIVE

        monkeypatch.setattr(repository, "upsert_object", original_upsert)
        await manager.refresh()
        assert list_calls == 9
        assert manager.service.has_dirty_object_cache is False
        restored_pending_after_cancel = manager.service.get_object_record(pending.id)
        assert restored_pending_after_cancel is not None
        assert restored_pending_after_cancel.status == StorageObjectStatus.PENDING

        # An in-flight refresh suspended across rebind_store() must not write the old repo's revision.
        rebound_store = InMemoryMarketStore()
        old_repo = manager.repository
        rebound_repository = create_object_storage_repository(rebound_store)
        rebound_profile = await rebound_repository.upsert_profile(
            StorageProfile(
                id="rebound-profile",
                name="Rebound profile",
                backend=StorageBackend.LOCAL,
                config={"mode": "filesystem", "root": str(tmp_path / "rebound")},
            )
        )
        rebound_binding = await rebound_repository.upsert_binding(
            StorageBinding(
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=rebound_profile.id,
            )
        )
        rebound_object = await rebound_repository.upsert_object(
            StorageObjectRecord(
                id="rebound-object",
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=rebound_profile.id,
                backend="local",
                namespace="",
                key="rebound.zip",
                size_bytes=2,
                sha256="b" * 64,
                content_type="application/zip",
                status=StorageObjectStatus.ACTIVE,
            )
        )
        old_revision = await old_repo.get_objects_revision()
        rebound_revision = await rebound_repository.get_objects_revision()
        assert rebound_revision != old_revision
        entered_list = asyncio.Event()
        release_list = asyncio.Event()

        async def blocking_list_objects(*args: Any, **kwargs: Any) -> list[StorageObjectRecord]:
            entered_list.set()
            await release_list.wait()
            return [record]

        monkeypatch.setattr(old_repo, "list_objects", blocking_list_objects)
        manager._objects_revision = None
        refresh_task = asyncio.create_task(manager.refresh())
        await entered_list.wait()
        manager.rebind_store(rebound_store)
        release_list.set()
        await refresh_task
        assert manager._initialized is True
        assert manager.service.get_object_record(record.id) is None
        assert manager.service.get_profile(rebound_profile.id) == rebound_profile
        assert manager.service.get_binding(StoragePurpose.ARTIFACT_PUBLISHED) == rebound_binding
        assert manager.service.get_object_record(rebound_object.id) == rebound_object
        assert manager._objects_revision == await manager.repository.get_objects_revision()

    asyncio.run(scenario())


def test_initialize_restarts_after_rebind_during_final_object_sync(tmp_path: Path) -> None:
    """Rebinding during the final object scan restarts initialization on the new repository."""

    async def scenario() -> None:
        old_store = InMemoryMarketStore()
        new_store = InMemoryMarketStore()
        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "false",
                "OAUTH_CREDENTIAL_KEY": "initialize-rebind-test-key",
            }
        )
        manager = StorageManager(store=old_store, settings=settings)
        old_repository = manager.repository
        new_repository = create_object_storage_repository(new_store)

        old_profile = await old_repository.upsert_profile(
            StorageProfile(
                id="old-profile",
                name="Old profile",
                backend=StorageBackend.LOCAL,
                config={"mode": "filesystem", "root": str(tmp_path / "old")},
            )
        )
        await old_repository.upsert_binding(
            StorageBinding(
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=old_profile.id,
            )
        )
        await old_repository.upsert_object(
            StorageObjectRecord(
                id="old-object",
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=old_profile.id,
                backend="local",
                namespace="",
                key="old.zip",
                size_bytes=1,
                sha256="a" * 64,
                content_type="application/zip",
                status=StorageObjectStatus.ACTIVE,
            )
        )

        new_profile = await new_repository.upsert_profile(
            StorageProfile(
                id="new-profile",
                name="New profile",
                backend=StorageBackend.LOCAL,
                config={"mode": "filesystem", "root": str(tmp_path / "new")},
            )
        )
        new_binding = await new_repository.upsert_binding(
            StorageBinding(
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=new_profile.id,
            )
        )
        new_object = await new_repository.upsert_object(
            StorageObjectRecord(
                id="new-object",
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=new_profile.id,
                backend="local",
                namespace="",
                key="new.zip",
                size_bytes=2,
                sha256="b" * 64,
                content_type="application/zip",
                status=StorageObjectStatus.ACTIVE,
            )
        )

        original_get_revision = old_repository.get_objects_revision
        original_list_objects = old_repository.list_objects
        revision_calls = 0
        full_object_scans = 0
        entered_final_scan = asyncio.Event()
        release_final_scan = asyncio.Event()

        async def changing_revision() -> int:
            nonlocal revision_calls
            revision_calls += 1
            revision = await original_get_revision()
            return revision if revision_calls < 3 else revision + 1

        async def blocking_final_scan(*args: Any, **kwargs: Any) -> list[StorageObjectRecord]:
            nonlocal full_object_scans
            if kwargs.get("status") is None:
                full_object_scans += 1
                if full_object_scans == 2:
                    entered_final_scan.set()
                    await release_final_scan.wait()
            return await original_list_objects(*args, **kwargs)

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(old_repository, "get_objects_revision", changing_revision)
        monkeypatch.setattr(old_repository, "list_objects", blocking_final_scan)

        initialize_task = asyncio.create_task(manager.initialize())
        await entered_final_scan.wait()
        manager.rebind_store(new_store)
        release_final_scan.set()
        await initialize_task
        await manager.initialize()

        assert manager._initialized is True
        assert manager.service.get_profile(new_profile.id) == new_profile
        assert manager.service.get_binding(StoragePurpose.ARTIFACT_PUBLISHED) == new_binding
        assert manager.service.get_object_record(new_object.id) == new_object
        assert manager.service.get_profile(old_profile.id) is None
        assert manager.service.get_object_record("old-object") is None
        assert manager._objects_revision == await new_repository.get_objects_revision()

    asyncio.run(scenario())


def test_initialize_rebind_during_pending_recovery_preserves_new_object(tmp_path: Path) -> None:
    """Rebinding after a pending scan must not delete the new repository's same-ID object."""

    async def scenario() -> None:
        old_store = InMemoryMarketStore()
        new_store = InMemoryMarketStore()
        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "false",
                "OAUTH_CREDENTIAL_KEY": "pending-rebind-test-key",
            }
        )
        manager = StorageManager(store=old_store, settings=settings)
        old_repository = manager.repository
        new_repository = create_object_storage_repository(new_store)
        old_root = tmp_path / "old-pending"
        new_root = tmp_path / "new-active"
        old_root.mkdir()
        new_root.mkdir()
        (old_root / "old.zip").write_bytes(b"old-object")
        (new_root / "new.zip").write_bytes(b"new-object")

        old_profile = await old_repository.upsert_profile(
            StorageProfile(
                id="old-profile",
                name="Old profile",
                backend=StorageBackend.LOCAL,
                config={"mode": "filesystem", "root": str(old_root)},
            )
        )
        await old_repository.upsert_binding(
            StorageBinding(
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=old_profile.id,
            )
        )
        same_object_id = "same-object-id"
        await old_repository.upsert_object(
            StorageObjectRecord(
                id=same_object_id,
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=old_profile.id,
                backend="local",
                namespace="",
                key="old.zip",
                size_bytes=10,
                sha256="a" * 64,
                content_type="application/zip",
                status=StorageObjectStatus.PENDING,
                created_at="2020-01-01T00:00:00Z",
                updated_at="2020-01-01T00:00:00Z",
            )
        )

        new_profile = await new_repository.upsert_profile(
            StorageProfile(
                id="new-profile",
                name="New profile",
                backend=StorageBackend.LOCAL,
                config={"mode": "filesystem", "root": str(new_root)},
            )
        )
        await new_repository.upsert_binding(
            StorageBinding(
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=new_profile.id,
            )
        )
        new_object = await new_repository.upsert_object(
            StorageObjectRecord(
                id=same_object_id,
                purpose=StoragePurpose.ARTIFACT_PUBLISHED,
                profile_id=new_profile.id,
                backend="local",
                namespace="",
                key="new.zip",
                size_bytes=10,
                sha256="b" * 64,
                content_type="application/zip",
                status=StorageObjectStatus.ACTIVE,
            )
        )

        original_list_objects = old_repository.list_objects
        entered_pending_scan = asyncio.Event()
        release_pending_scan = asyncio.Event()

        async def blocking_pending_scan(
            *args: Any,
            **kwargs: Any,
        ) -> list[StorageObjectRecord]:
            if kwargs.get("status") is StorageObjectStatus.PENDING:
                entered_pending_scan.set()
                await release_pending_scan.wait()
            return await original_list_objects(*args, **kwargs)

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(old_repository, "list_objects", blocking_pending_scan)
        initialize_task = asyncio.create_task(manager.initialize())
        await entered_pending_scan.wait()
        manager.rebind_store(new_store)
        release_pending_scan.set()
        await initialize_task

        stored_new_object = await new_repository.get_object(same_object_id)
        assert stored_new_object == new_object
        assert stored_new_object is not None
        assert stored_new_object.status == StorageObjectStatus.ACTIVE
        assert stored_new_object.key == "new.zip"
        assert manager._initialized is True
        assert manager.service.get_object_record(same_object_id) == new_object

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_mode", ["profile_error", "profile_rebind", "binding_rebind"])
def test_legacy_bootstrap_closes_created_driver_on_failure_or_rebind(
    tmp_path: Path,
    failure_mode: str,
) -> None:
    """Legacy bootstrap closes a newly built driver on errors and store rebinding."""

    class ObservableDriver:
        def __init__(self, profile: StorageProfile) -> None:
            self.profile_id = profile.id
            self.backend = profile.backend
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1

    async def scenario() -> None:
        store = InMemoryMarketStore()
        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "true",
                "ARTIFACT_STORAGE_BACKEND": "local",
                "ARTIFACT_LOCAL_ROOT": str(tmp_path / "legacy-artifacts"),
                "OAUTH_CREDENTIAL_KEY": "legacy-driver-cleanup-key",
            }
        )
        manager = StorageManager(store=store, settings=settings)
        repository = manager.repository
        drivers: list[ObservableDriver] = []

        async def build_driver(profile: StorageProfile) -> ObservableDriver:
            driver = ObservableDriver(profile)
            drivers.append(driver)
            return driver

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(manager, "_build_driver", build_driver)

        if failure_mode == "profile_error":

            async def fail_upsert_profile(profile: StorageProfile) -> StorageProfile:
                raise RuntimeError("profile bootstrap failed")

            monkeypatch.setattr(repository, "upsert_profile", fail_upsert_profile)
            assert await manager._ensure_legacy_artifact_profiles(repository) is True
        elif failure_mode == "profile_rebind":
            entered = asyncio.Event()
            release = asyncio.Event()
            original_upsert_profile = repository.upsert_profile

            async def block_upsert_profile(profile: StorageProfile) -> StorageProfile:
                entered.set()
                await release.wait()
                return await original_upsert_profile(profile)

            monkeypatch.setattr(repository, "upsert_profile", block_upsert_profile)
            bootstrap_task = asyncio.create_task(
                manager._ensure_legacy_artifact_profiles(repository)
            )
            await entered.wait()
            manager.rebind_store(store)
            release.set()
            assert await bootstrap_task is False
        else:
            entered = asyncio.Event()
            release = asyncio.Event()
            original_upsert_binding = repository.upsert_binding

            async def block_upsert_binding(binding: StorageBinding) -> StorageBinding:
                entered.set()
                await release.wait()
                return await original_upsert_binding(binding)

            monkeypatch.setattr(repository, "upsert_binding", block_upsert_binding)
            bootstrap_task = asyncio.create_task(
                manager._ensure_legacy_artifact_profiles(repository)
            )
            await entered.wait()
            manager.rebind_store(store)
            release.set()
            assert await bootstrap_task is False

        assert drivers
        assert all(driver.close_calls == 1 for driver in drivers)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_stage", ["profile", "binding"])
def test_legacy_bootstrap_propagates_cancellation_after_closing_driver(
    tmp_path: Path,
    failure_stage: str,
) -> None:
    """Legacy bootstrap closes and unregisters a driver before propagating cancellation."""

    class ObservableDriver:
        def __init__(self, profile: StorageProfile) -> None:
            self.profile_id = profile.id
            self.backend = profile.backend
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1

    async def scenario() -> None:
        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "true",
                "ARTIFACT_STORAGE_BACKEND": "local",
                "ARTIFACT_LOCAL_ROOT": str(tmp_path / "legacy-artifacts"),
                "OAUTH_CREDENTIAL_KEY": "legacy-cancel-cleanup-key",
            }
        )
        manager = StorageManager(store=InMemoryMarketStore(), settings=settings)
        repository = manager.repository
        drivers: list[ObservableDriver] = []

        async def build_driver(profile: StorageProfile) -> ObservableDriver:
            driver = ObservableDriver(profile)
            drivers.append(driver)
            return driver

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(manager, "_build_driver", build_driver)

        if failure_stage == "profile":

            async def cancel_upsert_profile(profile: StorageProfile) -> StorageProfile:
                raise asyncio.CancelledError()

            monkeypatch.setattr(repository, "upsert_profile", cancel_upsert_profile)
        else:

            async def cancel_upsert_binding(binding: StorageBinding) -> StorageBinding:
                raise asyncio.CancelledError()

            monkeypatch.setattr(repository, "upsert_binding", cancel_upsert_binding)

        with pytest.raises(asyncio.CancelledError):
            await manager._ensure_legacy_artifact_profiles(repository)

        assert len(drivers) == 1
        assert drivers[0].close_calls == 1
        assert manager.service.list_profiles() == []

    asyncio.run(scenario())


def test_legacy_binding_exception_finishes_initialize_without_registered_profile(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A legacy binding error is logged and cleaned up without failing initialization."""

    class ObservableDriver:
        def __init__(self, profile: StorageProfile) -> None:
            self.profile_id = profile.id
            self.backend = profile.backend
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1

    async def scenario() -> list[ObservableDriver]:
        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "true",
                "ARTIFACT_STORAGE_BACKEND": "local",
                "ARTIFACT_LOCAL_ROOT": str(tmp_path / "legacy-artifacts"),
                "OAUTH_CREDENTIAL_KEY": "legacy-binding-error-key",
            }
        )
        manager = StorageManager(store=InMemoryMarketStore(), settings=settings)
        repository = manager.repository
        drivers: list[ObservableDriver] = []

        async def build_driver(profile: StorageProfile) -> ObservableDriver:
            driver = ObservableDriver(profile)
            drivers.append(driver)
            return driver

        async def fail_upsert_binding(binding: StorageBinding) -> StorageBinding:
            raise RuntimeError("binding bootstrap failed")

        async def skip_service_sync(expected_repository: Any | None = None) -> bool:
            return True

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(manager, "_build_driver", build_driver)
        monkeypatch.setattr(repository, "upsert_binding", fail_upsert_binding)
        monkeypatch.setattr(manager, "_sync_service_from_repository", skip_service_sync)

        await manager.initialize()

        assert manager._initialized is True
        assert manager.service.list_profiles() == []
        return drivers

    with caplog.at_level("WARNING"):
        drivers = asyncio.run(scenario())

    assert len(drivers) == 2
    assert all(driver.close_calls == 1 for driver in drivers)
    assert (
        caplog.messages.count("Skipping legacy quarantine bootstrap: binding bootstrap failed") == 1
    )
    assert (
        caplog.messages.count("Skipping legacy published bootstrap: binding bootstrap failed") == 1
    )


def test_initialize_registers_and_binds_existing_active_legacy_profiles(
    tmp_path: Path,
) -> None:
    """Initialization rebuilds missing drivers for active legacy profiles before binding them."""

    class ObservableDriver:
        def __init__(self, profile: StorageProfile) -> None:
            self.profile_id = profile.id
            self.backend = profile.backend

    async def scenario() -> None:
        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "true",
                "ARTIFACT_STORAGE_BACKEND": "local",
                "ARTIFACT_LOCAL_ROOT": str(tmp_path / "legacy-artifacts"),
                "OAUTH_CREDENTIAL_KEY": "legacy-active-driver-key",
            }
        )
        manager = StorageManager(store=InMemoryMarketStore(), settings=settings)
        for profile_id, name, root in (
            (
                "legacy-market-quarantine",
                "Legacy Quarantine",
                tmp_path / "quarantine",
            ),
            (
                "legacy-market-published",
                "Legacy Published",
                tmp_path / "published",
            ),
        ):
            await manager.repository.upsert_profile(
                StorageProfile(
                    id=profile_id,
                    name=name,
                    backend=StorageBackend.LOCAL,
                    status=StorageProfileStatus.ACTIVE,
                    config={"mode": "filesystem", "root": str(root)},
                    legacy=True,
                )
            )

        built: list[ObservableDriver] = []

        async def build_driver(profile: StorageProfile) -> ObservableDriver:
            driver = ObservableDriver(profile)
            built.append(driver)
            return driver

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(manager, "_build_driver", build_driver)

        async def skip_service_sync(expected_repository: Any | None = None) -> bool:
            return True

        monkeypatch.setattr(manager, "_sync_service_from_repository", skip_service_sync)
        await manager.initialize()

        assert manager._initialized is True
        assert {driver.profile_id for driver in built} == {
            "legacy-market-quarantine",
            "legacy-market-published",
        }
        for purpose, profile_id in (
            (StoragePurpose.ARTIFACT_QUARANTINE, "legacy-market-quarantine"),
            (StoragePurpose.ARTIFACT_PUBLISHED, "legacy-market-published"),
        ):
            binding = await manager.repository.get_binding(purpose)
            assert binding is not None
            assert binding.profile_id == profile_id
            assert manager.service.driver_for_profile(profile_id).profile_id == profile_id
            assert manager.service.driver_for_purpose(purpose).profile_id == profile_id

    asyncio.run(scenario())


def test_initialize_retries_legacy_bindings_after_rebind_during_profile_bootstrap(
    tmp_path: Path,
) -> None:
    """Rebinding after a legacy profile write retries and creates both purpose bindings."""

    async def scenario() -> None:
        store = InMemoryMarketStore()
        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "true",
                "ARTIFACT_STORAGE_BACKEND": "local",
                "ARTIFACT_LOCAL_ROOT": str(tmp_path / "legacy-artifacts"),
                "OAUTH_CREDENTIAL_KEY": "legacy-rebind-bootstrap-key",
            }
        )
        manager = StorageManager(store=store, settings=settings)
        repository = manager.repository
        original_upsert_profile = repository.upsert_profile
        rebound = False

        async def upsert_profile_then_rebind(profile: StorageProfile) -> StorageProfile:
            nonlocal rebound
            saved_profile = await original_upsert_profile(profile)
            if not rebound:
                rebound = True
                manager.rebind_store(store)
            return saved_profile

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(repository, "upsert_profile", upsert_profile_then_rebind)

        await manager.initialize()

        assert rebound is True
        for purpose, profile_id in (
            (StoragePurpose.ARTIFACT_QUARANTINE, "legacy-market-quarantine"),
            (StoragePurpose.ARTIFACT_PUBLISHED, "legacy-market-published"),
        ):
            binding = await manager.repository.get_binding(purpose)
            assert binding is not None
            assert binding.profile_id == profile_id
            assert manager.service.driver_for_purpose(purpose).profile_id == profile_id

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "status",
    [StorageProfileStatus.RETIRED, StorageProfileStatus.REMOVED],
)
def test_legacy_retired_or_removed_profiles_are_not_rebound(
    tmp_path: Path,
    status: StorageProfileStatus,
) -> None:
    """Legacy profiles that are no longer active stay unbound during bootstrap."""

    async def scenario() -> None:
        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "true",
                "ARTIFACT_STORAGE_BACKEND": "local",
                "ARTIFACT_LOCAL_ROOT": str(tmp_path / "legacy-artifacts"),
                "OAUTH_CREDENTIAL_KEY": "legacy-retired-bootstrap-key",
            }
        )
        manager = StorageManager(store=InMemoryMarketStore(), settings=settings)
        for profile_id, name in (
            ("legacy-market-quarantine", "Legacy Quarantine"),
            ("legacy-market-published", "Legacy Published"),
        ):
            await manager.repository.upsert_profile(
                StorageProfile(
                    id=profile_id,
                    name=name,
                    backend=StorageBackend.LOCAL,
                    status=status,
                    config={"mode": "filesystem", "root": str(tmp_path / profile_id)},
                    legacy=True,
                )
            )

        assert await manager._ensure_legacy_artifact_profiles(manager.repository) is True
        for purpose in (
            StoragePurpose.ARTIFACT_QUARANTINE,
            StoragePurpose.ARTIFACT_PUBLISHED,
        ):
            assert await manager.repository.get_binding(purpose) is None
            with pytest.raises(ObjectStorageError, match="No storage profile bound"):
                manager.service.driver_for_purpose(purpose)

    asyncio.run(scenario())


def test_initialize_fast_path_does_not_wait_for_refresh_lock() -> None:
    """An initialized manager returns before acquiring a held refresh lock."""

    async def scenario() -> None:
        manager = StorageManager(
            store=InMemoryMarketStore(),
            settings=load_settings({"OAUTH_CREDENTIAL_KEY": "initialize-fast-path-key"}),
        )
        manager._initialized = True
        await manager._refresh_lock.acquire()
        initialize_task = asyncio.create_task(manager.initialize())
        try:
            await asyncio.sleep(0)
            assert initialize_task.done()
        finally:
            manager._refresh_lock.release()
            if not initialize_task.done():
                await initialize_task

    asyncio.run(scenario())
