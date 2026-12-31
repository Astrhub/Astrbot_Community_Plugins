"""User OAuth management access and administrator-authorized publication checks."""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, Request

from .artifacts.archive import normalize_github_repo, resolved_github_repo_url
from .artifacts.publication import artifact_has_cdn_binding
from .artifacts.whitelist import (
    WhitelistPublicationError,
    check_verified_repository,
    check_whitelist_approval,
)
from .cdn import (
    CdnPublicationError,
    CdnSubscriptions,
    cdn_enabled,
    cdn_generation,
    same_subscription_scope,
    verify_subscription,
)
from .auth import (
    PluginManagementAccess,
    is_admin,
    resolve_plugin_management_access,
)
from .git_sources.credentials import CredentialStore, oauth_credential_cipher
from .git_sources.models import (
    THIRD_PARTY_PROVIDERS,
    GitSourceError,
    OAuthTokenSet,
    normalize_git_repo_key,
    parse_repository_ref,
)
from .git_sources.registry import ensure_valid_provider_token, get_provider_adapter
from .github_app_recheck import (
    app_available,
    grant_changed,
    recheck_installation,
    runtime_github_app_settings,
    same_grant,
    store_call,
    uses_installation,
)
from .oauth_identities import has_submission_authorization
from .plugin_grant_store import require_active_delegated_grant

OAUTH_TTL = 8 * 60 * 60


def auth_error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "error": message})


def authorization_reference(session_token: str) -> str:
    return hashlib.sha256(session_token.encode()).hexdigest()


def oauth_cipher(master_key: str | None) -> Fernet:
    return oauth_credential_cipher(master_key, context=b"astrhub/github-user-oauth/v1")


async def save_authorization(
    store: Any,
    settings: Any,
    session: str,
    user_id: str,
    github_id: str,
    login: str,
    access_token: str,
) -> None:
    payload = json.dumps(
        {
            "user_id": str(user_id),
            "github_id": str(github_id),
            "login": login,
            "access_token": access_token,
        }
    ).encode()
    ciphertext = (
        oauth_cipher(getattr(settings, "oauth_credential_key", "")).encrypt(payload).decode()
    )
    await store_call(
        store,
        "set_github_authorization",
        authorization_reference(session),
        ciphertext,
        min(OAUTH_TTL, settings.session_max_age_seconds),
    )
    await store_call(
        store,
        "set_latest_github_authorization",
        str(user_id),
        authorization_reference(session),
        min(OAUTH_TTL, settings.session_max_age_seconds),
    )
    if (
        hasattr(store, "upsert_oauth_credential")
        and hasattr(store, "list_oauth_identities")
        and getattr(store, "pool", True) is not None
    ):
        cred_store = CredentialStore(store, getattr(settings, "oauth_credential_key", ""))
        identities = await store_call(store, "list_oauth_identities", str(user_id))
        github_identity = next(
            (
                item
                for item in identities
                if item.get("provider") == "github"
                and str(item.get("provider_user_id") or "") == str(github_id)
                and not item.get("revoked_at")
            ),
            None,
        )
        existing_ref = str((github_identity or {}).get("credential_ref") or "").strip()
        cred_ref = await cred_store.save_token_set(
            user_id=str(user_id),
            token_set=OAuthTokenSet(
                provider="github",
                access_token=access_token,
                provider_user_id=str(github_id),
                provider_login=login,
            ),
            credential_ref=existing_ref,
        )
        if github_identity and hasattr(store, "update_oauth_identity_rotation"):
            await store_call(
                store,
                "update_oauth_identity_rotation",
                github_identity["id"],
                credential_ref=cred_ref,
                rotation_status="active",
            )


async def revoke_github_identity_authorizations(
    store: Any,
    settings: Any,
    user_id: str,
    github_id: str,
) -> int:
    references = await store_call(store, "list_github_authorization_references", user_id)
    latest = await store_call(store, "get_latest_github_authorization", user_id)
    deleted: set[str] = set()
    retained: str | None = None
    for reference in references:
        encrypted = await store_call(store, "get_github_authorization", reference)
        if not encrypted:
            deleted.add(reference)
            continue
        try:
            payload = json.loads(
                oauth_cipher(getattr(settings, "oauth_credential_key", "")).decrypt(
                    encrypted.encode(), ttl=OAUTH_TTL
                )
            )
        except (InvalidToken, ValueError, KeyError):
            payload = None
        revoked = (
            not payload
            or str(payload.get("user_id") or "") != str(user_id)
            or str(payload.get("github_id") or "") == str(github_id)
        )
        if revoked:
            await store_call(store, "delete_github_authorization", reference)
            deleted.add(reference)
        elif retained is None:
            retained = reference
    if latest is None or latest in deleted:
        if retained:
            await store_call(
                store,
                "set_latest_github_authorization",
                user_id,
                retained,
                OAUTH_TTL,
            )
        else:
            await store_call(store, "clear_latest_github_authorization", user_id)
    return len(deleted)


