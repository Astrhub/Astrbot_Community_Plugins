from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def isolate_env_file(tmp_path, monkeypatch) -> None:
    import app.config as config_module

    monkeypatch.setattr(config_module, "DEFAULT_ENV_FILE_PATH", tmp_path / ".env")


@pytest.fixture(autouse=True)
def block_external_http(monkeypatch):
    original = httpx.AsyncHTTPTransport.handle_async_request

    async def local_only(transport, request):
        if request.url.host not in {"localhost", "127.0.0.1", "::1"}:
            pytest.fail(f"Unmocked HTTP request to {request.url.host}")
        return await original(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", local_only)
