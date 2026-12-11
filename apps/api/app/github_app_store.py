"""GitHub App installation records, repository snapshots and in-process store operations."""

from __future__ import annotations

import time
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import wraps
from types import EllipsisType
from typing import Any

from fastapi import HTTPException

from .git_sources.models import parse_repository_ref


Record = dict[str, Any]
ExpectedUpdatedAt = str | None | EllipsisType


def conflict(code: str, message: str) -> HTTPException:
    return HTTPException(409, {"code": code, "error": message})


def required_id(value: Any) -> str:
    result = str(value or "").strip()
    if not result:
        raise ValueError("GitHub App identifier is required")
    return result


def timestamp(previous: str | None = None) -> str:
    now = datetime.now(UTC)
    if previous:
        now = max(now, datetime.fromisoformat(previous) + timedelta(microseconds=1))
    return now.isoformat().replace("+00:00", "Z")


def claim_matches(
    record: Record, current: Record | None, expected_updated_at: ExpectedUpdatedAt
) -> bool:
    if current and current["linked_user_id"] != required_id(record.get("linked_user_id")):
        if current["status"] == "active" or (
            current["status"] == "suspended" and expected_updated_at is ...
        ):
            raise conflict("github_app_installation_conflict", "该安装已关联其他市场账号")
    if expected_updated_at is ...:
        return True
    return expected_updated_at == (current["updated_at"] if current else None)


def installation_record(record: Record, current: Record | None) -> Record:
    user = required_id(record.get("linked_user_id"))
    if current and current["status"] == "deleted":
        raise conflict("github_app_installation_deleted", "GitHub 已删除该安装")
    retained = current if current and current["linked_user_id"] == user else {}
    values = {**retained, **record}
    default_status = retained.get("status", "active")
    status = record.get("status", "active" if default_status == "revoked" else default_status)
    selection = values.get("repository_selection", "selected")
    if status not in {"active", "suspended", "deleted", "revoked"} or selection not in {
        "all",
        "selected",
    }:
        raise ValueError("Invalid GitHub App installation status or repository selection")
    if values.get("account_type") not in {"Organization", "User"}:
        raise ValueError("Invalid GitHub App installation account type")
    now = timestamp(current["updated_at"] if current else None)
    return {
        "installation_id": required_id(record["installation_id"]),
        "app_id": str(values.get("app_id") or ""),
        "account_id": required_id(values.get("account_id")),
        "account_login": str(values.get("account_login") or ""),
        "account_type": str(values.get("account_type") or ""),
        "linked_user_id": user,
        "installed_by_github_id": str(values.get("installed_by_github_id") or ""),
        "installed_by_github_login": str(values.get("installed_by_github_login") or ""),
        "synced_at": retained.get("synced_at"),
        "revoked_at": None if status == "active" else now,
        "repository_selection": selection,
        "permissions": deepcopy(dict(values.get("permissions") or {})),
        "status": status,
        "revoke_reason": "" if status == "active" else str(values.get("revoke_reason") or ""),
        "created_at": current["created_at"] if current else now,
        "updated_at": now,
    }


def snapshot_matches(current: Record | None, record: Record, expected_updated_at: str) -> bool:
    return bool(
        current
        and current["status"] not in {"revoked", "deleted"}
        and current["updated_at"] == expected_updated_at
        and current["linked_user_id"] == str(record.get("linked_user_id"))
    )


def repo_key(value: str) -> str:
    ref = parse_repository_ref(value)
    if ref.provider != "github":
        raise ValueError("Expected a GitHub repository URL")
    return ref.normalized_repo


def repository_records(installation_id: str, repos: list[Record]) -> dict[str, Record]:
    result = {}
    names = set()
    for repo in repos:
        if (
            repo.get("installation_id") is not None
            and str(repo["installation_id"]) != installation_id
        ):
            raise ValueError("Repository belongs to another GitHub App installation")
        url = repo.get("repo_url")
        if not url and repo.get("full_name"):
            url = "https://github.com/" + repo["full_name"]
        ref = parse_repository_ref(url or repo.get("normalized_repo"))
        if ref.provider != "github" or (
            repo.get("normalized_repo") and repo_key(repo["normalized_repo"]) != ref.normalized_repo
        ):
            raise ValueError("Inconsistent GitHub repository URLs")
        rid = required_id(repo.get("repo_external_id"))
        if rid in result or ref.normalized_repo in names:
            raise ValueError("Duplicate repository in GitHub App snapshot")
        names.add(ref.normalized_repo)
        result[rid] = {
            "installation_id": installation_id,
            "repo_external_id": rid,
            "normalized_repo": ref.normalized_repo,
            "repo_url": ref.repo_url,
            "full_name": ref.full_path,
            "owner_id": required_id(repo.get("owner_id")),
            "owner_login": ref.owner,
            "is_private": bool(repo.get("is_private", repo.get("private", False))),
            "is_archived": bool(repo.get("is_archived", repo.get("archived", False))),
            "active": bool(repo.get("active", True)),
            "disabled": bool(repo.get("disabled")),
            "description": str(repo.get("description") or ""),
            "fork": bool(repo.get("fork")),
        }
    return result