class GithubRepositoryAccess:
    def __init__(
        self,
        store: Any,
        settings: Any,
        user: Mapping[str, Any],
        reference: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.store, self.settings, self.user, self.reference = store, settings, user, reference
        self.transport = transport
        self._credential: dict[str, Any] | None = None
        self._organization_admin: dict[str, bool] = {}

    async def _active_github_identities(self) -> list[dict[str, Any]] | None:
        if (
            not hasattr(self.store, "list_oauth_identities")
            or getattr(self.store, "pool", True) is None
        ):
            return None
        identities = await store_call(self.store, "list_oauth_identities", str(self.user["id"]))
        return [
            item
            for item in identities
            if str(item.get("provider") or "").lower() == "github" and not item.get("revoked_at")
        ]

    async def _load_persistent_credential(
        self, identities: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        if (
            not identities
            or not hasattr(self.store, "get_oauth_credential")
            or getattr(self.store, "pool", True) is None
        ):
            return None
        preferred_github_id = str(self.user.get("github_id") or "")
        ordered = sorted(
            identities,
            key=lambda item: (
                bool(preferred_github_id)
                and str(item.get("provider_user_id") or "") == preferred_github_id,
                str(item.get("updated_at") or ""),
                str(item.get("created_at") or ""),
                str(item.get("id") or ""),
            ),
            reverse=True,
        )
        cred_store = CredentialStore(self.store, getattr(self.settings, "oauth_credential_key", ""))
        user_id = str(self.user["id"])
        for identity in ordered:
            cred_ref = str(identity.get("credential_ref") or "").strip()
            if not cred_ref:
                continue
            token_set = await cred_store.load_token_set(
                cred_ref,
                expected_user_id=user_id,
                expected_provider="github",
            )
            if token_set is None:
                continue
            github_id = str(token_set.provider_user_id or identity.get("provider_user_id") or "")
            if not github_id:
                continue
            return {
                "user_id": user_id,
                "github_id": github_id,
                "login": str(token_set.provider_login or identity.get("provider_login") or ""),
                "access_token": token_set.access_token,
                "credential_ref": cred_ref,
                "identity_id": str(identity.get("id") or ""),
            }
        return None

    async def _invalidate_credential(self, credential: Mapping[str, Any]) -> None:
        self._credential = None
        await store_call(self.store, "delete_github_authorization", self.reference)
        identities = await self._active_github_identities()
        if (
            not identities
            or not hasattr(self.store, "get_oauth_credential")
            or not hasattr(self.store, "invalidate_oauth_credential")
        ):
            return
        user_id = str(self.user["id"])
        dead_token = str(credential.get("access_token") or "")
        github_id = str(credential.get("github_id") or "")
        cred_store = CredentialStore(self.store, getattr(self.settings, "oauth_credential_key", ""))
        for identity in identities:
            if github_id and str(identity.get("provider_user_id") or "") != github_id:
                continue
            cred_ref = str(identity.get("credential_ref") or "").strip()
            if not cred_ref:
                continue
            record = await store_call(self.store, "get_oauth_credential", cred_ref)
            if not record:
                continue
            expected_ciphertext = str(record.get("ciphertext") or "")
            if not expected_ciphertext:
                continue
            # Let decryption errors surface so undecryptable rows remain intact for recovery.
            stored = cred_store.decrypt_record(
                record,
                expected_user_id=user_id,
                expected_provider="github",
            )
            if stored is None:
                continue
            if dead_token and stored.access_token != dead_token:
                continue
            await store_call(
                self.store,
                "invalidate_oauth_credential",
                identity["id"],
                cred_ref,
                expected_ciphertext=expected_ciphertext,
                rotation_status="reauth_required",
            )

    async def credential(self) -> dict[str, Any]:
        if self._credential is not None:
            return self._credential
        identities = await self._active_github_identities()
        encrypted = await store_call(self.store, "get_github_authorization", self.reference)
        if encrypted:
            try:
                payload = json.loads(
                    oauth_cipher(getattr(self.settings, "oauth_credential_key", "")).decrypt(
                        encrypted.encode(), ttl=OAUTH_TTL
                    )
                )
                if payload["user_id"] != str(self.user["id"]):
                    raise InvalidToken()
                if identities is not None:
                    matching = next(
                        (
                            item
                            for item in identities
                            if str(item.get("provider_user_id") or "") == str(payload["github_id"])
                        ),
                        None,
                    )
                    if matching is None:
                        raise InvalidToken()
                    cred_ref = str(matching.get("credential_ref") or "").strip()
                    if cred_ref:
                        payload = {
                            **payload,
                            "credential_ref": cred_ref,
                            "identity_id": str(matching.get("id") or ""),
                        }
                else:
                    github_id = str(self.user.get("github_id") or self.user.get("id") or "")
                    if not self.user.get("github_login") or payload["github_id"] != github_id:
                        raise InvalidToken()
                self._credential = payload
                return payload
            except (InvalidToken, ValueError, KeyError):
                await store_call(self.store, "delete_github_authorization", self.reference)

        if identities is not None:
            persisted = await self._load_persistent_credential(identities)
            if persisted is not None:
                self._credential = persisted
                return persisted

        has_github_binding = (
            bool(identities) if identities is not None else bool(self.user.get("github_login"))
        )
        message = (
            "GitHub 授权已失效，请重新连接"
            if has_github_binding
            else "请先连接 GitHub 账号后再操作"
        )
        raise auth_error(409, "github_authorization_required", message)

    async def request(self, path: str, *, params: dict | None = None) -> httpx.Response:
        credential = await self.credential()
        url = "https://api.github.com" + path
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=15,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "Astrhub-Repository-Access",
                    "Authorization": "Bearer " + credential["access_token"],
                },
            ) as client:
                response = await client.get(url, params=params)
                for _ in range(3):
                    if response.status_code not in {301, 302, 307, 308}:
                        break
                    target = urlsplit(response.headers.get("location", ""))
                    if target.scheme != "https" or target.netloc != "api.github.com":
                        raise auth_error(
                            503, "github_unavailable", "GitHub 仓库地址发生了无法验证的跳转"
                        )
                    url, params = target.geturl(), None
                    response = await client.get(url, params=params)
        except httpx.HTTPError:
            raise auth_error(
                503, "github_unavailable", "暂时无法验证 GitHub 权限，请稍后重试"
            ) from None
        if response.status_code == 401:
            await self._invalidate_credential(credential)
            raise auth_error(409, "github_authorization_required", "GitHub 授权已失效，请重新连接")
        if response.status_code == 429 or response.headers.get("x-ratelimit-remaining") == "0":
            raise auth_error(503, "github_rate_limited", "GitHub 请求额度暂时不足，请稍后重试")
        if response.status_code == 403:
            raise auth_error(
                403,
                "github_authorization_denied",
                "GitHub 未允许访问，请确认该组织已允许此登录应用",
            )
        if response.status_code >= 500 or response.is_redirect:
            raise auth_error(503, "github_unavailable", "GitHub 暂时无法验证仓库权限")
        return response

    async def can_manage(self, repository: Mapping[str, Any]) -> bool:
        owner = repository.get("owner") or {}
        credential = await self.credential()
        if str(owner.get("id")) == credential["github_id"]:
            return True
        permissions = repository.get("permissions") or {}
        if any(permissions.get(key) is True for key in ("push", "maintain", "admin")):
            return True
        if owner.get("type") != "Organization":
            return False
        login = str(owner.get("login") or "")
        if login not in self._organization_admin:
            response = await self.request("/user/memberships/orgs/" + quote(login, safe=""))
            membership = response.json() if response.status_code == 200 else {}
            self._organization_admin[login] = bool(
                membership.get("state") == "active"
                and membership.get("role") == "admin"
                and str((membership.get("organization") or {}).get("id")) == str(owner.get("id"))
            )
        return self._organization_admin[login]

    @staticmethod
    def public_repository(repository: Mapping[str, Any]) -> dict[str, Any]:
        owner = repository["owner"]
        return {
            "id": str(repository["id"]),
            "name": repository["name"],
            "full_name": repository["full_name"],
            "repo": normalize_github_repo("https://github.com/" + repository["full_name"]),
            "owner": owner["login"],
            "owner_id": str(owner["id"]),
            "owner_type": owner["type"],
            "description": repository.get("description") or "",
            "fork": bool(repository.get("fork")),
            "submitted": False,
        }

    async def _oauth_page(self, page: int, restricted: set[str]) -> tuple[list[dict], bool]:
        response = await self.request(
            "/user/repos",
            params={
                "visibility": "public",
                "affiliation": "owner,collaborator,organization_member",
                "per_page": 100,
                "page": page,
                "sort": "pushed",
                "direction": "desc",
            },
        )
        if response.status_code != 200 or not isinstance(response.json(), list):
            raise auth_error(503, "github_unavailable", "GitHub 未返回有效的仓库列表")

        items = []
        for repository in response.json():
            if not (
                str(repository.get("name", "")).startswith("astrbot_plugin_")
                and not repository.get("private")
                and not repository.get("archived")
                and not repository.get("disabled")
            ):
                continue
            try:
                if await self.can_manage(repository):
                    items.append(
                        {
                            **self.public_repository(repository),
                            "auth_source": "oauth",
                            "installation_id": None,
                        }
                    )
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
                owner = repository["owner"]
                if owner["type"] == "Organization":
                    restricted.add(owner["login"])
        return items, "next" in response.links

    async def list_repositories(self, page: int) -> dict[str, Any]:
        user_id = str(self.user["id"])
        installations = {}
        app_items = []
        seen_ids, seen_repos = set(), set()
        if app_available(self.settings):
            installations = {
                row["installation_id"]: row
                for row in await store_call(
                    self.store, "list_user_github_app_installations", user_id
                )
                if row["status"] == "active"
            }
            if installations:
                rows = await store_call(self.store, "list_user_github_app_repos", user_id)
                for row in rows:
                    installation = installations.get(row["installation_id"])
                    if not installation or row["owner_id"] != installation["account_id"]:
                        continue
                    item = self._installation_item(row, installation["account_type"])
                    if item and item["id"] not in seen_ids and item["repo"] not in seen_repos:
                        seen_ids.add(item["id"])
                        seen_repos.add(item["repo"])
                        app_items.append(item)

        restricted: set[str] = set()
        try:
            oauth_items, has_next = await self._oauth_page(page, restricted)
        except HTTPException as exc:
            detail = exc.detail
            code = detail.get("code") if isinstance(detail, Mapping) else None
            if not installations or code not in {
                "github_authorization_required",
                "github_authorization_denied",
            }:
                raise
            oauth_items, has_next = [], False

        # Keep each upstream OAuth page intact and show each installation repository on one page only.
        items = app_items[(page - 1) * 100 : page * 100]
        for item in oauth_items:
            if item["id"] not in seen_ids and item["repo"] not in seen_repos:
                items.append(item)
                seen_ids.add(item["id"])
                seen_repos.add(item["repo"])
        plugins = await store_call(self.store, "list_plugins")
        submitted = {
            str(p.get("repo") or "").lower().rstrip("/").removesuffix(".git") for p in plugins
        }
        for item in items:
            item["submitted"] = item["repo"] in submitted
        items.sort(key=lambda item: (item["submitted"], item["fork"]))
        return {
            "items": items,
            "next_page": page + 1 if has_next or len(app_items) > page * 100 else None,
            "restricted_organizations": sorted(restricted, key=str.lower),
        }

    @staticmethod
    def _installation_item(row: Mapping[str, Any], owner_type: str) -> dict[str, Any] | None:
        full_name = row["full_name"]
        owner, name = full_name.split("/", 1)
        if (
            not name.startswith("astrbot_plugin_")
            or not row["active"]
            or row["is_private"]
            or row["is_archived"]
            or row["disabled"]
        ):
            return None
        return {
            "id": str(row["repo_external_id"]),
            "name": name,
            "full_name": full_name,
            "repo": row["normalized_repo"],
            "owner": owner,
            "owner_id": str(row["owner_id"]),
            "owner_type": owner_type,
            "description": row.get("description") or "",
            "fork": bool(row.get("fork")),
            "auth_source": "github_app",
            "installation_id": row["installation_id"],
        }

    async def verify(self, repo: str, expected_repository_id: str = "") -> dict[str, Any]:
        canonical = normalize_github_repo(repo)
        response = await self.request("/repos/" + canonical.removeprefix("https://github.com/"))
        if response.status_code == 404:
            raise auth_error(403, "github_repository_unavailable", "仓库不存在或当前授权无法访问")
        if response.status_code != 200:
            raise auth_error(503, "github_unavailable", "GitHub 无法验证仓库权限")
        repository = response.json()
        if repository.get("private") or repository.get("archived") or repository.get("disabled"):
            raise auth_error(
                403, "github_repository_unavailable", "请选择公开、未归档的 GitHub 仓库"
            )
        if expected_repository_id and str(repository["id"]) != expected_repository_id:
            raise auth_error(409, "github_repository_changed", "仓库身份已变化，请刷新列表重新选择")
        if not await self.can_manage(repository):
            raise auth_error(
                403, "github_repository_permission_required", "你当前没有该仓库的写入或管理权限"
            )
        credential = await self.credential()
        return {
            **self.public_repository(repository),
            "github_user_id": credential["github_id"],
            "auth_reference": self.reference,
            "credential_ref": str(credential.get("credential_ref") or ""),
            "user_id": str(self.user["id"]),
            "verified_at": datetime.now(UTC).isoformat(),
        }


