from __future__ import annotations

import asyncio
import io
from collections.abc import AsyncIterable, Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Never
from unittest.mock import patch

import httpx
import pytest
from anyio.from_thread import BlockingPortal
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from PIL import Image

from app.avatar_routes import AVATAR_UPLOADS_PER_HOUR
from app.avatar_upload import MAX_AVATAR_SOURCE_BYTES, normalize_avatar
from app.config import load_settings
from app.main import create_app
from app.object_storage import StorageManager
from app.object_storage.models import (
    ObjectStorageError,
    StorageObjectStatus,
    StoragePurpose,
    StoredObject,
)
from app.store import InMemoryMarketStore
from tests.support.accounts import fixture_password_hash

pytestmark = [pytest.mark.unit, pytest.mark.filterwarnings("ignore::DeprecationWarning")]


def _png(width: int, height: int, color=(10, 200, 60), *, exif: bytes | None = None) -> bytes:
    buffer = io.BytesIO()
    image = Image.new("RGB", (width, height), color)
    if exif is not None:
        image.save(buffer, format="JPEG", exif=exif, quality=95)
    else:
        image.save(buffer, format="PNG")
    return buffer.getvalue()


def _webp(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (10, 200, 60)).save(buffer, format="WEBP", quality=90)
    return buffer.getvalue()


def _make_app(
    tmp_path: Path, *, avatar_upload_enabled: bool = True
) -> tuple[FastAPI, InMemoryMarketStore]:
    store = InMemoryMarketStore()
    store.create_internal_admin("owner", fixture_password_hash("password123"))
    store.create_internal_user("alice", fixture_password_hash("password123"))
    base = load_settings()
    settings = base.with_updates(
        enable_dev_auth=True,
        avatar_upload_enabled=avatar_upload_enabled,
        database_url="postgresql://unused:unused@localhost/unused",
        artifacts=replace(base.artifacts, enabled=True, local_root=str(tmp_path / "objects")),
    )
    return create_app(settings=settings, store=store), store


def _login(client: TestClient, username: str) -> None:
    response = client.post(
        "/v1/auth/internal/login", json={"username": username, "password": "password123"}
    )
    assert response.status_code == 200, response.text


def _bind_avatar_profile(client: TestClient, tmp_path: Path, profile_id: str = "avatars") -> None:
    created = client.post(
        "/v1/admin/storage/profiles",
        json={
            "id": profile_id,
            "name": profile_id,
            "backend": "local",
            "config": {"mode": "filesystem", "root": str(tmp_path / profile_id)},
        },
    )
    assert created.status_code == 201, created.text
    bound = client.put("/v1/admin/storage/bindings/avatar", json={"profile_id": profile_id})
    assert bound.status_code == 200, bound.text


def _upload(
    client: TestClient, content: bytes, *, name: str = "avatar.png", mime: str = "image/png"
) -> httpx.Response:
    return client.post("/v1/me/avatar", files={"file": (name, content, mime)})


