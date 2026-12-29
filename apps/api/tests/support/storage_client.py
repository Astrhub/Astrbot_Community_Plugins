"""Run storage API tests with the application's lifespan and event loop."""

from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import load_settings
from app.main import create_app
from app.object_storage import StorageManager
from app.store import InMemoryMarketStore


def create_storage_app(
    credential_key: str,
    *,
    store: InMemoryMarketStore | None = None,
    env: dict[str, str] | None = None,
) -> FastAPI:
    settings = load_settings(
        {
            "CORE_ADMIN_USERNAME": "coreadmin",
            "CORE_ADMIN_PASSWORD": "corepass123",
            "OAUTH_CREDENTIAL_KEY": credential_key,
            **(env or {}),
        }
    )
    return create_app(settings=settings, store=store or InMemoryMarketStore())


async def _skip_migration_worker(_manager: StorageManager) -> None:
    # The test controls when queued migrations run.
    return None


@contextmanager
def storage_client(
    app: FastAPI, *, manual_migrations: bool = False
) -> Generator[TestClient, None, None]:
    worker = (
        patch("app.main.storage_migration_worker", _skip_migration_worker)
        if manual_migrations
        else nullcontext()
    )
    with worker:
        with TestClient(app, follow_redirects=False) as client:
            yield client