async def access_for_request(request: Request, user: Mapping[str, Any]) -> GithubRepositoryAccess:
    factory = getattr(request.app.state, "github_access_factory", GithubRepositoryAccess)
    settings = await runtime_github_app_settings(request.app)
    session = request.cookies.get(settings.session_cookie_name, "")
    return factory(request.app.state.store, settings, user, authorization_reference(session))


def _adapter_for_app(app: Any, settings: Any, provider: str) -> Any:
    factory = getattr(app.state, "git_provider_adapter_factory", None)
    if factory is not None:
        return factory(settings, provider)
    return get_provider_adapter(settings, provider)


async def _upsert_repository_binding(
    store: Any,
    user_id: str,
    proof: Mapping[str, Any],
) -> dict[str, Any] | None:
    if not hasattr(store, "upsert_git_repository_binding"):
        return None
    normalized_repo = str(proof.get("normalized_repo") or "").strip().lower()
    repo_url = str(proof.get("repo") or "").strip()
    provider = str(proof.get("provider") or "github").strip().lower()
    if not normalized_repo or not repo_url:
        return None
    return await store_call(
        store,
        "upsert_git_repository_binding",
        str(user_id),
        normalized_repo=normalized_repo,
        repo_url=repo_url,
        provider=provider,
        instance_url=f"https://{urlsplit(repo_url).netloc}",
        repo_external_id=str(proof.get("repo_external_id") or proof.get("id") or ""),
        owner_id=str(proof.get("owner_id") or ""),
        installation_id=str(proof.get("installation_id") or ""),
        permission_level=str(proof.get("permission_level") or "write"),
        verification_method=str(proof.get("verification_method") or "oauth"),
        credential_ref=str(proof.get("credential_ref") or ""),
        verified_at=proof.get("verified_at"),
    )