def _json_object(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return value


def _user_id(response: httpx.Response) -> str:
    user_id = _json_object(response.json())["id"]
    assert isinstance(user_id, str)
    return user_id


def _app(client: TestClient) -> FastAPI:
    app = client.app
    assert isinstance(app, FastAPI)
    return app


def _storage_context(
    client: TestClient,
) -> tuple[InMemoryMarketStore, StorageManager, BlockingPortal]:
    app = _app(client)
    store = app.state.store
    storage = app.state.storage_manager
    portal = client.portal
    assert isinstance(store, InMemoryMarketStore)
    assert isinstance(storage, StorageManager)
    assert portal is not None
    return store, storage, portal


def _pixel(image: Image.Image, position: tuple[int, int]) -> tuple[int, ...]:
    pixel = image.getpixel(position)
    assert isinstance(pixel, tuple)
    return pixel


def test_normalize_avatar_orients_crops_strips_metadata_and_reencodes() -> None:
    # EXIF orientation 6 rotates 90° CCW; a 400x200 landscape becomes 200x400, then cropped to
    # 200x200 around the center. UserComment must not survive the re-encode, and an asymmetric
    # left/right color split proves the pixels actually rotated rather than just the dimensions.
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x9286] = "private note"
    split = Image.new("RGB", (400, 200))
    split.paste(Image.new("RGB", (200, 200), (255, 0, 0)), (0, 0))
    split.paste(Image.new("RGB", (200, 200), (0, 0, 255)), (200, 0))
    split.paste(Image.new("RGB", (400, 100), (255, 255, 0)), (0, 100))
    buf = io.BytesIO()
    split.save(buf, format="PNG", exif=exif.tobytes())

    result = normalize_avatar(buf.getvalue())
    assert result.width == 200 and result.height == 200
    assert result.content_type == "image/webp"
    decoded = Image.open(io.BytesIO(result.content))
    assert decoded.format == "WEBP"
    assert dict(decoded.getexif()) == {}
    assert "exif" not in decoded.info
    # Orientation 6 turns the 400x200 image into 200x400: the original red left half
    # fills the whole upper band, the crop line cuts the yellow strip away, and the blue
    # right half lands at the bottom-right of the 200x200 center crop. Skipping the rotation
    # would sample the red/blue halves side by side instead, so these probes pin it down.
    pixels = decoded.convert("RGB")
    top_left = _pixel(pixels, (50, 50))
    top_right = _pixel(pixels, (150, 50))
    bottom_left = _pixel(pixels, (50, 150))
    bottom_right = _pixel(pixels, (150, 150))
    assert top_left[0] > 200 and top_left[2] < 60
    assert top_right[0] > 200 and top_right[2] < 60
    assert bottom_left[0] > 200 and bottom_left[2] < 60
    assert bottom_right[2] > 200 and bottom_right[0] < 60

    large = normalize_avatar(_png(1024, 768))
    assert (large.width, large.height) == (512, 512)

    small = normalize_avatar(_png(64, 48))
    assert (small.width, small.height) == (48, 48)

    transparent = io.BytesIO()
    Image.new("RGBA", (30, 30), (0, 0, 0, 0)).save(transparent, format="PNG")
    normalized_transparent = normalize_avatar(transparent.getvalue())
    decoded_transparent = Image.open(io.BytesIO(normalized_transparent.content))
    assert decoded_transparent.mode == "RGBA"


def test_normalize_avatar_preserves_palette_transparency() -> None:
    # P-mode getbands() does not report alpha, but a transparency chunk must still become one.
    palette = Image.new("P", (64, 64))
    palette.putpalette([255, 0, 0, 0, 0, 0, 0, 0, 0] + [0] * (256 - 3) * 3)
    for y in range(32):
        for x in range(64):
            palette.putpixel((x, y), 1)
    buf = io.BytesIO()
    palette.save(buf, format="PNG", transparency=1)

    result = normalize_avatar(buf.getvalue())
    decoded = Image.open(io.BytesIO(result.content))
    assert decoded.mode == "RGBA"
    upper = _pixel(decoded.convert("RGBA"), (32, 8))
    lower = _pixel(decoded.convert("RGBA"), (32, 56))
    assert upper[3] == 0
    assert lower[3] == 255 and lower[:3] == (255, 1, 0)

    # A palette without a transparency chunk flattens to opaque RGB as before.
    opaque = Image.new("P", (64, 64))
    opaque.putpalette([255, 0, 0] + [0] * 765)
    buf2 = io.BytesIO()
    opaque.save(buf2, format="PNG")
    normalized_opaque = normalize_avatar(buf2.getvalue())
    out2 = Image.open(io.BytesIO(normalized_opaque.content))
    assert out2.mode == "RGB"


