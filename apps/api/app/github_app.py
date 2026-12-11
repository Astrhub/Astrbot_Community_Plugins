"""GitHub App authentication and live installation access checks."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any
from urllib.parse import quote

import httpx
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException

from .artifacts.archive import PrecheckError, normalize_github_repo, resolved_github_repo_url
from .config import Settings

API = "https://api.github.com"
PRIVATE = {"Cache-Control": "private, no-store"}
Transport = httpx.AsyncBaseTransport | None


def app_error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "error": message}, headers=PRIVATE)


def forbidden() -> HTTPException:
    return app_error(403, "github_app_installation_forbidden", "没有此 GitHub App 安装的管理权限")


def _unavailable() -> HTTPException:
    return app_error(503, "github_app_unavailable", "GitHub 暂时无法完成验证，请稍后重试")


def github_id(value: Any) -> str:
    text = str(value)
    return text if re.fullmatch(r"[1-9][0-9]*", text) else ""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass
class _Token:
    value: str = field(default="", repr=False)
    expires: float = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class _Credentials:
    issuer: str
    pem: str = field(repr=False)
    jwt: str = field(default="", repr=False)
    expires: int = 0
    installations: dict[str, _Token] = field(default_factory=dict)

    def signed_jwt(self) -> str:
        now = int(time.time())
        if self.expires > now + 60:
            return self.jwt
        expires = now + 540
        claims = json.dumps({"iat": now - 60, "exp": expires, "iss": self.issuer}).encode()
        payload = _b64(b'{"alg":"RS256","typ":"JWT"}') + "." + _b64(claims)
        try:
            key = serialization.load_pem_private_key(self.pem.encode(), password=None)
            if not isinstance(key, rsa.RSAPrivateKey):
                raise ValueError("RSA required")
            signature = key.sign(payload.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        except (TypeError, ValueError, UnsupportedAlgorithm):
            raise app_error(503, "github_app_invalid_key", "GitHub App RSA 私钥配置无效") from None
        self.jwt, self.expires = payload + "." + _b64(signature), expires
        return self.jwt


@lru_cache(maxsize=4)
def _credentials(issuer: str, pem: str) -> _Credentials:
    return _Credentials(issuer, pem.replace("\\n", "\n"))


def require_app(settings: Settings) -> None:
    if not settings.github_app_enabled:
        raise app_error(403, "github_app_disabled", "GitHub App 未启用")
    if not settings.github_app_configured:
        raise app_error(503, "github_app_not_configured", "尚未配置 GitHub App")


def _app(settings: Settings) -> _Credentials:
    require_app(settings)
    return _credentials(str(settings.github_app_id), settings.github_app_private_key)


async def _request(method: str, url: str, *, transport: Transport, **kwargs: Any) -> httpx.Response:
    try:
        async with httpx.AsyncClient(transport=transport, timeout=15) as client:
            response = await client.request(method, url, **kwargs)
    except httpx.RequestError:
        raise _unavailable() from None
    if response.status_code >= 500 or response.is_redirect:
        raise _unavailable()
    if response.status_code == 429 or (
        response.status_code == 403
        and (
            response.headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in response.headers
        )
    ):
        raise app_error(503, "github_app_rate_limited", "GitHub 请求受到限流，请稍后重试")
    return response


def _object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        raise _unavailable() from None
    if not isinstance(data, dict):
        raise _unavailable()
    return data


async def _api(
    method: str, path: str, token: str, *, transport: Transport, **kwargs: Any
) -> httpx.Response:
    return await _request(
        method,
        API + path,
        transport=transport,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + token,
            "X-GitHub-Api-Version": "2022-11-28",
        },
        **kwargs,
    )


def _checked(response: httpx.Response) -> dict[str, Any]:
    if response.status_code in (401, 403, 404):
        raise forbidden()
    if not response.is_success:
        raise _unavailable()
    return _object(response)


async def exchange_github_app_user_code(
    settings: Settings, code: str, *, transport: Transport = None
) -> str:
    response = await _request(
        "POST",
        "https://github.com/login/oauth/access_token",
        transport=transport,
        headers={"Accept": "application/json"},
        data={
            "client_id": settings.github_app_client_id,
            "client_secret": settings.github_app_client_secret,
            "code": code,
            **(
                {"redirect_uri": settings.github_app_callback_url}
                if settings.github_app_callback_url
                else {}
            ),
        },
    )
    token = _checked(response).get("access_token")
    if not isinstance(token, str) or not token:
        raise forbidden()
    return token


async def get_installation(
    settings: Settings, installation_id: str, *, transport: Transport = None
) -> dict[str, Any]:
    iid = github_id(installation_id)
    if not iid:
        raise forbidden()
    response = await _api(
        "GET", f"/app/installations/{iid}", _app(settings).signed_jwt(), transport=transport
    )
    if response.status_code == 404:
        raise app_error(404, "github_app_installation_not_found", "GitHub App 安装不存在")
    data = _checked(response)
    account = data.get("account") or {}
    if (
        github_id(data.get("id")) != iid
        or github_id(data.get("app_id")) != str(settings.github_app_id)
        or not github_id(account.get("id"))
        or not account.get("login")
        or data.get("repository_selection") not in {"all", "selected"}
        or account.get("type") not in {"User", "Organization"}
    ):
        raise forbidden()
    return data


async def get_installation_token(
    settings: Settings, installation_id: str, *, transport: Transport = None
) -> str:
    iid = github_id(installation_id)
    if not iid:
        raise forbidden()
    app = _app(settings)
    slot = app.installations.setdefault(iid, _Token())
    async with slot.lock:
        if app.installations.get(iid) is not slot:
            raise forbidden()
        if slot.expires > time.time() + 300:
            return slot.value
        response = await _api(
            "POST", f"/app/installations/{iid}/access_tokens", app.signed_jwt(), transport=transport
        )
        data = _checked(response)
        token = data.get("token")
        try:
            expires = datetime.fromisoformat(data["expires_at"])
        except (ValueError, KeyError, TypeError):
            raise _unavailable() from None
        if (
            not isinstance(token, str)
            or not token
            or not expires.tzinfo
            or expires.timestamp() <= time.time()
        ):
            raise _unavailable()
        if app.installations.get(iid) is not slot:
            raise forbidden()
        slot.value, slot.expires = token, expires.timestamp()
        return token


def forget_installation_token(settings: Settings, installation_id: str) -> None:
    if not settings.github_app_id or not settings.github_app_private_key:
        return
    cache = _credentials(str(settings.github_app_id), settings.github_app_private_key)
    cache.installations.pop(str(installation_id), None)


async def _items(
    path: str, key: str, token: str, *, transport: Transport
) -> AsyncIterator[dict[str, Any]]:
    page, seen = 1, 0
    while True:
        response = await _api(
            "GET", path, token, transport=transport, params={"per_page": 100, "page": page}
        )
        data = _checked(response)
        items = data.get(key)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise _unavailable()
        for item in items:
            yield item
        seen += len(items)
        if "next" not in response.links and seen >= data.get("total_count", seen):
            return
        if not items:
            raise _unavailable()
        page += 1


async def verify_installation_actor(
    access_token: str, installation_id: str, *, transport: Transport = None
) -> dict[str, Any]:
    actor = _checked(await _api("GET", "/user", access_token, transport=transport))
    actor_id, iid = github_id(actor.get("id")), github_id(installation_id)
    if not actor_id or not iid:
        raise forbidden()
    async for installation in _items(
        "/user/installations", "installations", access_token, transport=transport
    ):
        if github_id(installation.get("id")) == iid:
            break
    else:
        raise forbidden()
    account = installation.get("account") or {}
    account_id = github_id(account.get("id"))
    if not account_id or not account.get("login") or installation.get("suspended_at"):
        raise forbidden()
    verified = {
        **installation,
        "installed_by_github_id": actor_id,
        "installed_by_github_login": str(actor.get("login") or ""),
    }
    if account.get("type") == "User" and actor_id == account_id:
        return verified
    if account.get("type") == "Organization" and account.get("login"):
        membership = _checked(
            await _api(
                "GET",
                "/user/memberships/orgs/" + quote(account["login"], safe=""),
                access_token,
                transport=transport,
            )
        )
        if (
            membership.get("state") == "active"
            and membership.get("role") == "admin"
            and github_id((membership.get("organization") or {}).get("id")) == account_id
        ):
            return verified
    raise forbidden()


def repository_snapshot(data: dict[str, Any], installation_id: str) -> dict[str, Any] | None:
    owner = data.get("owner") or {}
    full_name = data.get("full_name") or ""
    canonical = resolved_github_repo_url("https://github.com/" + full_name)
    rid, owner_id = github_id(data.get("id")), github_id(owner.get("id"))
    if (
        not canonical
        or not rid
        or not owner_id
        or data.get("private") is not False
        or data.get("archived") is not False
        or data.get("disabled") is True
    ):
        return None
    if not full_name.split("/")[1].startswith("astrbot_plugin_"):
        return None
    return {
        "id": rid,
        "repo_external_id": rid,
        "full_name": full_name,
        "repo": canonical,
        "normalized_repo": canonical,
        "owner_id": owner_id,
        "repo_url": "https://github.com/" + full_name,
        "owner_login": owner.get("login", ""),
        "is_private": False,
        "is_archived": False,
        "active": True,
        "name": data.get("name") or full_name.split("/")[1],
        "owner": owner.get("login", ""),
        "owner_type": owner.get("type", ""),
        "description": data.get("description") or "",
        "fork": bool(data.get("fork")),
        "installation_id": str(installation_id),
    }


async def fetch_installation_repositories(
    settings: Settings, installation_id: str, *, transport: Transport = None
) -> list[dict[str, Any]]:
    iid = str(installation_id)
    token = await get_installation_token(settings, iid, transport=transport)
    repos = []
    async for item in _items(
        "/installation/repositories", "repositories", token, transport=transport
    ):
        repo = repository_snapshot(item, iid)
        if repo:
            repos.append(repo)
    return repos


async def fetch_installation_repository_data(
    settings: Settings,
    installation_id: str,
    repo_url: str,
    expected_repository_id: str = "",
    *,
    transport: Transport = None,
) -> dict[str, Any]:
    try:
        canonical = normalize_github_repo(repo_url)
    except PrecheckError as exc:
        raise app_error(400, exc.code, str(exc)) from exc
    token = await get_installation_token(settings, installation_id, transport=transport)
    raw = _checked(
        await _api(
            "GET",
            "/repos/" + canonical.removeprefix("https://github.com/"),
            token,
            transport=transport,
        )
    )
    repo = repository_snapshot(raw, installation_id)
    if not repo or repo["repo"] != canonical:
        raise forbidden()
    if expected_repository_id and repo["id"] != str(expected_repository_id):
        raise app_error(409, "github_repository_changed", "仓库身份已变化，请刷新后重试")
    async for item in _items(
        "/installation/repositories", "repositories", token, transport=transport
    ):
        if github_id(item.get("id")) == repo["id"]:
            member = repository_snapshot(item, installation_id)
            if member and member["repo"] == canonical and member["owner_id"] == repo["owner_id"]:
                return raw
            break
    raise forbidden()


async def verify_installation_repository(
    settings: Settings,
    installation_id: str,
    repo_url: str,
    expected_repository_id: str = "",
    *,
    transport: Transport = None,
) -> dict[str, Any]:
    raw = await fetch_installation_repository_data(
        settings, installation_id, repo_url, expected_repository_id, transport=transport
    )
    repo = normalize_github_repo(repo_url)
    rid = str(raw["id"])
    return {
        "id": rid,
        "repo_external_id": rid,
        "repo": repo,
        "full_name": raw["full_name"],
        "owner_id": str(raw["owner"]["id"]),
        "normalized_repo": repo,
        "installation_id": str(installation_id),
        "verified_at": datetime.now(UTC).isoformat(),
        "verification_method": "github_app",
        "permission_level": "read",
        "provider": "github",
    }
