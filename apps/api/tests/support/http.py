"""Inject test clients only into the modules that own the outbound requests."""

from collections.abc import Callable, Coroutine
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest

Handler = (
    Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]
)


def use_async_client(
    patch: pytest.MonkeyPatch, module: ModuleType, factory: Callable[..., object]
) -> None:
    # Rebinding the local import leaves TestClient, the peer and other HTTP users untouched.
    local_httpx = SimpleNamespace(**vars(httpx))
    local_httpx.AsyncClient = factory
    patch.setattr(module, "httpx", local_httpx)


def mock_http(patch: pytest.MonkeyPatch, module: ModuleType, handler: Handler) -> None:
    def client(
        *, transport: httpx.AsyncBaseTransport | None = None, **kwargs: Any
    ) -> httpx.AsyncClient:
        if transport is None:
            transport = httpx.MockTransport(handler)
        return httpx.AsyncClient(transport=transport, **kwargs)

    use_async_client(patch, module, client)


def mock_public_github(patch: pytest.MonkeyPatch, handler: Handler) -> None:
    from app import github_authorization, main
    from app import github_read_access
    from app.git_sources import base
    from app.artifacts import github_source

    mock_http(patch, main, handler)
    mock_http(patch, github_source, handler)
    mock_http(patch, github_authorization, handler)
    mock_http(patch, base, handler)
    mock_http(patch, github_read_access, handler)