async def require_repository_access(
    request: Request,
    user: dict[str, Any],
    repo: str,
    *,
    admin_override: bool = False,
    expected_repository_id: str = "",
    allow_github_app: bool = True,
) -> dict[str, Any]:
    try:
        ref = parse_repository_ref(repo)
    except GitSourceError as exc:
        raise auth_error(exc.status_code, exc.code, exc.message) from exc

    if admin_override and is_admin(user):
        proof: dict[str, Any] = {
            "mode": "site_admin",
            "provider": ref.provider,
            "user_id": str(user["id"]),
            "repo": ref.repo_url,
            "normalized_repo": ref.normalized_repo,
        }
        user["_repository_authorization"] = proof
        return proof

    store = request.app.state.store
    settings = await runtime_github_app_settings(request.app)
    if ref.provider == "github":
        user_id = str(user["id"])
        grant = None
        if allow_github_app and app_available(settings):
            grant = await store_call(
                store, "find_active_github_app_repo_for_user", user_id, ref.normalized_repo
            )
        if grant:
            from .github_app import verify_installation_repository

            verified = await verify_installation_repository(
                settings,
                grant["installation_id"],
                ref.repo_url,
                expected_repository_id or str(grant["repo_external_id"]),
                transport=getattr(request.app.state, "github_app_transport", None),
            )
            if (
                not same_grant(grant, verified)
                or resolved_github_repo_url(verified.get("repo")) != ref.normalized_repo
            ):
                raise grant_changed()
            proof = {
                **verified,
                "user_id": user_id,
                "auth_source": "github_app",
                "verification_method": "github_app",
            }
        else:
            access = await access_for_request(request, user)
            proof = await access.verify(ref.repo_url, expected_repository_id)
            proof.update(auth_source="oauth", verification_method="oauth")
        proof.update(
            provider="github",
            normalized_repo=ref.normalized_repo,
            repo_external_id=str(proof["id"]),
        )
        binding = await _upsert_repository_binding(store, str(user["id"]), proof)
        if binding:
            proof["binding_generation"] = int(binding.get("binding_generation") or 1)
        elif grant:
            raise grant_changed()
        user["_repository_authorization"] = proof
        return proof

    if ref.provider not in THIRD_PARTY_PROVIDERS:
        raise auth_error(400, "unsupported_git_provider", "不支持的 Git 仓库平台")

    adapter = _adapter_for_app(request.app, settings, ref.provider)
    identity, token_set = await ensure_valid_provider_token(
        store, settings, user, ref.provider, adapter=adapter
    )
    try:
        proof_obj = await adapter.verify_repository_access(
            ref,
            user_id=str(user["id"]),
            token_set=token_set,
            credential_ref=str(identity.get("credential_ref") or ""),
            expected_repository_id=expected_repository_id,
        )
    except GitSourceError as exc:
        if exc.status_code == 409 and token_set.refresh_token:
            identity, refreshed = await ensure_valid_provider_token(
                store,
                settings,
                user,
                ref.provider,
                adapter=adapter,
                force_refresh=True,
            )
            try:
                proof_obj = await adapter.verify_repository_access(
                    ref,
                    user_id=str(user["id"]),
                    token_set=refreshed,
                    credential_ref=str(identity.get("credential_ref") or ""),
                    expected_repository_id=expected_repository_id,
                )
            except GitSourceError as retry_exc:
                raise auth_error(
                    retry_exc.status_code, retry_exc.code, retry_exc.message
                ) from retry_exc
        else:
            raise auth_error(exc.status_code, exc.code, exc.message) from exc

    proof = proof_obj.to_dict()
    binding = await _upsert_repository_binding(store, str(user["id"]), proof)
    if binding:
        proof["binding_generation"] = int(binding.get("binding_generation") or 1)
    user["_repository_authorization"] = proof
    return proof