@pytest.mark.parametrize(
    ("payload", "code", "status"),
    [
        (b"", "avatar_empty", 400),
        pytest.param(
            b"\x89PNG\r\n\x1a\n" + b"0" * (MAX_AVATAR_SOURCE_BYTES + 1),
            "avatar_too_large",
            413,
            id="oversized-png",
        ),
        (b"GIF89a" + b"0" * 32, "avatar_format_unsupported", 415),
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "avatar_format_unsupported", 415),
        (b"RIFF\x00\x00\x00\x00WAVEjunk", "avatar_format_unsupported", 415),
        (b"\x89PNG\r\n\x1a\n" + b"garbage" * 8, "avatar_decode_failed", 415),
    ],
)
def test_normalize_avatar_rejects_unsafe_inputs(payload: bytes, code: str, status: int) -> None:
    from app.avatar_upload import AvatarValidationError

    with pytest.raises(AvatarValidationError) as info:
        normalize_avatar(payload)
    assert info.value.code == code
    assert info.value.status_code == status


def test_normalize_avatar_rejects_decompression_bomb_before_decoding() -> None:
    from app.avatar_upload import AvatarValidationError

    oversize = _png(4100, 4100)
    with pytest.raises(AvatarValidationError) as info:
        normalize_avatar(oversize)
    assert info.value.code == "avatar_too_many_pixels"
    assert info.value.status_code == 413


@pytest.fixture
def avatar_client(tmp_path: Path) -> Iterator[TestClient]:
    app, _ = _make_app(tmp_path)
    with TestClient(app) as client:
        _login(client, "owner")
        _bind_avatar_profile(client, tmp_path)
        client.cookies.clear()
        yield client


@pytest.fixture
def alice_client(avatar_client: TestClient) -> TestClient:
    _login(avatar_client, "alice")
    return avatar_client