def usable(installation: Record, repo: Record) -> bool:
    return (
        installation["status"] == "active"
        and repo["active"]
        and installation["account_id"] == repo["owner_id"]
        and not (repo["is_private"] or repo["is_archived"] or repo["disabled"])
    )


def binding_key(method: str, installation_id: str | None, provider: str, url: str, key: str) -> str:
    if method == "oauth" and not installation_id:
        return str(key or "").strip().lower()
    if method == "github_app" and installation_id and provider == "github":
        normalized = repo_key(url)
        if normalized == repo_key(key):
            return normalized
    raise conflict("github_app_binding_invalid", "仓库验证方式、安装或地址不匹配")


def check_binding(repo: Record | None, external_id: str, owner_id: str) -> None:
    if (
        not repo
        or repo["repo_external_id"] != str(external_id)
        or repo["owner_id"] != str(owner_id)
    ):
        raise conflict("github_app_repository_unavailable", "当前安装未授权该市场账号使用此仓库")


def locked(method: Any) -> Any:
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapped


def app_write(method: Any) -> Any:
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._github_app_write():
            return method(self, *args, **kwargs)

    return wrapped


class MemoryGithubAppStore:
    def _check_retained_installations(self, user_id: str) -> None:
        if any(
            i["linked_user_id"] == user_id for i in self.state["githubAppInstallations"].values()
        ):
            raise conflict(
                "github_app_installation_retained", "不能删除留有 GitHub App 安装记录的账号"
            )

    def _github_app_write(self):
        return self._lock

    def _save_installation(
        self,
        installation: Record,
        repos: dict[str, Record] | None,
        removed: list[str] | None = None,
    ) -> Record:
        iid = installation["installation_id"]
        now = installation["updated_at"]
        if installation["status"] != "active":
            repos, removed = {}, None
        elif repos is not None:
            installation["synced_at"] = now
        if repos is not None:
            previous = self.state["githubAppRepos"].get(iid, {})
            inactive = previous.keys() - repos.keys() if removed is None else set(removed)
            merged = dict(previous)
            for rid in inactive:
                if rid in previous and previous[rid]["active"]:
                    merged[rid] = {**previous[rid], "active": False, "updated_at": now}
            merged.update({rid: {**repo, "updated_at": now} for rid, repo in repos.items()})
            active_keys = [r["normalized_repo"] for r in merged.values() if r["active"]]
            if len(active_keys) != len(set(active_keys)):
                raise ValueError("Duplicate active repository in GitHub App snapshot")
            self.state["githubAppRepos"][iid] = merged
        self.state["githubAppInstallations"][iid] = installation
        granted = self.state["githubAppRepos"].get(iid, {})
        for binding in self.state["gitBindings"]:
            if binding.get("installation_id") != iid or binding.get("revoked_at") is not None:
                continue
            repo = granted.get(binding["repo_external_id"])
            if (
                not repo
                or not usable(installation, repo)
                or repo["owner_id"] != binding["owner_id"]
                or repo["normalized_repo"] != binding["normalized_repo"]
                or installation["linked_user_id"] != binding["user_id"]
            ):
                binding.update(
                    revoked_at=installation["updated_at"],
                    updated_at=installation["updated_at"],
                    revoke_reason=installation["revoke_reason"] or "github_app_repository_removed",
                )
        return deepcopy(installation)

    @app_write
    def upsert_github_app_installation(
        self,
        record: Record,
        *,
        repos: list[Record] | None = None,
        expected_updated_at: ExpectedUpdatedAt = ...,
    ) -> Record | None:
        iid = required_id(record["installation_id"])
        current = self.state["githubAppInstallations"].get(iid)
        if not claim_matches(record, current, expected_updated_at):
            return None
        installation = installation_record(record, current)
        if not self.get_user_by_id(installation["linked_user_id"]):
            raise ValueError("Unknown market user for GitHub App installation")
        return self._save_installation(
            installation, repository_records(iid, repos) if repos is not None else None
        )

    @app_write
    def update_github_app_installation_snapshot(
        self, record: Record, repos: list[Record], *, expected_updated_at: str
    ) -> Record | None:
        iid = required_id(record["installation_id"])
        current = self.state["githubAppInstallations"].get(iid)
        if not snapshot_matches(current, record, expected_updated_at):
            return None
        return self._save_installation(
            installation_record(record, current), repository_records(iid, repos)
        )

    @locked
    def get_github_app_installation(self, installation_id: str) -> Record | None:
        return deepcopy(self.state["githubAppInstallations"].get(str(installation_id)))

    @locked
    def list_user_github_app_installations(self, user_id: str) -> list[Record]:
        return [
            deepcopy(i)
            for _, i in sorted(self.state["githubAppInstallations"].items())
            if i["linked_user_id"] == user_id
        ]

    @app_write
    def revoke_github_app_installation(
        self,
        installation_id: str,
        *,
        status: str = "revoked",
        reason: str = "",
        linked_user_id: str | None = None,
    ) -> Record | None:
        if status not in {"deleted", "suspended", "revoked"}:
            raise ValueError("Invalid GitHub App revocation status")
        current = self.state["githubAppInstallations"].get(str(installation_id))
        if not current or (
            linked_user_id is not None and current["linked_user_id"] != linked_user_id
        ):
            return None
        if current["status"] == "deleted" or (
            current["status"] == "revoked" and status != "deleted"
        ):
            return deepcopy(current)
        now = timestamp(current["updated_at"])
        return self._save_installation(
            {
                **current,
                "status": status,
                "revoke_reason": reason,
                "revoked_at": now,
                "updated_at": now,
            },
            {},
        )

    def _change_repos(
        self, installation_id: str, added: list[Record], removed: list[str] | None
    ) -> list[Record]:
        iid = str(installation_id)
        current = self.state["githubAppInstallations"].get(iid)
        if not current or current["status"] != "active":
            return []
        repos = repository_records(iid, added)
        self._save_installation(
            {**current, "updated_at": timestamp(current["updated_at"])}, repos, removed
        )
        return self.list_github_app_installation_repos(iid)

    @app_write
    def replace_github_app_installation_repos(
        self, installation_id: str, repos: list[Record]
    ) -> list[Record]:
        return self._change_repos(installation_id, repos, None)

    @app_write
    def apply_github_app_installation_repo_delta(
        self, installation_id: str, added: list[Record], removed: list[str]
    ) -> list[Record]:
        return self._change_repos(installation_id, added, removed)

    @locked
    def list_github_app_installation_repos(self, installation_id: str) -> list[Record]:
        rows = self.state["githubAppRepos"].get(str(installation_id), {}).values()
        return sorted(
            (deepcopy(r) for r in rows if r["active"]), key=lambda r: r["normalized_repo"]
        )

    def _active_repos(self, user_id: str | None = None, key: str | None = None) -> list[Record]:
        result = []
        for iid, installation in self.state["githubAppInstallations"].items():
            if user_id is not None and installation["linked_user_id"] != user_id:
                continue
            for repo in self.state["githubAppRepos"].get(iid, {}).values():
                if usable(installation, repo) and (key is None or key == repo["normalized_repo"]):
                    result.append(
                        {
                            **repo,
                            "linked_user_id": installation["linked_user_id"],
                            "account_id": installation["account_id"],
                            "account_type": installation["account_type"],
                            "account_login": installation["account_login"],
                            "status": installation["status"],
                        }
                    )
        return sorted(result, key=lambda r: (r["normalized_repo"], r["installation_id"]))

    @locked
    def list_user_github_app_repos(self, user_id: str) -> list[Record]:
        return self._active_repos(user_id)

    @locked
    def find_active_github_app_repo_for_user(
        self, user_id: str, normalized_repo: str
    ) -> Record | None:
        return next(iter(self._active_repos(user_id, repo_key(normalized_repo))), None)

    @locked
    def find_active_github_app_installation_for_repo(self, normalized_repo: str) -> Record | None:
        return next(iter(self._active_repos(key=repo_key(normalized_repo))), None)

    @app_write
    def revoke_git_repository_bindings_for_installation(
        self, installation_id: str, *, normalized_repos: list[str] | None = None, reason: str = ""
    ) -> int:
        iid = required_id(installation_id)
        names = None if normalized_repos is None else {repo_key(url) for url in normalized_repos}
        now = timestamp()
        count = 0
        for binding in self.state["gitBindings"]:
            if (
                binding.get("verification_method") == "github_app"
                and binding.get("installation_id") == iid
                and binding.get("revoked_at") is None
                and (names is None or binding["normalized_repo"] in names)
            ):
                binding.update(revoked_at=now, updated_at=now, revoke_reason=reason)
                count += 1
        return count

    @app_write
    def record_github_app_webhook_delivery(
        self, delivery_id: str, ttl_seconds: int = 86400
    ) -> bool:
        key = required_id(delivery_id)
        if ttl_seconds <= 0:
            raise ValueError("GitHub App delivery TTL must be positive")
        now = time.time()
        entries = self.state["githubAppDeliveries"]
        self.state["githubAppDeliveries"] = entries = {k: v for k, v in entries.items() if v > now}
        if key in entries:
            return False
        entries[key] = now + ttl_seconds
        return True

    @app_write
    def forget_github_app_webhook_delivery(self, delivery_id: str) -> bool:
        return self.state["githubAppDeliveries"].pop(required_id(delivery_id), None) is not None
