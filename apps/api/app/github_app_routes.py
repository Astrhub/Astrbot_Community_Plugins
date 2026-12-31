"""Session-bound GitHub App installation management and signed webhook delivery."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from . import github_app as github
from .config import Settings
from .github_authorization import store_call

INSTALLATIONS = "/v1/me/github-app/installations"
STATE_COOKIE = "github_app_install_state"
NEXT_COOKIE = "github_app_install_next"
STATE_TTL = 600
TERMINAL = {"revoked", "deleted"}


def _transport(request: Request) -> github.Transport:
    return getattr(request.app.state, "github_app_transport", None)


async def _store(request: Request, method: str, *args: Any, **kwargs: Any) -> Any:
    return await store_call(request.app.state.store, method, *args, **kwargs)


def _session_token(request: Request, settings: Settings) -> str:
    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        raise github.app_error(401, "authentication_required", "请先登录市场账号")
    return token


async def _session_user(request: Request, token: str) -> str:
    session = await _store(request, "get_session_by_token", token)
    if not session or not session.get("user_id"):
        raise github.app_error(401, "authentication_required", "请重新登录市场账号")
    return str(session["user_id"])


def _state_mac(token: str, user_id: str, nonce: str) -> str:
    return hmac.new(
        token.encode(), f"github-app:{user_id}:{nonce}".encode(), hashlib.sha256
    ).hexdigest()


def _invalid_state() -> HTTPException:
    return github.app_error(400, "github_app_invalid_state", "安装请求已失效，请重新发起安装")


async def _consume_state(request: Request, state: str, token: str, user_id: str) -> None:
    match = re.fullmatch(r"([1-9][0-9]{0,11}\.[A-Za-z0-9_-]{32})\.([0-9a-f]{64})", state)
    if not match or not hmac.compare_digest(
        state.encode(), request.cookies.get(STATE_COOKIE, "").encode()
    ):
        raise _invalid_state()
    nonce, mac = match.groups()
    if not 0 <= time.time() - int(nonce.split(".")[0]) <= STATE_TTL:
        raise _invalid_state()
    if not hmac.compare_digest(mac, _state_mac(token, user_id, nonce)):
        raise _invalid_state()
    if not await _store(
        request, "record_github_app_webhook_delivery", "state:" + mac, ttl_seconds=STATE_TTL
    ):
        raise _invalid_state()


def _return_path(target: str, result: str = "") -> str:
    # Restrict return targets to static internal routes so no user input enters cookies or redirects.
    path = target.partition("?")[0].strip()
    if path == "/submit":
        destination = "/submit"
    elif path == "/plugin-workbench":
        destination = "/plugin-workbench"
    else:
        destination = "/settings/personal"
    if result in {"connected", "pending_approval"}:
        return f"{destination}?github_app_status={result}"
    return destination


def _normalized_cookie_same_site(settings: Settings) -> Literal["lax", "strict", "none"]:
    same_site = settings.cookie_same_site.lower()
    if same_site == "lax":
        return "lax"
    if same_site == "strict":
        return "strict"
    if same_site == "none":
        return "none"
    raise AssertionError("samesite must be either 'strict', 'lax' or 'none'")


def _default_set_cookie(
    response: Response,
    name: str,
    value: str,
    settings: Settings,
    max_age: int | None = None,
) -> None:
    response.set_cookie(
        name,
        value,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=_normalized_cookie_same_site(settings),
        max_age=max_age or settings.session_max_age_seconds,
        path="/",
    )


def _default_delete_cookie(response: Response, name: str, settings: Settings) -> None:
    response.delete_cookie(
        name,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite=_normalized_cookie_same_site(settings),
    )


def _redirect_back(
    request: Request,
    settings: Settings,
    result: str,
    *,
    delete_cookie: Callable[[Response, str, Settings], None] = _default_delete_cookie,
) -> Response:
    target = _return_path(request.cookies.get(NEXT_COOKIE, ""), result)
    response = RedirectResponse(
        settings.web_url.rstrip("/") + target, status_code=302, headers=github.PRIVATE
    )
    delete_cookie(response, STATE_COOKIE, settings)
    delete_cookie(response, NEXT_COOKIE, settings)
    return response


def _record(installation: dict[str, Any]) -> dict[str, Any]:
    account = installation["account"]
    return {
        "installation_id": str(installation["id"]),
        "app_id": str(installation["app_id"]),
        "account_id": str(account["id"]),
        "account_login": account["login"],
        "account_type": account["type"],
        "repository_selection": installation["repository_selection"],
        "permissions": installation.get("permissions", {}),
        "status": "active",
        "revoke_reason": "",
    }


async def _repos(
    request: Request, settings: Settings, record: dict[str, Any]
) -> list[dict[str, Any]]:
    repos = await github.fetch_installation_repositories(
        settings, record["installation_id"], transport=_transport(request)
    )
    return [repo for repo in repos if repo["owner_id"] == record["account_id"]]


def _conflict() -> HTTPException:
    return github.app_error(409, "github_app_installation_changed", "安装授权已变更，请刷新后重试")


async def _snapshot(
    request: Request, current: dict[str, Any], changes: dict[str, Any], repos: list[dict[str, Any]]
) -> dict[str, Any]:
    row = await _store(
        request,
        "update_github_app_installation_snapshot",
        {**current, **changes},
        repos,
        expected_updated_at=current["updated_at"],
    )
    if not row:
        raise _conflict()
    return row


async def _sync(
    request: Request,
    settings: Settings,
    current: dict[str, Any],
    *,
    removed: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    if current["status"] in TERMINAL or not current.get("linked_user_id"):
        return current
    iid = current["installation_id"]
    try:
        live = await github.get_installation(settings, iid, transport=_transport(request))
    except HTTPException as exc:
        detail = exc.detail
        code = detail.get("code") if isinstance(detail, Mapping) else None
        if code != "github_app_installation_not_found":
            raise
        changes = {"status": "deleted", "revoke_reason": "deleted"}
    else:
        if (
            str(live["account"]["id"]) != current["account_id"]
            or live["account"]["type"] != current["account_type"]
        ):
            changes = {"status": "revoked", "revoke_reason": "account_changed"}
        elif live.get("suspended_at"):
            changes = {"status": "suspended", "revoke_reason": "suspended"}
        else:
            repos = await _repos(request, settings, current)
            return await _snapshot(
                request, current, _record(live), [r for r in repos if r["id"] not in removed]
            )
    github.forget_installation_token(settings, iid)
    return await _snapshot(request, current, changes, [])


async def _owned_installation(request: Request, settings: Settings, iid: str) -> dict[str, Any]:
    uid = await _session_user(request, _session_token(request, settings))
    row = await _store(request, "get_github_app_installation", iid)
    if not row or row.get("linked_user_id") != uid:
        raise github.app_error(404, "github_app_installation_not_found", "没有找到此账号的安装记录")
    return row


def _bad_payload() -> HTTPException:
    return github.app_error(400, "github_app_invalid_webhook", "无效的 GitHub Webhook 事件")


async def _dispatch(
    request: Request, settings: Settings, event: str, payload: dict[str, Any]
) -> None:
    action = payload.get("action")
    if event not in {"installation", "installation_repositories"}:
        return
    installation = payload.get("installation")
    if not isinstance(installation, dict):
        raise _bad_payload()
    iid = github.github_id(installation.get("id"))
    if not iid or (
        installation.get("app_id") is not None
        and str(installation["app_id"]) != str(settings.github_app_id)
    ):
        raise _bad_payload()
    current = await _store(request, "get_github_app_installation", iid)
    if not current or not current.get("linked_user_id"):
        return
    if current["status"] in TERMINAL and not (event == "installation" and action == "deleted"):
        return
    if event == "installation":
        if action in {"deleted", "suspend"}:
            status = "deleted" if action == "deleted" else "suspended"
            await _store(
                request, "revoke_github_app_installation", iid, status=status, reason=status
            )
            github.forget_installation_token(settings, iid)
        elif (
            action == "unsuspend" and current["status"] == "suspended"
        ) or action == "new_permissions_accepted":
            await _sync(request, settings, current)
        return
    if current["status"] != "active" or action not in {"added", "removed"}:
        return
    removed = []
    removed_repos = payload.get("repositories_removed", [])
    if not isinstance(removed_repos, list):
        raise _bad_payload()
    for item in removed_repos:
        rid = github.github_id(item.get("id")) if isinstance(item, dict) else ""
        if not rid:
            raise _bad_payload()
        removed.append(rid)
    if removed:
        await _store(request, "apply_github_app_installation_repo_delta", iid, [], removed)
        github.forget_installation_token(settings, iid)
    if action == "added" or payload.get("repositories_added"):
        if removed:
            current = await _store(request, "get_github_app_installation", iid)
        if current and current["status"] == "active":
            await _sync(request, settings, current, removed=frozenset(removed))


def build_github_app_router(
    runtime_settings_for_app: Callable[[Any], Awaitable[Settings]] | None = None,
    *,
    set_cookie: Callable[..., None] = _default_set_cookie,
    delete_cookie: Callable[[Response, str, Settings], None] = _default_delete_cookie,
) -> APIRouter:
    router = APIRouter(tags=["user"])

    async def _settings(request: Request) -> Settings:
        if runtime_settings_for_app is not None:
            return await runtime_settings_for_app(request.app)
        return request.app.state.settings

    @router.get("/v1/auth/github-app/install", summary="发起 GitHub App 安装授权")
    async def install(request: Request, return_to: str = "", next: str = "") -> Response:
        settings = await _settings(request)
        session = _session_token(request, settings)
        uid = await _session_user(request, session)
        github.require_app(settings)
        nonce = f"{int(time.time())}.{secrets.token_urlsafe(24)}"
        state = nonce + "." + _state_mac(session, uid, nonce)
        url = (
            "https://github.com/apps/"
            + quote(settings.github_app_slug, safe="")
            + "/installations/new?"
            + urlencode({"state": state})
        )
        response = RedirectResponse(url, status_code=302, headers=github.PRIVATE)
        set_cookie(response, STATE_COOKIE, state, settings, max_age=STATE_TTL)
        set_cookie(
            response, NEXT_COOKIE, _return_path(return_to or next), settings, max_age=STATE_TTL
        )
        return response

    @router.get("/v1/auth/github-app/callback", summary="处理 GitHub App 安装回调")
    async def callback(
        request: Request,
        installation_id: str = "",
        setup_action: str = "install",
        state: str = "",
        code: str = "",
    ) -> Response:
        settings = await _settings(request)
        session = _session_token(request, settings)
        if setup_action != "request" and not state:
            raise _invalid_state()
        uid = await _session_user(request, session)
        github.require_app(settings)
        if setup_action == "request":
            return _redirect_back(
                request, settings, "pending_approval", delete_cookie=delete_cookie
            )
        iid = github.github_id(installation_id)
        if setup_action not in {"install", "update"} or not code or not iid:
            raise github.app_error(
                400, "github_app_invalid_callback", "安装回调缺少有效的安装 ID 或授权码"
            )
        await _consume_state(request, state, session, uid)
        current = await _store(request, "get_github_app_installation", iid)
        transport = _transport(request)
        token = await github.exchange_github_app_user_code(settings, code, transport=transport)
        verified = await github.verify_installation_actor(token, iid, transport=transport)
        live = await github.get_installation(settings, iid, transport=transport)
        if (
            live.get("suspended_at")
            or str(live["account"]["id"]) != str(verified["account"]["id"])
            or live["account"]["type"] != verified["account"]["type"]
            or str(verified.get("app_id", live["app_id"])) != str(live["app_id"])
            or verified.get("repository_selection") != live.get("repository_selection")
        ):
            raise github.forbidden()
        if current and current["status"] == "deleted":
            raise github.forbidden()
        if current and current["status"] == "active" and current["linked_user_id"] != uid:
            raise github.app_error(
                409, "github_app_installation_conflict", "该安装已关联其他市场账号"
            )
        record = {
            **_record({**verified, "app_id": live["app_id"]}),
            "linked_user_id": uid,
            "installed_by_github_id": verified["installed_by_github_id"],
            "installed_by_github_login": verified["installed_by_github_login"],
        }
        repos = await _repos(request, settings, record)
        if current and current["status"] not in TERMINAL and current["linked_user_id"] == uid:
            await _snapshot(request, current, record, repos)
        else:
            claimed = await _store(
                request,
                "upsert_github_app_installation",
                record,
                repos=repos,
                expected_updated_at=current["updated_at"] if current else None,
            )
            if not claimed:
                raise _conflict()
        return _redirect_back(request, settings, "connected", delete_cookie=delete_cookie)

    @router.get(INSTALLATIONS, summary="列出当前账号的 GitHub App 安装与授权仓库")
    async def installations(request: Request, response: Response) -> dict[str, Any]:
        settings = await _settings(request)
        uid = await _session_user(request, _session_token(request, settings))
        response.headers.update(github.PRIVATE)
        items = await _store(request, "list_user_github_app_installations", uid)
        rows = await _store(request, "list_user_github_app_repos", uid)
        repositories = [
            {
                key: row[key]
                for key in (
                    "installation_id",
                    "repo_external_id",
                    "normalized_repo",
                    "repo_url",
                    "full_name",
                    "owner_id",
                    "owner_login",
                )
            }
            for row in rows
            if row["full_name"].partition("/")[2].startswith("astrbot_plugin_")
            and row["active"]
            and not row["is_private"]
            and not row["is_archived"]
            and not row["disabled"]
        ]
        return {"items": items, "repositories": repositories}

    @router.post(
        INSTALLATIONS + "/{installation_id}/sync", summary="同步 GitHub App 安装状态与授权仓库"
    )
    async def sync(request: Request, response: Response, installation_id: str) -> dict[str, Any]:
        settings = await _settings(request)
        current = await _owned_installation(request, settings, installation_id)
        github.require_app(settings)
        response.headers.update(github.PRIVATE)
        return {"installation": await _sync(request, settings, current)}

    @router.delete(
        INSTALLATIONS + "/{installation_id}", summary="解除当前账号的 GitHub App 安装绑定"
    )
    async def unlink(request: Request, response: Response, installation_id: str) -> dict[str, Any]:
        settings = await _settings(request)
        current = await _owned_installation(request, settings, installation_id)
        row = await _store(
            request,
            "revoke_github_app_installation",
            installation_id,
            status="revoked",
            reason="user_revoked",
            linked_user_id=current["linked_user_id"],
        )
        if not row:
            raise _conflict()
        github.forget_installation_token(settings, installation_id)
        response.headers.update(github.PRIVATE)
        return {"installation": row}

    @router.post("/v1/webhooks/github-app", include_in_schema=False)
    async def webhook(request: Request, response: Response) -> dict[str, Any]:
        settings = await _settings(request)
        secret = settings.github_app_webhook_secret
        if not secret:
            raise github.app_error(
                401, "github_app_webhook_not_configured", "尚未配置 GitHub Webhook 密钥"
            )
        body = await request.body()
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(
            signature.encode(), request.headers.get("x-hub-signature-256", "").encode()
        ):
            raise github.app_error(401, "github_app_invalid_signature", "GitHub Webhook 签名无效")
        delivery = request.headers.get("x-github-delivery", "")
        event = request.headers.get("x-github-event", "")
        if not event or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", delivery):
            raise _bad_payload()
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise _bad_payload() from None
        if not isinstance(payload, dict):
            raise _bad_payload()
        response.headers.update(github.PRIVATE)
        if not await _store(request, "record_github_app_webhook_delivery", delivery):
            return {"ok": True, "duplicate": True}
        try:
            await _dispatch(request, settings, event, payload)
        except BaseException:
            await _store(request, "forget_github_app_webhook_delivery", delivery)
            raise
        return {"ok": True}

    return router
