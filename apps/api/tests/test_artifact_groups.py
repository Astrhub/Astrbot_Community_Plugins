from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.artifacts.repository import InMemoryArtifactRepository, PgArtifactRepository
from test_advanced_artifact_postgres import (
    RepositoryStore,
    begin_test_transaction,
    database_url,
)
from test_artifact_routes import _artifact_app

GROUPS = "/v1/admin/artifact-groups"
ALICE_PLUGIN_ID = "astrbot_plugin_advanced_alice"
REVIEWER_PLUGIN_ID = "astrbot_plugin_advanced_reviewer"
VERSIONS = f"{GROUPS}/{ALICE_PLUGIN_ID}/versions"
NAME = "astrbot_plugin_advanced"
OWNERS = {ALICE_PLUGIN_ID: "alice", REVIEWER_PLUGIN_ID: "reviewer"}
REPOS = {key: f"https://github.com/{owner}/{NAME}" for key, owner in OWNERS.items()}


def _fastapi_app(client: TestClient) -> FastAPI:
    app = client.app
    assert isinstance(app, FastAPI)
    return app


def login(client: TestClient, role: str) -> None:
    app = _fastapi_app(client)
    store = app.state.store
    user = store.create_internal_user(f"queue-{role}", "unused", role)
    session = store.create_session(user["id"])
    client.cookies.set(app.state.settings.session_cookie_name, session["token"])


@pytest.mark.unit
def test_queue_permissions_cache_and_query_bounds(tmp_path: Path) -> None:
    with TestClient(_artifact_app(tmp_path)) as client:
        for role, expected in [(None, 401), ("user", 403), ("admin", 200), ("core_admin", 200)]:
            if role is not None:
                login(client, role)
            for path in (GROUPS, VERSIONS):
                response = client.get(path)
                assert response.status_code == expected
                assert response.headers["cache-control"] == "private, no-store"
                if expected == 200:
                    assert response.json() == {
                        "items": [],
                        "limit": 20,
                        "offset": 0,
                        "has_more": False,
                    }

        for path in (GROUPS, VERSIONS):
            for query in ("limit=0", "limit=101", "offset=-1", "status=unknown", "risk_level=all"):
                assert client.get(f"{path}?{query}").status_code == 422

        for params in (
            {"after": "a", "before": "b"},
            {"before": "a", "offset": 1},
            {"after": "x" * 129},
            {"before": "invalid\x00id"},
        ):
            assert client.get(GROUPS, params=params).status_code == 422


async def seed_versions(
    repository: InMemoryArtifactRepository | PgArtifactRepository,
    db: asyncpg.Connection | None = None,
) -> None:
    rows = [
        ("a-other", REVIEWER_PLUGIN_ID, 10, "pending_review", "unpublished", "high"),
        ("z-second", ALICE_PLUGIN_ID, 10, "pending_review", "unpublished", "high"),
        ("z-first", ALICE_PLUGIN_ID, 10, "pending_review", "unpublished", "low"),
        ("00-later", ALICE_PLUGIN_ID, 11, "pending_review", "unpublished", "high"),
        ("failed-processing", ALICE_PLUGIN_ID, 2, "processing_failed", "unpublished", "high"),
        ("failed-publish", ALICE_PLUGIN_ID, 3, "approved", "publish_failed", "low"),
        ("failed-revoke", REVIEWER_PLUGIN_ID, -250, "approved", "revoke_failed", "high"),
    ]
    rows.extend(
        (f"history-{i:03}", ALICE_PLUGIN_ID, i - 200, "rejected", "unpublished", "none")
        for i in reversed(range(105))
    )
    await seed_rows(repository, db, rows)


async def seed_rows(
    repository: InMemoryArtifactRepository | PgArtifactRepository,
    db: asyncpg.Connection | None,
    rows: list[tuple[str, str, int, str, str, str]],
) -> None:
    for number, (artifact_id, plugin_id, minute, status, publication, risk) in enumerate(rows):
        await repository.create_artifact(
            {
                "id": artifact_id,
                "plugin_id": plugin_id,
                "version": f"v1.0.{number}",
                "source_type": "upload",
                "source_repo": REPOS.get(plugin_id, f"https://github.com/alice/{plugin_id}"),
                "quarantine_key": f"private/{artifact_id}.zip",
                "archive_sha256": f"{number:064x}",
                "size_bytes": 128,
            }
        )
        submitted = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=minute)
        if isinstance(repository, InMemoryArtifactRepository):
            repository.artifacts[artifact_id].update(
                created_at=submitted.isoformat(),
                review_status=status,
                publication_status=publication,
                risk_level=risk,
            )
        else:
            assert db is not None
            await db.execute(
                """UPDATE plugin_artifacts SET created_at=$2, review_status=$3,
                          publication_status=$4, risk_level=$5 WHERE id=$1""",
                artifact_id,
                submitted,
                status,
                publication,
                risk,
            )