async def require_plugin_submission_gate(
    store: Any,
    actor: Mapping[str, Any],
    owner_user_id: str | None = None,
    *,
    allow_override: bool = False,
) -> None:
    if allow_override or await has_submission_authorization(store, actor):
        return
    if owner_user_id:
        installations = await store_call(store, "list_user_github_app_installations", owner_user_id)
        if any(row.get("status") == "active" for row in installations or []):
            return
    raise auth_error(
        403,
        "oauth_binding_required",
        "请先绑定 OAuth 账号或 GitHub App 安装后再提交或上架插件",
    )


async def require_plugin_repository_access(
    request: Request,
    actor: dict[str, Any],
    plugin: Mapping[str, Any],
    access: PluginManagementAccess | None = None,
    *,
    admin_override: bool = False,
    expected_repository_id: str = "",
) -> dict[str, Any]:
    store = request.app.state.store
    if access is None:
        access = await resolve_plugin_management_access(store, actor, plugin)
    owner_id = str(plugin.get("owner_user_id") or "")
    if access.role != "collaborator":
        proof = await require_repository_access(
            request,
            actor,
            str(plugin["repo"]),
            admin_override=admin_override,
            expected_repository_id=expected_repository_id,
        )
        if owner_id:
            proof["plugin_owner_user_id"] = owner_id
        actor["_repository_authorization"] = proof
        return proof

    grant = access.grant or {}
    try:
        ref = parse_repository_ref(str(plugin["repo"]))
    except GitSourceError as exc:
        raise auth_error(exc.status_code, exc.code, exc.message) from exc
    settings = await runtime_github_app_settings(request.app)
    if ref.provider == "github" and app_available(settings):
        installation_grant = await store_call(
            store, "find_active_github_app_repo_for_user", owner_id, ref.normalized_repo
        )
        if installation_grant:
            from .github_app import verify_installation_repository

            verified = await verify_installation_repository(
                settings,
                installation_grant["installation_id"],
                ref.repo_url,
                expected_repository_id or str(installation_grant["repo_external_id"]),
                transport=getattr(request.app.state, "github_app_transport", None),
            )
            if (
                not same_grant(installation_grant, verified)
                or resolved_github_repo_url(verified.get("repo")) != ref.normalized_repo
            ):
                raise grant_changed()
            proof = {
                **verified,
                "user_id": owner_id,
                "plugin_owner_user_id": owner_id,
                "acting_user_id": str(actor["id"]),
                "auth_source": "github_app",
                "verification_method": "github_app",
                "provider": "github",
                "normalized_repo": ref.normalized_repo,
                "repo_external_id": str(verified["id"]),
            }
            binding = await _upsert_repository_binding(store, owner_id, proof)
            if binding:
                proof["binding_generation"] = int(binding.get("binding_generation") or 1)
            else:
                raise grant_changed()
            actor["_repository_authorization"] = proof
            return proof

    proof = await require_repository_access(
        request,
        actor,
        str(plugin["repo"]),
        expected_repository_id=expected_repository_id,
        allow_github_app=False,
    )
    proof.update(
        plugin_owner_user_id=owner_id,
        acting_user_id=str(actor["id"]),
        management_grant_id=str(grant.get("id") or ""),
    )
    actor["_repository_authorization"] = proof
    return proof


async def _verify_admin_publication(
    store: Any,
    user: Mapping[str, Any],
    artifact: Mapping[str, Any],
    plugin: Mapping[str, Any],
    proof: Mapping[str, Any],
    approval: Mapping[str, Any],
    loader: Callable[[str], Awaitable[Mapping[str, Any]]] | None,
) -> None:
    reviewer = await store_call(store, "get_user_by_id", approval.get("reviewer_user_id"))
    if not reviewer or not is_admin(reviewer):
        raise auth_error(403, "reviewer_role_changed", "批准人的管理权限已失效")
    if str(user.get("github_id") or user["id"]) != str(proof.get("github_user_id") or ""):
        raise auth_error(403, "github_identity_changed", "提交者的 GitHub 身份已变化")
    if not proof.get("id") or not proof.get("owner_id") or not proof.get("verified_at"):
        raise auth_error(403, "github_authorization_required", "缺少提交时的仓库权限证据")
    approved_sha = (approval.get("metadata") or {}).get("archive_sha256")
    if approved_sha and approved_sha != artifact["archive_sha256"]:
        raise auth_error(409, "artifact_identity_changed", "批准的插件包与当前包不一致")
    canonical = normalize_github_repo(plugin["repo"])
    if any(
        normalize_github_repo(str(value or "")) != canonical
        for value in (proof.get("repo"), artifact.get("source_repo"))
    ):
        raise auth_error(409, "github_repository_changed", "提交后仓库地址已变化")
    if loader is None:
        raise auth_error(503, "site_github_authorization_unavailable", "站点仓库复核尚未配置")
    current = await loader(canonical)
    if (
        current.get("private") is not False
        or current.get("archived") is not False
        or current.get("disabled", False) is not False
    ):
        raise auth_error(403, "github_repository_unavailable", "仓库必须公开且未归档或禁用")
    current_repo = resolved_github_repo_url(f"https://github.com/{current.get('full_name') or ''}")
    if (
        str(current.get("id") or "") != str(proof["id"])
        or str((current.get("owner") or {}).get("id") or "") != str(proof["owner_id"])
        or current_repo != canonical
    ):
        raise auth_error(409, "github_repository_changed", "GitHub 仓库身份或所属方已变化")


def _same_repo(left: Any, right: Any) -> bool:
    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    if not left_text or not right_text:
        return False
    try:
        return normalize_git_repo_key(left_text) == normalize_git_repo_key(right_text)
    except GitSourceError:
        try:
            return normalize_github_repo(left_text) == normalize_github_repo(right_text)
        except Exception:
            return left_text.lower() == right_text.lower()


