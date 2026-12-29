from __future__ import annotations

import hashlib
import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.comment_image_routes import COMMENT_IMAGE_UPLOADS_PER_HOUR
from app.comment_image_upload import (
    MAX_COMMENT_IMAGE_BYTES,
    MAX_COMMENT_IMAGE_EDGE,
    CommentImageValidationError,
    normalize_comment_image,
)
from app.config import load_settings
from app.main import create_app
from app.object_storage.models import StoragePurpose
from app.store import InMemoryMarketStore
from tests.support.accounts import fixture_password_hash

pytestmark = [pytest.mark.unit, pytest.mark.filterwarnings("ignore::DeprecationWarning")]


def _png(width: int, height: int, color=(10, 180, 90)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg_with_exif(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x9286] = "comment secret note"
    image = Image.new("RGB", (width, height))
    image.paste(Image.new("RGB", (width // 2, height), (255, 0, 0)), (0, 0))
    image.save(buffer, format="JPEG", exif=exif, quality=95)
    return buffer.getvalue()


def _webp(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", (width, height), (20, 120, 220, 128)).save(buffer, format="WEBP", quality=90)
    return buffer.getvalue()


def _make_app(tmp_path: Path, *, comments_enabled: bool = True):
    store = InMemoryMarketStore()
    store.create_internal_admin("owner", fixture_password_hash("password123"))
    store.create_internal_user("alice", fixture_password_hash("password123"))
    base = load_settings()
    settings = base.with_updates(
        enable_dev_auth=True,
        market_comments_enabled=comments_enabled,
        oauth_credential_key="comment-image-test-key",
        database_url="postgresql://unused:unused@localhost/unused",
        artifacts=replace(base.artifacts, enabled=True, local_root=str(tmp_path / "objects")),
    )
    return create_app(settings=settings, store=store), store


def _login(client: TestClient, username: str) -> None:
    response = client.post(
        "/v1/auth/internal/login",
        json={"username": username, "password": "password123"},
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


def _upload(client: TestClient, content: bytes, *, name: str = "shot.png", mime: str = "image/png"):
    return client.post("/v1/comments/images", files={"file": (name, content, mime)})


def test_normalize_comment_image_preserves_aspect_ratio_orients_and_strips_exif() -> None:
    normalized = normalize_comment_image(_jpeg_with_exif(3000, 1500))
    assert normalized.content_type == "image/webp"
    assert max(normalized.width, normalized.height) == MAX_COMMENT_IMAGE_EDGE
    # Orientation 6 rotates 3000x1500 to portrait 1500x3000 -> scaled to 1024x2048.
    assert normalized.width == 1024
    assert normalized.height == 2048
    assert b"comment secret note" not in normalized.content

    decoded = Image.open(io.BytesIO(normalized.content))
    assert decoded.size == (1024, 2048)
    assert not decoded.getexif()


def test_normalize_comment_image_rejects_oversized_invalid_and_decompression_bombs() -> None:
    with pytest.raises(CommentImageValidationError) as empty_err:
        normalize_comment_image(b"")
    assert empty_err.value.status_code == 400

    with pytest.raises(CommentImageValidationError) as big_err:
        normalize_comment_image(b"x" * (MAX_COMMENT_IMAGE_BYTES + 1))
    assert big_err.value.status_code == 413

    with pytest.raises(CommentImageValidationError) as svg_err:
        normalize_comment_image(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
    assert svg_err.value.status_code == 415

    gif = io.BytesIO()
    Image.new("RGB", (8, 8)).save(gif, format="GIF")
    with pytest.raises(CommentImageValidationError) as gif_err:
        normalize_comment_image(gif.getvalue())
    assert gif_err.value.status_code == 415

    spoofed = b"\x89PNG\r\n\x1a\n" + _webp(8, 8)
    with pytest.raises(CommentImageValidationError) as spoof_err:
        normalize_comment_image(spoofed)
    assert spoof_err.value.status_code == 415

    huge = _png(5000, 5000)
    with pytest.raises(CommentImageValidationError) as pixel_err:
        normalize_comment_image(huge)
    assert pixel_err.value.status_code == 413


def test_comment_image_upload_gates_storage_validation_and_public_fetch(tmp_path: Path) -> None:
    app, store = _make_app(tmp_path)
    with TestClient(app) as client:
        unauth = _upload(client, _png(16, 12))
        assert unauth.status_code == 401

        _login(client, "owner")
        unbound = _upload(client, _png(16, 12))
        assert unbound.status_code == 503
        assert unbound.headers["cache-control"] == "private, no-store"

        _bind_avatar_profile(client, tmp_path)

        schema = app.openapi()["paths"]["/v1/comments/images"]["post"]["requestBody"]["content"]
        assert "multipart/form-data" in schema

        missing = client.post("/v1/comments/images", data={"note": "missing"})
        assert missing.status_code == 422
        assert missing.headers["cache-control"] == "private, no-store"

        bad_type = _upload(client, b"<svg></svg>", name="evil.svg", mime="image/svg+xml")
        assert bad_type.status_code == 415
        assert bad_type.headers["cache-control"] == "private, no-store"

        oversized_header = client.post(
            "/v1/comments/images",
            headers={"Content-Length": str(MAX_COMMENT_IMAGE_BYTES + 128 * 1024)},
            content=b"0",
        )
        assert oversized_header.status_code == 413
        assert oversized_header.headers["cache-control"] == "private, no-store"

        first = _upload(client, _png(120, 60), name="demo.png", mime="image/png")
        assert first.status_code == 201, first.text
        assert first.headers["cache-control"] == "private, no-store"
        payload = first.json()
        assert payload["url"].startswith("/v1/storage/public/")
        assert payload["content_type"] == "image/webp"
        assert (payload["width"], payload["height"]) == (120, 60)

        fetched = client.get(payload["url"])
        assert fetched.status_code == 200
        assert fetched.headers["content-type"] == "image/webp"

        # Content-addressed storage reuses the exact same URL for identical bytes from the user.
        duplicate = _upload(client, _png(120, 60), name="demo.png", mime="image/png")
        assert duplicate.status_code == 201
        assert duplicate.json()["url"] == payload["url"]

        # Muted users cannot upload comment images.
        _login(client, "alice")
        alice = store.get_user_by_github_login("alice") or store.get_user_by_internal_username(
            "alice"
        )
        owner = store.get_user_by_internal_username("owner")
        assert alice is not None and owner is not None
        store.mute_user(
            alice["id"],
            (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            owner["id"],
            "spam",
        )
        muted = _upload(client, _webp(32, 32), name="shot.webp", mime="image/webp")
        assert muted.status_code == 403
        assert muted.headers["cache-control"] == "private, no-store"
        store.unmute_user(alice["id"])

        for _ in range(COMMENT_IMAGE_UPLOADS_PER_HOUR):
            ok = _upload(client, _webp(24, 24), name="shot.webp", mime="image/webp")
            assert ok.status_code == 201
        limited = _upload(client, _webp(24, 24), name="shot.webp", mime="image/webp")
        assert limited.status_code == 429
        assert limited.headers["cache-control"] == "private, no-store"


def test_comment_image_upload_rejected_when_comments_disabled(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path, comments_enabled=False)
    with TestClient(app) as client:
        _login(client, "alice")
        res = _upload(client, _png(16, 16))
        assert res.status_code == 403
        assert res.headers["cache-control"] == "private, no-store"


def test_comment_image_dedicated_binding_fallback_migration_and_unbind(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    manager = app.state.storage_manager
    with TestClient(app) as client:
        _login(client, "owner")

        # 1. Dedicated profile works even when avatar purpose is completely unbound.
        for pid in ("comment-a", "comment-b", "avatars"):
            created = client.post(
                "/v1/admin/storage/profiles",
                json={
                    "id": pid,
                    "name": pid,
                    "backend": "local",
                    "config": {"mode": "filesystem", "root": str(tmp_path / pid)},
                },
            )
            assert created.status_code == 201, created.text

        bind_a = client.put(
            "/v1/admin/storage/bindings/comment-image",
            json={"profile_id": "comment-a"},
        )
        assert bind_a.status_code == 200, bind_a.text
        assert bind_a.json()["binding"]["profile_id"] == "comment-a"

        uploaded_a = _upload(client, _png(40, 30, (255, 0, 0)), name="a.png")
        assert uploaded_a.status_code == 201, uploaded_a.text
        url_a = uploaded_a.json()["url"]
        obj_id_a = url_a.rsplit("/", 1)[-1]
        rec_a = manager.service.get_object_record(obj_id_a)
        assert rec_a is not None
        assert rec_a.purpose == StoragePurpose.COMMENT_IMAGE
        assert rec_a.profile_id == "comment-a"

        # 2. Rebinding comment-image from comment-a -> comment-b creates and runs a migration.
        bind_b = client.put(
            "/v1/admin/storage/bindings/comment-image",
            json={"profile_id": "comment-b", "run_immediately": True},
        )
        assert bind_b.status_code == 200, bind_b.text
        migration = bind_b.json()["migration"]
        assert migration is not None
        assert migration["purpose"] == "comment-image"
        assert migration["status"] == "completed"
        assert migration["completed_count"] == 1
        assert client.get(url_a).status_code == 200

        uploaded_b = _upload(client, _png(44, 30, (0, 0, 255)), name="b.png")
        assert uploaded_b.status_code == 201, uploaded_b.text
        url_b = uploaded_b.json()["url"]
        obj_id_b = url_b.rsplit("/", 1)[-1]
        rec_b = manager.service.get_object_record(obj_id_b)
        assert rec_b is not None
        assert rec_b.purpose == StoragePurpose.COMMENT_IMAGE
        assert rec_b.profile_id == "comment-b"

        # 3. Non-core-admin cannot unbind; required purposes return 400 when unbinding.
        _login(client, "alice")
        forbidden_unbind = client.delete("/v1/admin/storage/bindings/comment-image")
        assert forbidden_unbind.status_code == 403

        _login(client, "owner")
        cannot_unbind_avatar = client.delete("/v1/admin/storage/bindings/avatar")
        assert cannot_unbind_avatar.status_code == 400
        assert cannot_unbind_avatar.json()["code"] == "storage_purpose_cannot_unbind"
        assert cannot_unbind_avatar.headers["cache-control"] == "private, no-store"

        # 4. Bind avatar, then unbind comment-image so uploads fall back to avatar while keeping old objects readable.
        assert (
            client.put(
                "/v1/admin/storage/bindings/avatar", json={"profile_id": "avatars"}
            ).status_code
            == 200
        )
        unbound = client.delete("/v1/admin/storage/bindings/comment-image")
        assert unbound.status_code == 200, unbound.text
        assert unbound.headers["cache-control"] == "private, no-store"
        assert unbound.json()["binding"]["profile_id"] == ""
        assert unbound.json()["fallback_purpose"] == "avatar"

        bindings = {
            item["purpose"]: item["profile_id"]
            for item in client.get("/v1/admin/storage/bindings").json()["items"]
        }
        assert bindings["comment-image"] == ""
        assert bindings["avatar"] == "avatars"

        uploaded_fallback = _upload(client, _png(48, 30, (0, 255, 0)), name="fallback.png")
        assert uploaded_fallback.status_code == 201, uploaded_fallback.text
        url_fallback = uploaded_fallback.json()["url"]
        rec_fallback = manager.service.get_object_record(url_fallback.rsplit("/", 1)[-1])
        assert rec_fallback is not None
        assert rec_fallback.purpose == StoragePurpose.AVATAR
        assert rec_fallback.profile_id == "avatars"

        # All previously uploaded comment images remain publicly readable.
        assert client.get(url_a).status_code == 200
        assert client.get(url_b).status_code == 200
        assert client.get(url_fallback).status_code == 200


def test_comment_image_accepts_imgbed_profile_binding(tmp_path: Path) -> None:
    files: dict[str, bytes] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/upload":
            folder = request.url.params.get("uploadFolder", "").strip("/")
            raw = request.content
            key = f"{folder}/img-{len(files)}.bin" if folder else f"img-{len(files)}.bin"
            # Preserve requested filename for multipart uploads when present.
            if b'filename="' in raw:
                marker = raw.split(b'filename="', 1)[1].split(b'"', 1)[0].decode("utf-8", "ignore")
                file_body = raw.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
                key = f"{folder}/{marker}" if folder else marker
                files[key] = file_body
            else:
                files[key] = raw
            return httpx.Response(200, json=[{"src": f"/file/{key}"}])
        if request.url.path.startswith("/file/"):
            rel = request.url.path.removeprefix("/file/")
            payload = files.get(rel)
            if payload is None:
                return httpx.Response(404)
            return httpx.Response(200, content=payload, headers={"Content-Type": "image/webp"})
        if request.url.path.startswith("/api/manage/delete/"):
            rel = request.url.path.removeprefix("/api/manage/delete/")
            files.pop(rel, None)
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404, text=json.dumps({"error": "not found"}))

    transport = httpx.MockTransport(_handler)
    app, _ = _make_app(tmp_path)
    app.state.storage_manager._imgbed_client_factory = lambda _p, _c: httpx.AsyncClient(
        transport=transport
    )
    with TestClient(app) as client:
        _login(client, "owner")
        created = client.post(
            "/v1/admin/storage/profiles",
            json={
                "id": "imgbed-comments",
                "name": "ImgBed Comments",
                "backend": "imgbed",
                "config": {
                    "base_url": "https://imgbed.example.com",
                    "upload_folder": "astrhub/comments",
                    "scopes": ["upload"],
                    "image_variants_enabled": True,
                },
                "secret": {"token": "tok-comments"},
            },
        )
        assert created.status_code == 201, created.text

        # Binding runs ImgBed health probe automatically when health_status != healthy.
        bound = client.put(
            "/v1/admin/storage/bindings/comment-image",
            json={"profile_id": "imgbed-comments"},
        )
        assert bound.status_code == 200, bound.text
        assert bound.json()["binding"]["profile_id"] == "imgbed-comments"

        uploaded = _upload(client, _png(32, 24), name="comment.png")
        assert uploaded.status_code == 201, uploaded.text
        digest_keys = [
            key
            for key, content in files.items()
            if key.startswith("astrhub/comments/comments/")
            and hashlib.sha256(content).hexdigest() == uploaded.json()["sha256"]
        ]
        assert len(digest_keys) == 1
        assert client.get(uploaded.json()["url"]).status_code == 200