async def postgres_queue(db: asyncpg.Connection) -> PgArtifactRepository:
    await db.execute(
        """INSERT INTO market_users (id, github_id, github_login, github_name, role)
           VALUES ('owner-1', '100', 'alice', 'Alice', 'user'),
                  ('reviewer-1', '200', 'reviewer', 'Reviewer', 'admin')"""
    )
    await db.execute(
        """INSERT INTO market_plugins
               (id, name, display_name, desc_text, author, repo,
                owner_user_id, owner_github_login, status)
           VALUES ($1, $2, 'Advanced', 'Advanced review fixture', 'Alice', $3,
                   'owner-1', 'alice', 'pending'),
                  ($4, $2, 'Advanced', '', 'Reviewer', $5,
                   'reviewer-1', 'reviewer', 'pending')""",
        ALICE_PLUGIN_ID,
        NAME,
        REPOS[ALICE_PLUGIN_ID],
        REVIEWER_PLUGIN_ID,
        REPOS[REVIEWER_PLUGIN_ID],
    )
    repository = PgArtifactRepository(RepositoryStore(db))
    await seed_versions(repository, db)
    return repository


@pytest.fixture(
    params=[
        pytest.param("memory", marks=pytest.mark.unit),
        pytest.param("postgres", marks=pytest.mark.integration),
    ]
)
def queue_client(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[TestClient]:
    url = database_url() if request.param == "postgres" else None
    app = _artifact_app(tmp_path)
    with TestClient(app) as client:
        login(client, "admin")
        portal = client.portal
        assert portal is not None
        if url is None:
            for plugin_id, owner in OWNERS.items():
                user = app.state.store.upsert_github_user({"login": owner})
                app.state.store.register_plugin(
                    user,
                    {
                        "id": plugin_id,
                        "name": NAME,
                        "author": owner,
                        "repo": REPOS[plugin_id],
                        "desc": "",
                    },
                )
            portal.call(seed_versions, app.state.artifact_runtime.repository)
            yield client
            return

        db, transaction = portal.call(begin_test_transaction, url)
        try:
            app.state.artifact_runtime.service.repository = portal.call(postgres_queue, db)
            yield client
        finally:
            portal.call(transaction.rollback)
            portal.call(db.close)


def group(plugin_id: str, count: int, first: str) -> dict[str, Any]:
    return {
        "plugin_id": plugin_id,
        "plugin_name": NAME,
        "plugin_repo": REPOS[plugin_id],
        "version_count": count,
        "first_artifact_id": first,
    }


def version_ids(page: dict[str, Any]) -> list[str]:
    return [version["id"] for version in page["items"]]


def test_queue_groups_and_versions_page_filtered_results(queue_client: TestClient) -> None:
    def page(path: str, **params: str | int) -> dict[str, Any]:
        response = queue_client.get(path, params=params)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        return response.json()

    first = group(ALICE_PLUGIN_ID, 3, "z-first")
    other = group(REVIEWER_PLUGIN_ID, 1, "a-other")
    assert page(GROUPS) == {"items": [first, other], "limit": 20, "offset": 0, "has_more": False}
    assert page(GROUPS, limit=1) == {"items": [first], "limit": 1, "offset": 0, "has_more": True}
    assert page(GROUPS, limit=1, offset=1) == {
        "items": [other],
        "limit": 1,
        "offset": 1,
        "has_more": False,
    }
    versions = page(VERSIONS, limit=2)
    assert version_ids(versions) == ["z-first", "z-second"]
    assert versions["has_more"] is True
    for version in versions["items"]:
        assert version["plugin_repo"] == REPOS[ALICE_PLUGIN_ID]
        assert "quarantine_key" not in version
    tail = page(VERSIONS, limit=2, offset=2)
    assert version_ids(tail) == ["00-later"]
    assert (tail["limit"], tail["offset"], tail["has_more"]) == (2, 2, False)

    assert page(GROUPS, risk_level="high")["items"] == [
        group(ALICE_PLUGIN_ID, 2, "z-second"),
        other,
    ]
    assert version_ids(page(VERSIONS, risk_level="high")) == ["z-second", "00-later"]
    assert page(GROUPS, status="exceptions")["items"] == [
        group(REVIEWER_PLUGIN_ID, 1, "failed-revoke"),
        group(ALICE_PLUGIN_ID, 2, "failed-processing"),
    ]
    assert version_ids(page(VERSIONS, status="exceptions")) == [
        "failed-processing",
        "failed-publish",
    ]
    revoked = page(f"{GROUPS}/{REVIEWER_PLUGIN_ID}/versions", status="exceptions")
    assert version_ids(revoked) == ["failed-revoke"]
    assert page(GROUPS, status="exceptions", risk_level="low")["items"] == [
        group(ALICE_PLUGIN_ID, 1, "failed-publish"),
    ]
    assert version_ids(page(VERSIONS, status="exceptions", risk_level="low")) == ["failed-publish"]

    assert page(GROUPS, status="rejected")["items"] == [group(ALICE_PLUGIN_ID, 105, "history-000")]
    assert page(GROUPS, status="all")["items"] == [
        group(REVIEWER_PLUGIN_ID, 2, "failed-revoke"),
        group(ALICE_PLUGIN_ID, 110, "history-000"),
    ]
    history = page(VERSIONS, status="all", limit=100)
    assert version_ids(history) == [f"history-{i:03}" for i in range(100)]
    assert history["has_more"] is True
    history_tail = page(VERSIONS, status="all", limit=100, offset=100)
    assert version_ids(history_tail) == [
        *(f"history-{i:03}" for i in range(100, 105)),
        "failed-processing",
        "failed-publish",
        "z-first",
        "z-second",
        "00-later",
    ]
    assert history_tail["has_more"] is False

    legacy = page("/v1/admin/artifacts", limit=1)
    assert set(legacy) == {"items", "limit", "offset"}
    assert legacy["items"][0]["id"] == "failed-revoke"


async def seed_cursor_groups(repository: InMemoryArtifactRepository | PgArtifactRepository) -> None:
    plugins = [f"astrbot_plugin_queue_{i:02}" for i in range(1, 43)]
    db = None
    if isinstance(repository, PgArtifactRepository):
        store = repository.store
        assert store is not None
        db = store.pool.connection
        await db.executemany(
            """INSERT INTO market_plugins
                   (id, name, display_name, desc_text, author, repo,
                    owner_user_id, owner_github_login, status)
               VALUES ($1, $1, $1, '', 'Alice', $2, 'owner-1', 'alice', 'pending')""",
            [(plugin, f"https://github.com/alice/{plugin}") for plugin in plugins],
        )
    else:
        store = repository.store
        assert store is not None
        owner = store.upsert_github_user({"login": "alice"})
        for plugin in plugins:
            store.register_plugin(
                owner,
                {
                    "id": plugin,
                    "name": plugin,
                    "author": "Alice",
                    "desc": "",
                    "repo": f"https://github.com/alice/{plugin}",
                },
            )
    await seed_rows(
        repository,
        db,
        [
            (f"v{i:02}", plugin, 0, "pending_review", "unpublished", "critical")
            for i, plugin in enumerate(plugins, start=1)
        ],
    )


def test_group_cursors_survive_reviews_on_either_side(queue_client: TestClient) -> None:
    app = _fastapi_app(queue_client)
    repository = app.state.artifact_runtime.service.repository
    portal = queue_client.portal
    assert portal is not None
    portal.call(seed_cursor_groups, repository)

    def page(**position: str) -> tuple[list[str], int, bool]:
        response = queue_client.get(GROUPS, params={"risk_level": "critical", **position})
        assert response.status_code == 200, response.text
        data = response.json()
        return [g["first_artifact_id"] for g in data["items"]], data["offset"], data["has_more"]

    versions = [f"v{i:02}" for i in range(1, 43)]
    first, offset, more = page()
    assert (first, offset, more) == (versions[:20], 0, True)
    portal.call(repository.transition_review_status, "v07", "rejected")
    second = page(after=first[-1])
    assert second == (versions[20:40], 19, True)
    portal.call(repository.transition_review_status, first[-1], "approved")
    assert page(after=first[-1]) == (second[0], 18, True)
    assert page(before="v21") == ([v for v in first if v not in ("v07", "v20")], 0, True)
    assert page(after="v40") == (versions[40:], 38, False)
    assert page(before="v41") == (second[0], 18, True)

    for version in versions[40:]:
        portal.call(repository.transition_review_status, version, "approved")
    assert page(after="v40") == ([], 0, False)
    assert page(before="v41") == (second[0], 18, False)
    assert page(after="unknown-artifact") == ([], 0, False)