def test_upload_requires_login_and_feature_flag(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    with TestClient(app) as client:
        assert _upload(client, _png(8, 8)).status_code == 401

    disabled_app, _ = _make_app(tmp_path, avatar_upload_enabled=False)
    with TestClient(disabled_app) as client:
        _login(client, "owner")
        _bind_avatar_profile(client, tmp_path)
        client.cookies.clear()
        _login(client, "alice")
        disabled = _upload(client, _png(8, 8))
        assert disabled.status_code == 403
        assert _json_object(disabled.json())["code"] == "avatar_upload_disabled"
        assert disabled.headers["cache-control"] == "private, no-store"


def test_upload_rejects_before_multipart_parsing_when_gated_or_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, avatar_client: TestClient
) -> None:
    client = avatar_client
    app = _app(client)

    schema = app.openapi()["paths"]["/v1/me/avatar"]["post"]["requestBody"]["content"]
    assert "multipart/form-data" in schema
    assert schema["multipart/form-data"]["schema"]["properties"]["file"]["format"] == "binary"

    def fail_form(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("multipart body must not be parsed before auth and size gates")

    monkeypatch.setattr(Request, "form", fail_form)

    anonymous = client.post("/v1/me/avatar", files={"file": ("a.png", _png(8, 8), "image/png")})
    assert anonymous.status_code == 401

    _login(client, "alice")
    oversized_declared = client.post(
        "/v1/me/avatar",
        files={"file": ("a.png", _png(8, 8), "image/png")},
        headers={"Content-Length": str(MAX_AVATAR_SOURCE_BYTES + 1024 * 1024)},
    )
    assert oversized_declared.status_code == 413
    assert _json_object(oversized_declared.json())["code"] == "avatar_too_large"

    disabled_app, _ = _make_app(tmp_path, avatar_upload_enabled=False)
    with TestClient(disabled_app) as disabled_client:
        _login(disabled_client, "alice")
        disabled = _upload(disabled_client, _png(8, 8))
    assert disabled.status_code == 403
    assert _json_object(disabled.json())["code"] == "avatar_upload_disabled"

    monkeypatch.undo()
    missing_file = client.post("/v1/me/avatar", data={"note": "no-file"})
    assert missing_file.status_code == 422
    assert _json_object(missing_file.json())["code"] == "avatar_file_required"


def test_upload_returns_503_when_avatar_purpose_is_unbound(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    with TestClient(app) as client:
        _login(client, "alice")
        response = _upload(client, _png(8, 8))
        assert response.status_code == 503
        assert _json_object(response.json())["code"] == "avatar_storage_unbound"


def test_upload_persists_avatar_and_public_read_serves_webp(alice_client: TestClient) -> None:
    client = alice_client
    store, storage, portal = _storage_context(client)

    response = _upload(client, _png(300, 120))
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "private, no-store"
    body = _json_object(response.json())
    avatar = _json_object(body["avatar"])
    assert avatar["width"] == 120 and avatar["height"] == 120
    assert avatar["content_type"] == "image/webp"
    avatar_url = avatar["url"]
    assert isinstance(avatar_url, str)
    assert avatar_url.startswith("/v1/storage/public/")

    user = _json_object(body["user"])
    assert user["effective_avatar_url"] == avatar_url
    assert user["avatar_backend"] == "uploaded"
    for internal in (
        "uploaded_avatar_object_id",
        "uploaded_avatar_profile_id",
        "uploaded_avatar_sha256",
        "uploaded_avatar_updated_at",
    ):
        assert internal not in user

    public_request = client.build_request("GET", avatar_url)
    public_request.headers.pop("cookie", None)
    public = client.send(public_request)
    assert public.status_code == 200
    assert public.headers["content-type"] == "image/webp"
    assert public.headers["cache-control"] == "public, max-age=3600"
    public_image = Image.open(io.BytesIO(public.content))
    assert public_image.size == (120, 120)

    user_id = user["id"]
    assert isinstance(user_id, str)
    stored = store.get_user_by_id(user_id)
    assert stored is not None
    assert stored["uploaded_avatar_sha256"] == avatar["sha256"]
    assert stored["uploaded_avatar_profile_id"] == "avatars"
    record = portal.call(
        partial(
            storage.repository.find_active_object,
            profile_id="avatars",
            namespace=f"users/{user_id}",
            key=f"{avatar['sha256']}.webp",
        )
    )
    assert record is not None and record.owner_type == "user_avatar"

    me = _json_object(client.get("/v1/me").json())
    assert me["effective_avatar_url"] == avatar_url


def test_reuploading_identical_image_reuses_object_and_delete_falls_back(
    alice_client: TestClient,
) -> None:
    client = alice_client

    content = _png(90, 90)
    first = _json_object(_upload(client, content).json())
    second = _upload(client, content)
    assert second.status_code == 201
    second_body = _json_object(second.json())
    first_user = _json_object(first["user"])
    second_user = _json_object(second_body["user"])
    assert second_user["uploaded_avatar_url"] == first_user["uploaded_avatar_url"]
    first_avatar = _json_object(first["avatar"])
    second_avatar = _json_object(second_body["avatar"])
    assert second_avatar["sha256"] == first_avatar["sha256"]

    removed = client.delete("/v1/me/avatar")
    assert removed.status_code == 200, removed.text
    assert removed.headers["cache-control"] == "private, no-store"
    removed_body = _json_object(removed.json())
    removed_user = _json_object(removed_body["user"])
    assert removed_user["effective_avatar_url"] == ""
    assert removed_user["avatar_backend"] == "oauth"

    again = client.delete("/v1/me/avatar")
    assert again.status_code == 404
    assert _json_object(again.json())["code"] == "avatar_not_uploaded"


def test_upload_rejects_invalid_files_through_http(alice_client: TestClient) -> None:
    client = alice_client

    oversized = _upload(client, b"\x89PNG\r\n\x1a\n" + b"0" * (MAX_AVATAR_SOURCE_BYTES + 1))
    assert oversized.status_code == 413
    assert _json_object(oversized.json())["code"] == "avatar_too_large"

    declared = client.post(
        "/v1/me/avatar",
        files={"file": ("a.png", _png(8, 8), "image/png")},
        headers={"Content-Length": str(MAX_AVATAR_SOURCE_BYTES + 1024 * 1024)},
    )
    assert declared.status_code == 413

    fake_png = _upload(client, b"\x89PNG\r\n\x1a\n" + b"garbage" * 8)
    assert fake_png.status_code == 415
    assert _json_object(fake_png.json())["code"] == "avatar_decode_failed"

    gif = _upload(client, b"GIF89a" + b"0" * 32, name="a.gif", mime="image/gif")
    assert gif.status_code == 415

    me_after = _json_object(client.get("/v1/me").json())
    assert me_after["uploaded_avatar_url"] == ""


def test_upload_rate_limit_counts_rejected_requests_too(alice_client: TestClient) -> None:
    client = alice_client

    # A rejected upload still burns a quota slot: the first request carries a forged MIME
    # type and answers 415, so only AVATAR_UPLOADS_PER_HOUR - 1 valid uploads may succeed
    # afterwards and the very last one must hit the 429 wall.
    rejected = _upload(client, b"GIF89a" + b"0" * 64, name="forged.webp", mime="image/webp")
    assert rejected.status_code == 415
    statuses = [
        _upload(client, _webp(20 + index, 20), name=f"{index}.webp", mime="image/webp").status_code
        for index in range(AVATAR_UPLOADS_PER_HOUR - 1)
    ]
    assert statuses == [201] * (AVATAR_UPLOADS_PER_HOUR - 1)
    limited = _upload(client, _webp(64, 64), name="over.webp", mime="image/webp")
    assert limited.status_code == 429
    error = _json_object(limited.json())
    assert error["code"] == "avatar_upload_rate_limited"
    assert error["retry_after"] == 3600


def test_storage_failure_leaves_user_untouched_and_cleans_pending(alice_client: TestClient) -> None:
    client = alice_client
    store, storage, portal = _storage_context(client)
    alice = next(user for user in store.list_users() if user["internal_username"] == "alice")
    driver = storage.service.driver_for_purpose(StoragePurpose.AVATAR)
    original_driver_put = driver.put_object
    written_target: dict[str, str] = {}

    async def write_then_fail(
        key: str, data: bytes | AsyncIterable[bytes], *, namespace: str = "", **kwargs
    ) -> Never:
        await original_driver_put(key, data, namespace=namespace, **kwargs)
        written_target["namespace"] = namespace
        written_target["key"] = key
        raise ObjectStorageError("imgbed_capability_check_failed", "simulated")

    with patch.object(driver, "put_object", write_then_fail):
        response = _upload(client, _png(50, 50))
    assert response.status_code == 503
    assert _json_object(response.json())["code"] == "imgbed_capability_check_failed"
    alice_after = store.get_user_by_id(alice["id"])
    assert alice_after is not None and alice_after["uploaded_avatar_url"] == ""
    assert written_target

    async def assert_cleaned() -> None:
        active = await storage.repository.list_objects(
            status=StorageObjectStatus.ACTIVE, purpose=StoragePurpose.AVATAR
        )
        pending = await storage.repository.list_objects(
            status=StorageObjectStatus.PENDING, purpose=StoragePurpose.AVATAR
        )
        stat = await driver.stat_object(
            written_target["key"], namespace=written_target["namespace"]
        )
        assert active == []
        assert pending == []
        assert stat is None

    portal.call(assert_cleaned)


def test_storage_failure_on_reupload_preserves_existing_active_avatar(
    alice_client: TestClient,
) -> None:
    client = alice_client
    store, storage, portal = _storage_context(client)
    user_id = _user_id(client.get("/v1/me"))

    payload = _png(52, 52)
    first = _upload(client, payload)
    assert first.status_code == 201, first.text
    first_body = _json_object(first.json())
    first_avatar = _json_object(first_body["avatar"])
    first_url = first_avatar["url"]
    assert isinstance(first_url, str)
    first_sha = first_avatar["sha256"]

    service = storage.service

    async def failing_put(*_args: object, **_kwargs: object) -> Never:
        raise ObjectStorageError("imgbed_capability_check_failed", "transient outage")

    with patch.object(service, "put_object", failing_put):
        second = _upload(client, payload)
    assert second.status_code == 503
    assert _json_object(second.json())["code"] == "imgbed_capability_check_failed"

    async def assert_existing_preserved() -> None:
        driver = service.driver_for_purpose(StoragePurpose.AVATAR)
        active = await storage.repository.list_objects(
            status=StorageObjectStatus.ACTIVE, purpose=StoragePurpose.AVATAR
        )
        stat = await driver.stat_object(f"{first_sha}.webp", namespace=f"users/{user_id}")
        assert len(active) == 1
        assert stat is not None

    portal.call(assert_existing_preserved)
    stored_user = store.get_user_by_id(user_id)
    assert stored_user is not None and stored_user["uploaded_avatar_url"] == first_url
    client.cookies.clear()
    public = client.get(first_url)
    assert public.status_code == 200
    assert public.headers["content-type"] == "image/webp"


def test_verification_failure_cleans_newly_created_orphan_object(alice_client: TestClient) -> None:
    client = alice_client
    store, storage, portal = _storage_context(client)
    user_id = _user_id(client.get("/v1/me"))
    driver = storage.service.driver_for_purpose(StoragePurpose.AVATAR)
    original_driver_put = driver.put_object
    written_target: dict[str, str] = {}

    async def mismatched_put(
        key: str, data: bytes | AsyncIterable[bytes], *, namespace: str = "", **kwargs
    ) -> StoredObject:
        stored = await original_driver_put(key, data, namespace=namespace, **kwargs)
        written_target["namespace"] = namespace
        written_target["key"] = key
        return replace(stored, size_bytes=stored.size_bytes + 1)

    with patch.object(driver, "put_object", mismatched_put):
        response = _upload(client, _png(56, 56))
    assert response.status_code == 503
    assert _json_object(response.json())["code"] == "avatar_verification_failed"
    assert written_target

    async def assert_orphan_discarded() -> None:
        active = await storage.repository.list_objects(
            status=StorageObjectStatus.ACTIVE, purpose=StoragePurpose.AVATAR
        )
        pending = await storage.repository.list_objects(
            status=StorageObjectStatus.PENDING, purpose=StoragePurpose.AVATAR
        )
        stat = await driver.stat_object(
            written_target["key"], namespace=written_target["namespace"]
        )
        assert active == []
        assert pending == []
        assert stat is None

    portal.call(assert_orphan_discarded)
    stored_user = store.get_user_by_id(user_id)
    assert stored_user is not None and stored_user["uploaded_avatar_url"] == ""


def test_database_failure_removes_uploaded_object(alice_client: TestClient) -> None:
    client = alice_client
    store, storage, portal = _storage_context(client)

    alice = next(user for user in store.list_users() if user["internal_username"] == "alice")

    def failing_set(*_args: object, **_kwargs: object) -> Never:
        raise RuntimeError("database down")

    with patch.object(store, "set_user_uploaded_avatar", failing_set):
        response = _upload(client, _png(40, 40))
    assert response.status_code == 503
    assert _json_object(response.json())["code"] == "avatar_persist_failed"

    async def assert_orphan_removed() -> None:
        active = await storage.repository.list_objects(
            status=StorageObjectStatus.ACTIVE, purpose=StoragePurpose.AVATAR
        )
        assert active == []
        deleted = await storage.repository.list_objects(
            status=StorageObjectStatus.DELETED, purpose=StoragePurpose.AVATAR
        )
        assert [record.owner_type for record in deleted] == ["user_avatar"]
        driver = storage.service.driver_for_purpose(StoragePurpose.AVATAR)
        stat = await driver.stat_object(deleted[0].key, namespace=deleted[0].namespace)
        assert stat is None

    portal.call(assert_orphan_removed)
    alice_after = store.get_user_by_id(alice["id"])
    assert alice_after is not None and alice_after["uploaded_avatar_url"] == ""


def test_reuploaded_same_content_keeps_existing_object(alice_client: TestClient) -> None:
    client = alice_client
    store, storage, portal = _storage_context(client)

    # The second upload carries the same content: the storage layer reuses the object and the
    # cleanup guard must not delete what the user row still points at.
    _upload(client, _png(50, 50))
    stale = store.get_user_by_id(_user_id(client.get("/v1/me")))
    assert stale is not None

    def failing_set(*_args: object, **_kwargs: object) -> Never:
        raise RuntimeError("connection dropped")

    with patch.object(store, "set_user_uploaded_avatar", failing_set):
        second = _upload(client, _png(50, 50))
    assert second.status_code == 503
    assert _json_object(second.json())["code"] == "avatar_persist_failed"

    async def assert_object_alive() -> None:
        driver = storage.service.driver_for_purpose(StoragePurpose.AVATAR)
        active = await storage.repository.list_objects(
            status=StorageObjectStatus.ACTIVE, purpose=StoragePurpose.AVATAR
        )
        assert len(active) == 1
        stat = await driver.stat_object(active[0].key, namespace=active[0].namespace)
        assert stat is not None

    portal.call(assert_object_alive)
    # The first avatar is still fully intact on the user row.
    stored_after = store.get_user_by_id(stale["id"])
    assert stored_after is not None
    assert stored_after["uploaded_avatar_url"] == stale["uploaded_avatar_url"]


def test_ambiguous_commit_keeps_object(alice_client: TestClient) -> None:
    client = alice_client
    store, storage, portal = _storage_context(client)
    user_id = _user_id(client.get("/v1/me"))

    # The database commit lands but its response is lost: the user already points at the new
    # object, so the cleanup guard must keep the remote object instead of deleting it.
    original_set = store.set_user_uploaded_avatar

    def committing_set(user_id: str, **fields: str) -> Never:
        original_set(user_id, **fields)
        raise RuntimeError("response lost")

    with patch.object(store, "set_user_uploaded_avatar", committing_set):
        response = _upload(client, _png(44, 44))
    assert response.status_code == 503

    async def assert_kept() -> None:
        active = await storage.repository.list_objects(
            status=StorageObjectStatus.ACTIVE, purpose=StoragePurpose.AVATAR
        )
        assert len(active) == 1
        driver = storage.service.driver_for_purpose(StoragePurpose.AVATAR)
        stat = await driver.stat_object(active[0].key, namespace=active[0].namespace)
        assert stat is not None

    portal.call(assert_kept)
    stored_user = store.get_user_by_id(user_id)
    assert stored_user is not None and stored_user["uploaded_avatar_url"]


def test_concurrent_uploads_only_one_lands_and_other_reports_conflict(
    avatar_client: TestClient,
) -> None:
    client = avatar_client
    store, storage, portal = _storage_context(client)

    loser_image = _png(70, 70, color=(200, 10, 10))
    winner_image = _png(70, 70, color=(1, 2, 3))
    loser_sha = normalize_avatar(loser_image).sha256
    winner_sha = normalize_avatar(winner_image).sha256

    async def run_concurrent() -> tuple[httpx.Response, httpx.Response, str]:
        service = storage.service
        original_put = service.put_object
        loser_stored = asyncio.Event()
        winner_committed = asyncio.Event()

        async def coordinated_put(*, key: str, **kwargs) -> StoredObject:
            stored = await original_put(key=key, **kwargs)
            if key == f"{loser_sha}.webp":
                loser_stored.set()
                await winner_committed.wait()
            return stored

        transport = httpx.ASGITransport(app=_app(client))
        with patch.object(service, "put_object", coordinated_put):
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as async_client:
                login = await async_client.post(
                    "/v1/auth/internal/login",
                    json={"username": "alice", "password": "password123"},
                )
                assert login.status_code == 200, login.text
                me = await async_client.get("/v1/me")
                user_id = _user_id(me)

                async def run_loser() -> httpx.Response:
                    return await async_client.post(
                        "/v1/me/avatar",
                        files={"file": ("loser.png", loser_image, "image/png")},
                    )

                async def run_winner() -> httpx.Response:
                    await loser_stored.wait()
                    try:
                        return await async_client.post(
                            "/v1/me/avatar",
                            files={"file": ("winner.png", winner_image, "image/png")},
                        )
                    finally:
                        winner_committed.set()

                loser_resp, winner_resp = await asyncio.gather(run_loser(), run_winner())
                return loser_resp, winner_resp, user_id

    loser_resp, winner_resp, user_id = portal.call(run_concurrent)
    assert winner_resp.status_code == 201, winner_resp.text
    assert loser_resp.status_code == 409, loser_resp.text
    assert _json_object(loser_resp.json())["code"] == "avatar_upload_conflict"

    winner_body = _json_object(winner_resp.json())
    winner_avatar = _json_object(winner_body["avatar"])
    winner_url = winner_avatar["url"]
    assert isinstance(winner_url, str)
    stored_user = store.get_user_by_id(user_id)
    assert stored_user is not None
    assert stored_user["uploaded_avatar_url"] == winner_url
    assert stored_user["uploaded_avatar_sha256"] == winner_sha

    async def assert_winner_kept_and_loser_removed() -> None:
        driver = storage.service.driver_for_purpose(StoragePurpose.AVATAR)
        active = await storage.repository.list_objects(
            status=StorageObjectStatus.ACTIVE, purpose=StoragePurpose.AVATAR
        )
        deleted = await storage.repository.list_objects(
            status=StorageObjectStatus.DELETED, purpose=StoragePurpose.AVATAR
        )
        winner_stat = await driver.stat_object(f"{winner_sha}.webp", namespace=f"users/{user_id}")
        loser_stat = await driver.stat_object(f"{loser_sha}.webp", namespace=f"users/{user_id}")
        assert [record.sha256 for record in active] == [winner_sha]
        assert [record.sha256 for record in deleted] == [loser_sha]
        assert winner_stat is not None
        assert loser_stat is None

    portal.call(assert_winner_kept_and_loser_removed)
    public = client.get(winner_url)
    assert public.status_code == 200
    assert public.headers["content-type"] == "image/webp"


def test_profile_patch_rejects_avatar_url(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    with TestClient(app) as client:
        _login(client, "alice")
        response = client.patch("/v1/me/profile", json={"avatar_url": "https://evil.example/x.png"})
        assert response.status_code == 400
        error = _json_object(response.json())["error"]
        assert isinstance(error, str)
        assert "avatar_url" in error
        ok = client.patch("/v1/me/profile", json={"github_name": "Alice"})
        assert ok.status_code == 200
    assert _json_object(ok.json())["github_name"] == "Alice"


def test_merge_transfers_uploaded_avatar_when_target_has_none(alice_client: TestClient) -> None:
    client = alice_client
    store, _, _ = _storage_context(client)
    alice_id = _user_id(client.get("/v1/me"))

    uploaded = _json_object(_upload(client, _png(60, 60)).json())
    uploaded_user = _json_object(uploaded["user"])
    assert uploaded_user["uploaded_avatar_url"]

    bob = store.upsert_github_user(
        {
            "id": "9999",
            "login": "bob",
            "name": "Bob",
            "email": "",
            "avatar_url": "",
        }
    )
    merged = store.merge_user_into_user(alice_id, bob["id"])
    assert merged is not None
    assert merged["uploaded_avatar_url"] == uploaded_user["uploaded_avatar_url"]
    assert merged["uploaded_avatar_object_id"]
    assert merged["uploaded_avatar_object_id"] != ""
    alice_after_merge = store.get_user_by_id(alice_id)
    assert alice_after_merge is None