async def _verify_third_party_publication(
    request: Request,
    store: Any,
    user: Mapping[str, Any],
    artifact: Mapping[str, Any],
    plugin: Mapping[str, Any],
    proof: Mapping[str, Any],
    admin_approval: Mapping[str, Any] | None,
) -> None:
    try:
        ref = parse_repository_ref(str(plugin.get("repo") or ""))
    except GitSourceError as exc:
        raise auth_error(exc.status_code, exc.code, exc.message) from exc

    if admin_approval is not None:
        reviewer = await store_call(store, "get_user_by_id", admin_approval.get("reviewer_user_id"))
        if not reviewer or not is_admin(reviewer):
            raise auth_error(403, "reviewer_role_changed", "批准人的管理权限已失效")
        approved_sha = (admin_approval.get("metadata") or {}).get("archive_sha256")
        if approved_sha and approved_sha != artifact["archive_sha256"]:
            raise auth_error(409, "artifact_identity_changed", "批准的插件包与当前包不一致")

    if any(
        not _same_repo(value, ref.repo_url)
        for value in (proof.get("repo"), artifact.get("source_repo"))
    ):
        raise auth_error(409, "git_repository_changed", "提交后仓库地址已变化")

    if hasattr(store, "get_active_git_repository_binding"):
        binding = await store_call(store, "get_active_git_repository_binding", ref.normalized_repo)
        if not binding or str(binding.get("user_id") or "") != str(user["id"]):
            raise auth_error(403, "git_binding_revoked", "仓库归属绑定已失效或已变更")
        expected_gen = proof.get("binding_generation")
        if expected_gen and int(binding.get("binding_generation") or 0) != int(expected_gen):
            raise auth_error(403, "git_binding_changed", "仓库绑定代次已变更，需要重新验证")
        if proof.get("id") and str(binding.get("repo_external_id") or "") != str(proof["id"]):
            raise auth_error(409, "git_repository_changed", "仓库外部标识与绑定记录不一致")

    settings = request.app.state.settings
    adapter = _adapter_for_app(request.app, settings, ref.provider)
    _, token_set = await ensure_valid_provider_token(
        store, settings, user, ref.provider, adapter=adapter
    )
    try:
        current = await adapter.verify_repository_access(
            ref,
            user_id=str(user["id"]),
            token_set=token_set,
            expected_repository_id=str(proof.get("id") or ""),
        )
    except GitSourceError as exc:
        if exc.status_code == 409 and token_set.refresh_token:
            _, refreshed = await ensure_valid_provider_token(
                store, settings, user, ref.provider, adapter=adapter, force_refresh=True
            )
            try:
                current = await adapter.verify_repository_access(
                    ref,
                    user_id=str(user["id"]),
                    token_set=refreshed,
                    expected_repository_id=str(proof.get("id") or ""),
                )
            except GitSourceError as retry_exc:
                raise auth_error(
                    retry_exc.status_code, retry_exc.code, retry_exc.message
                ) from retry_exc
        else:
            raise auth_error(exc.status_code, exc.code, exc.message) from exc

    if (
        str(current.repo_external_id) != str(proof.get("id") or "")
        or str(current.owner_id) != str(proof.get("owner_id") or "")
        or (
            proof.get("provider_user_id")
            and str(current.provider_user_id) != str(proof.get("provider_user_id"))
        )
    ):
        raise auth_error(403, "git_repository_changed", "第三方平台身份或仓库归属已变化")


async def _verify_app_publication_evidence(
    store: Any,
    artifact: Mapping[str, Any],
    plugin: Mapping[str, Any],
    proof: Mapping[str, Any],
    decisions: list[dict[str, Any]],
) -> None:
    canonical = resolved_github_repo_url(plugin.get("repo"))
    if (
        not canonical
        or proof.get("provider") != "github"
        or proof.get("mode") == "site_admin"
        or not proof.get("verified_at")
        or resolved_github_repo_url(proof.get("repo")) != canonical
        or resolved_github_repo_url(artifact.get("source_repo")) != canonical
        or (
            plugin.get("repo_external_id")
            and str(plugin["repo_external_id"]) != str(proof.get("id"))
        )
    ):
        raise auth_error(409, "github_repository_changed", "送审来源与授权仓库不符")
    approval = next(
        (
            d
            for d in reversed(decisions)
            if d.get("to_status") == "approved"
            and d.get("action") in {"approve", "manual_approve", "auto_approve"}
        ),
        None,
    )
    if not approval or artifact.get("review_status") != "approved":
        raise auth_error(403, "cdn_authorization_required", "缺少有效的插件包批准记录")
    metadata = approval.get("metadata") or {}
    manual = approval["action"] != "auto_approve"
    if manual:
        reviewer = await store_call(store, "get_user_by_id", approval.get("reviewer_user_id"))
        if approval.get("source") != "admin" or not reviewer or not is_admin(reviewer):
            raise auth_error(403, "reviewer_role_changed", "批准人的管理权限已失效")
    elif approval.get("source") != "policy" or metadata.get("cdn_whitelist"):
        raise auth_error(403, "cdn_whitelist_ineligible", "安装授权不支持管理员白名单直发")
    review = artifact["submitted_by_snapshot"].get("review_snapshot")
    digest = artifact["archive_sha256"]
    approved_sha = metadata.get("archive_sha256")
    if not manual and approved_sha is None and review:
        approved_sha = review.get("archive_sha256")
    if not digest or approved_sha != digest:
        raise auth_error(409, "artifact_identity_changed", "批准的包与当前包不一致")
    if review is not None:
        if artifact_has_cdn_binding(artifact) and (
            type(review.get("cdn_generation")) is not int
            or review["cdn_generation"] != cdn_generation(plugin)
        ):
            raise auth_error(409, "cdn_disabled_or_changed", "送审后的 CDN 授权已变化")
        if (
            review.get("archive_sha256") != digest
            or resolved_github_repo_url(review.get("source_repo")) != canonical
        ):
            raise auth_error(409, "artifact_identity_changed", "送审快照与当前插件包不一致")


async def verify_publication_access(
    request: Request,
    artifact_id: str,
    *,
    site_repository_loader: Callable[[str], Awaitable[Mapping[str, Any]]] | None = None,
    oauth_repository_loader: Callable[[str], Awaitable[Mapping[str, Any]]] | None = None,
) -> dict[str, str]:
    repository = request.app.state.artifact_runtime.repository
    artifact = await repository.get_artifact(artifact_id)
    if not artifact:
        raise auth_error(404, "artifact_not_found", "插件版本不存在")
    submitted_snapshot = artifact.get("submitted_by_snapshot")
    snapshot: Mapping[str, object] = (
        submitted_snapshot if isinstance(submitted_snapshot, Mapping) else {}
    )
    raw_proof = snapshot.get("repository_authorization")
    proof: Mapping[str, object] | None = raw_proof if isinstance(raw_proof, Mapping) else None
    if not proof and artifact.get("hosting_mode") != "zip":
        raise auth_error(403, "github_authorization_required", "该版本缺少仓库权限凭据")

    store = request.app.state.store
    settings = await runtime_github_app_settings(request.app)
    user = await store_call(store, "get_user_by_id", artifact.get("submitted_by"))
    plugin = await store_call(store, "get_plugin", artifact["plugin_id"])
    if plugin and plugin.get("hosting_mode") == "zip":
        if not user:
            raise auth_error(403, "plugin_owner_changed", "提交账号已不存在")
        if plugin.get("status") in {"deleted", "banned", "blocked", "rejected"} and not is_admin(
            user
        ):
            raise auth_error(403, "plugin_unavailable", "插件当前不可发布")
        if not cdn_enabled(plugin):
            raise auth_error(409, "cdn_disabled_or_changed", "纯 ZIP 插件必须保持 CDN 开启")
        if artifact.get("review_status") != "approved":
            raise auth_error(403, "cdn_authorization_required", "缺少有效的插件包批准记录")
        if str(artifact.get("submitted_by") or "") != str(user.get("id") or ""):
            raise auth_error(403, "plugin_owner_changed", "提交身份已变化")
        if proof is None:
            raise auth_error(403, "plugin_owner_changed", "提交身份已变化")
        zip_proof = proof
        actor_id = str(user["id"])
        if (
            zip_proof.get("mode") != "zip"
            or zip_proof.get("user_id") != actor_id
            or zip_proof.get("acting_user_id") != actor_id
        ):
            raise auth_error(403, "plugin_owner_changed", "提交身份已变化")
        if (actor_id != plugin["owner_user_id"]) != bool(zip_proof.get("management_grant_id")):
            raise auth_error(403, "plugin_management_grant_revoked", "协管授权已失效")
        if str(zip_proof.get("plugin_owner_user_id") or "") != str(
            plugin.get("owner_user_id") or ""
        ):
            raise auth_error(403, "plugin_owner_changed", "插件维护者已变化，需要重新提交")
        await require_active_delegated_grant(store, plugin, zip_proof)
        review_snapshot = (artifact.get("submitted_by_snapshot") or {}).get("review_snapshot") or {}
        if review_snapshot.get("tree_sha256") not in {
            None,
            "",
            artifact.get("tree_sha256"),
        } or review_snapshot.get("cdn_generation") not in {None, "", cdn_generation(plugin)}:
            raise auth_error(409, "artifact_identity_changed", "送审快照摘要或 CDN 代次已变化")
        if review_snapshot.get("archive_sha256") not in {None, "", artifact.get("archive_sha256")}:
            raise auth_error(409, "artifact_identity_changed", "送审快照与当前插件包不一致")
        if not artifact.get("archive_sha256") or int(artifact.get("size_bytes") or 0) <= 0:
            raise auth_error(409, "artifact_identity_changed", "隔离包摘要或大小无效")
        storage = getattr(request.app.state.artifact_runtime, "storage", None)
        if storage is None:
            raise auth_error(503, "artifact_storage_unavailable", "插件包存储尚未配置")
        with tempfile.TemporaryDirectory(prefix="zip-publication-auth-") as directory:
            stored = await storage.download_quarantine(
                str(artifact.get("quarantine_key") or ""),
                Path(directory) / "source.zip",
            )
        if stored.sha256 != artifact.get("archive_sha256") or stored.size_bytes != int(
            artifact.get("size_bytes") or 0
        ):
            raise auth_error(409, "artifact_identity_changed", "隔离包摘要或大小已变化")
        return {
            "artifact_id": artifact_id,
            "archive_sha256": artifact["archive_sha256"],
            "repo": "",
            "owner_user_id": str(plugin["owner_user_id"]),
        }
    if proof is None:
        raise auth_error(403, "github_authorization_required", "该版本缺少仓库权限凭据")

    if (
        not user
        or not plugin
        or str(plugin.get("owner_user_id")) != proof.get("plugin_owner_user_id")
    ):
        raise auth_error(403, "plugin_owner_changed", "插件维护者已变化，需要重新提交")
    expected_submitter = str(proof.get("acting_user_id") or proof.get("user_id") or "")
    if str(user["id"]) != expected_submitter:
        raise auth_error(403, "github_identity_changed", "提交身份已变化")
    await require_active_delegated_grant(store, plugin, proof)
    if proof.get("origin") == "admin_cdn_submission" and not is_admin(user):
        raise auth_error(403, "cdn_role_changed", "提交者的管理权限已失效")
    app_proof = uses_installation(proof)
    decisions = []
    whitelist_approval = None
    admin_approval = None
    if artifact.get("review_status") == "approved":
        decisions = await repository.list_review_decisions(artifact_id)
        if any(
            decision.get("action") == "auto_approve"
            and (decision.get("metadata") or {}).get("cdn_whitelist") is True
            for decision in decisions
        ):
            current = await repository.get_publication_artifact(artifact_id)
            if not current or not current.get("whitelist_approval"):
                raise auth_error(403, "cdn_whitelist_ineligible", "该版本没有有效的白名单决定")
            if (
                current["archive_sha256"] != artifact["archive_sha256"]
                or current["submitted_by_snapshot"] != artifact["submitted_by_snapshot"]
            ):
                raise auth_error(409, "artifact_identity_changed", "提交的包或仓库授权已变化")
            try:
                check_whitelist_approval(current)
                whitelist_approval = current["whitelist_approval"]
            except (WhitelistPublicationError, CdnPublicationError) as exc:
                raise auth_error(403, exc.code, "该版本的管理员 CDN 白名单授权已失效") from exc
        admin_approval = next(
            (
                decision
                for decision in reversed(decisions)
                if decision.get("source") == "admin"
                and decision.get("action") in {"approve", "manual_approve"}
                and decision.get("to_status") == "approved"
            ),
            None,
        )

    if artifact_has_cdn_binding(artifact) and not cdn_enabled(plugin):
        raise auth_error(409, "cdn_disabled_or_changed", "该插件已关闭 CDN")

    try:
        plugin_ref = parse_repository_ref(str(plugin.get("repo") or ""))
        provider = str(proof.get("provider") or plugin_ref.provider).lower()
    except GitSourceError:
        provider = str(proof.get("provider") or "github").lower()

    transport = getattr(request.app.state, "github_app_transport", None)
    oauth_loader = None if app_proof else site_repository_loader or oauth_repository_loader

    if proof.get("mode") == "cdn_subscription":
        subscription = await CdnSubscriptions(store).get(plugin["id"])
        if subscription is None or artifact.get("review_status") != "approved":
            raise auth_error(403, "cdn_authorization_required", "缺少有效的 CDN 授权或批准")
        bound = subscription["authorization"]
        if (app_proof or uses_installation(bound)) and not same_subscription_scope(proof, bound):
            raise auth_error(403, "cdn_identity_changed", "CDN 提交来源或仓库绑定代次已变化")
        if app_proof:
            await _verify_app_publication_evidence(store, artifact, plugin, proof, decisions)
        if provider == "github" and not app_proof and oauth_loader is None:
            raise auth_error(403, "cdn_authorization_required", "缺少有效的 CDN 授权或批准")
        actor, platform_repository = await verify_subscription(
            store,
            plugin,
            subscription,
            oauth_loader,
            settings=settings,
            github_app_transport=transport,
            installation_repository_loader=site_repository_loader if app_proof else None,
            adapter_factory=getattr(request.app.state, "git_provider_adapter_factory", None),
        )
        if (
            str(actor["id"]) != str(proof.get("user_id") or "")
            or not _same_repo(artifact["source_repo"], plugin["repo"])
            or any(str(proof.get(key)) != str(bound.get(key)) for key in ("id", "owner_id"))
            or not _same_repo(proof.get("repo"), bound.get("repo"))
        ):
            raise auth_error(403, "cdn_identity_changed", "CDN 提交来源已变化")
        if admin_approval and not app_proof:
            reviewer = await store_call(
                store, "get_user_by_id", admin_approval.get("reviewer_user_id")
            )
            if not reviewer or not is_admin(reviewer):
                raise auth_error(403, "reviewer_role_changed", "批准人的管理权限已失效")
            approved_sha = (admin_approval.get("metadata") or {}).get("archive_sha256")
            if approved_sha and approved_sha != artifact["archive_sha256"]:
                raise auth_error(409, "artifact_identity_changed", "批准包已变化")
        verified_ids = {}
        if whitelist_approval:
            if provider == "github":
                verified_ids = {
                    "repo_external_id": str(platform_repository["id"]),
                    "repo_owner_id": str(platform_repository["owner"]["id"]),
                }
            else:
                platform_proof = platform_repository["proof"]
                verified_ids = {
                    "repo_external_id": str(platform_proof.repo_external_id),
                    "repo_owner_id": str(platform_proof.owner_id),
                }
            try:
                check_verified_repository(whitelist_approval, verified_ids)
            except WhitelistPublicationError as exc:
                raise auth_error(403, exc.code, "平台仓库身份与白名单决定不一致") from exc
        return {
            "artifact_id": artifact_id,
            "archive_sha256": artifact["archive_sha256"],
            "repo": plugin["repo"],
            "owner_user_id": str(plugin["owner_user_id"]),
            **verified_ids,
        }
    if app_proof:
        await _verify_app_publication_evidence(store, artifact, plugin, proof, decisions)
        await recheck_installation(
            store,
            settings,
            proof,
            normalize_github_repo(plugin["repo"]),
            transport=transport,
            installation_repository_loader=site_repository_loader,
        )
    elif proof.get("mode") == "site_admin":
        if not is_admin(user) or not _same_repo(plugin["repo"], proof.get("repo")):
            raise auth_error(403, "github_identity_changed", "管理权限或插件仓库已变化")
    elif provider in THIRD_PARTY_PROVIDERS:
        await _verify_third_party_publication(
            request, store, user, artifact, plugin, proof, admin_approval
        )
    elif admin_approval is not None:
        await _verify_admin_publication(
            store, user, artifact, plugin, proof, admin_approval, oauth_loader
        )
    else:
        auth_reference = proof.get("auth_reference")
        repository_id = proof.get("id")
        if not isinstance(auth_reference, str) or not isinstance(repository_id, str):
            raise auth_error(403, "github_authorization_required", "缺少提交时的仓库权限证据")
        factory = getattr(request.app.state, "github_access_factory", GithubRepositoryAccess)
        access = factory(store, settings, user, auth_reference)
        try:
            current = await access.verify(plugin["repo"], repository_id)
        except HTTPException as exc:
            if (
                not isinstance(exc.detail, dict)
                or exc.detail.get("code") != "github_authorization_required"
            ):
                raise
            reference = await store_call(store, "get_latest_github_authorization", str(user["id"]))
            if not reference or reference == auth_reference:
                raise
            current = await factory(store, settings, user, reference).verify(
                plugin["repo"], repository_id
            )
        if (
            current["github_user_id"] != proof["github_user_id"]
            or current["owner_id"] != proof["owner_id"]
        ):
            raise auth_error(403, "github_repository_changed", "GitHub 身份或仓库所属方已变化")
    return {
        "artifact_id": artifact_id,
        "archive_sha256": artifact["archive_sha256"],
        "repo": plugin["repo"],
        "owner_user_id": str(plugin["owner_user_id"]),
    }
