"""Sync GitHub repository metadata and releases to CNB via CNB Open API."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

GITHUB_API_BASE = "https://api.github.com"
CNB_API_BASE = "https://api.cnb.cool"
CNB_API_HOST = "api.cnb.cool"
DEFAULT_REPOSITORY = "Astrhub/Astrbot_Community_Plugins"
USER_AGENT = "astrbot-market-cnb-sync"
HTTP_TIMEOUT_SECONDS = 60
STREAM_CHUNK_SIZE = 65536
PER_PAGE = 100

REPO_SLUG_PATTERN = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+$")
SAFE_PATH_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9._:@%+\-/]+$")


class SyncError(RuntimeError):
    """Raised when syncing GitHub state to CNB fails."""


class _SafeAssetRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTPS redirects and strip Authorization when the host changes."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        parsed_new = urllib.parse.urlsplit(newurl)
        if parsed_new.scheme != "https" or not parsed_new.hostname:
            raise SyncError("拒绝跟随非 HTTPS 附件下载重定向")

        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None

        parsed_old = urllib.parse.urlsplit(req.full_url)
        if parsed_old.hostname != parsed_new.hostname:
            redirected.remove_header("Authorization")
            redirected.unredirected_hdrs.pop("Authorization", None)
        return redirected


def validate_repo_slug(slug: str, label: str) -> str:
    value = slug.strip().strip("/")
    if not value or not REPO_SLUG_PATTERN.fullmatch(value) or ".." in value.split("/"):
        raise SyncError(f"{label} 格式无效：{slug!r}")
    return value


def normalize_topics(raw: Any) -> list[str]:
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, list | tuple):
        items = [str(item) for item in raw]
    else:
        return []

    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        topic = item.strip()
        if topic and topic not in seen:
            seen.add(topic)
            result.append(topic)
    return result


def parse_iso_timestamp(raw: Any) -> datetime.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=datetime.UTC)
    return parsed.astimezone(datetime.UTC)


def build_repo_patch(
    github_repo: dict[str, Any],
    cnb_repo: dict[str, Any],
) -> dict[str, Any] | None:
    desired_description = str(github_repo.get("description") or "")
    desired_site = str(github_repo.get("homepage") or "")
    desired_topics = normalize_topics(github_repo.get("topics"))

    license_info = github_repo.get("license")
    desired_license = ""
    if isinstance(license_info, dict):
        spdx_id = str(license_info.get("spdx_id") or "").strip()
        if spdx_id and spdx_id.upper() != "NOASSERTION":
            desired_license = spdx_id

    current_description = str(cnb_repo.get("description") or "")
    current_site = str(cnb_repo.get("site") or "")
    current_topics = normalize_topics(cnb_repo.get("topics"))
    current_license = str(cnb_repo.get("license") or "")

    unchanged = (
        desired_description == current_description
        and desired_site == current_site
        and sorted(desired_topics) == sorted(current_topics)
        and (not desired_license or desired_license == current_license)
    )
    if unchanged:
        return None

    patch: dict[str, Any] = {
        "description": desired_description,
        "site": desired_site,
        "topics": desired_topics,
    }
    if desired_license:
        patch["license"] = desired_license
    return patch


def sanitize_cnb_verify_url(verify_url: str) -> str:
    raw = verify_url.strip()
    if raw.startswith("/"):
        parsed = urllib.parse.urlsplit(f"{CNB_API_BASE}{raw}")
    else:
        parsed = urllib.parse.urlsplit(raw)

    if parsed.scheme != "https" or parsed.hostname != CNB_API_HOST:
        raise SyncError("CNB 附件确认地址不在 api.cnb.cool 域名下")
    if (
        not parsed.path.startswith("/")
        or ".." in parsed.path.split("/")
        or not SAFE_PATH_SEGMENT_PATTERN.fullmatch(parsed.path)
    ):
        raise SyncError("CNB 附件确认路径格式无效")

    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    if not any(key == "ttl" for key, _ in query_pairs):
        query_pairs.append(("ttl", "0"))
    encoded_query = urllib.parse.urlencode(query_pairs)
    return f"{CNB_API_BASE}{parsed.path}?{encoded_query}"


def _format_http_error(method: str, url: str, error: urllib.error.HTTPError) -> str:
    parsed = urllib.parse.urlsplit(url)
    safe_target = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    detail = ""
    try:
        detail = error.read().decode("utf-8", errors="replace").strip()[:300]
    except OSError:
        detail = ""
    suffix = f"：{detail}" if detail else ""
    return f"{method} {safe_target} 返回 HTTP {error.code}{suffix}"


def _json_request(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
    *,
    allow_not_found: bool = False,
) -> Any:
    body_bytes: bytes | None = None
    request_headers = dict(headers)
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json"

    request = urllib.request.Request(
        url,
        data=body_bytes,
        headers=request_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        if allow_not_found and error.code == 404:
            return None
        raise SyncError(_format_http_error(method, url, error)) from error
    except OSError as error:
        parsed = urllib.parse.urlsplit(url)
        raise SyncError(
            f"{method} {parsed.scheme}://{parsed.netloc}{parsed.path} 请求失败：{error}"
        ) from error

    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SyncError(f"{method} {url} 返回了无法解析的 JSON 响应") from error


class GitHubClient:
    """Minimal GitHub REST API client using Python standard library."""

    def __init__(self, token: str | None = None) -> None:
        self._token = (token or "").strip()
        self._asset_opener = urllib.request.build_opener(_SafeAssetRedirectHandler())

    def _headers(self, accept: str = "application/vnd.github+json") -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def get_repo(self, repo: str) -> dict[str, Any]:
        data = _json_request("GET", f"{GITHUB_API_BASE}/repos/{repo}", self._headers())
        if not isinstance(data, dict):
            raise SyncError("读取 GitHub 仓库信息失败：响应格式异常")
        return data

    def get_latest_release_tag(self, repo: str) -> str | None:
        data = _json_request(
            "GET",
            f"{GITHUB_API_BASE}/repos/{repo}/releases/latest",
            self._headers(),
            allow_not_found=True,
        )
        if not isinstance(data, dict):
            return None
        tag = str(data.get("tag_name") or "").strip()
        return tag or None

    def list_published_releases(self, repo: str) -> list[dict[str, Any]]:
        releases: list[dict[str, Any]] = []
        page = 1
        while True:
            url = f"{GITHUB_API_BASE}/repos/{repo}/releases?per_page={PER_PAGE}&page={page}"
            batch = _json_request("GET", url, self._headers())
            if not isinstance(batch, list):
                raise SyncError("读取 GitHub Release 列表失败：响应格式异常")
            for item in batch:
                if not isinstance(item, dict):
                    continue
                if item.get("draft"):
                    continue
                if not str(item.get("tag_name") or "").strip():
                    continue
                releases.append(item)
            if len(batch) < PER_PAGE:
                break
            page += 1
        return releases

    def download_asset(self, repo: str, asset_id: int | str, destination: Path) -> int:
        encoded_id = urllib.parse.quote(str(asset_id), safe="")
        url = f"{GITHUB_API_BASE}/repos/{repo}/releases/assets/{encoded_id}"
        request = urllib.request.Request(
            url,
            headers=self._headers(accept="application/octet-stream"),
            method="GET",
        )
        total_bytes = 0
        try:
            with (
                self._asset_opener.open(
                    request, timeout=HTTP_TIMEOUT_SECONDS
                ) as response,
                destination.open("wb") as handle,
            ):
                while True:
                    chunk = response.read(STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    handle.write(chunk)
                    total_bytes += len(chunk)
        except urllib.error.HTTPError as error:
            raise SyncError(_format_http_error("GET", url, error)) from error
        except OSError as error:
            raise SyncError(
                f"下载 GitHub Release 附件 {asset_id} 失败：{error}"
            ) from error
        return total_bytes


class CnbClient:
    """Minimal CNB Open API client using Python standard library."""

    def __init__(self, token: str) -> None:
        cleaned = token.strip()
        if not cleaned:
            raise SyncError("缺少 CNB_TOKEN 环境变量")
        self._token = cleaned

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": USER_AGENT,
        }

    def get_repo(self, repo: str) -> dict[str, Any]:
        data = _json_request("GET", f"{CNB_API_BASE}/{repo}", self._headers())
        if not isinstance(data, dict):
            raise SyncError("读取 CNB 仓库信息失败：响应格式异常")
        return data

    def update_repo(self, repo: str, patch: dict[str, Any]) -> None:
        _json_request("PATCH", f"{CNB_API_BASE}/{repo}", self._headers(), payload=patch)

    def list_releases(self, repo: str) -> list[dict[str, Any]]:
        releases: list[dict[str, Any]] = []
        page = 1
        while True:
            url = f"{CNB_API_BASE}/{repo}/-/releases?page={page}&page_size={PER_PAGE}"
            batch = _json_request("GET", url, self._headers())
            if not isinstance(batch, list):
                raise SyncError("读取 CNB Release 列表失败：响应格式异常")
            for item in batch:
                if isinstance(item, dict):
                    releases.append(item)
            if len(batch) < PER_PAGE:
                break
            page += 1
        return releases

    def create_release(self, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = _json_request(
            "POST",
            f"{CNB_API_BASE}/{repo}/-/releases",
            self._headers(),
            payload=payload,
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise SyncError("创建 CNB Release 失败：响应缺少版本 ID")
        return data

    def update_release(
        self,
        repo: str,
        release_id: str,
        payload: dict[str, Any],
    ) -> None:
        encoded_id = urllib.parse.quote(release_id, safe="")
        _json_request(
            "PATCH",
            f"{CNB_API_BASE}/{repo}/-/releases/{encoded_id}",
            self._headers(),
            payload=payload,
        )

    def delete_release(self, repo: str, release_id: str) -> None:
        encoded_id = urllib.parse.quote(release_id, safe="")
        _json_request(
            "DELETE",
            f"{CNB_API_BASE}/{repo}/-/releases/{encoded_id}",
            self._headers(),
        )

    def request_asset_upload_url(
        self,
        repo: str,
        release_id: str,
        asset_name: str,
        size: int,
    ) -> tuple[str, str]:
        encoded_id = urllib.parse.quote(release_id, safe="")
        data = _json_request(
            "POST",
            f"{CNB_API_BASE}/{repo}/-/releases/{encoded_id}/asset-upload-url",
            self._headers(),
            payload={
                "asset_name": asset_name,
                "overwrite": True,
                "size": size,
                "ttl": 0,
            },
        )
        if not isinstance(data, dict):
            raise SyncError(f"获取附件 {asset_name} 上传地址失败：响应格式异常")
        upload_url = str(data.get("upload_url") or "").strip()
        verify_url = str(data.get("verify_url") or "").strip()
        if not upload_url or not verify_url:
            raise SyncError(
                f"获取附件 {asset_name} 上传地址失败：缺少 upload_url 或 verify_url"
            )
        return upload_url, verify_url

    def upload_asset_file(self, upload_url: str, file_path: Path, size: int) -> None:
        parsed = urllib.parse.urlsplit(upload_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise SyncError("CNB 附件预签名上传地址无效")

        with file_path.open("rb") as handle:
            request = urllib.request.Request(
                upload_url,
                data=handle,
                headers={
                    "Content-Length": str(size),
                    "Content-Type": "application/octet-stream",
                    "User-Agent": USER_AGENT,
                },
                method="PUT",
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=HTTP_TIMEOUT_SECONDS
                ) as response:
                    response.read()
            except urllib.error.HTTPError as error:
                raise SyncError(_format_http_error("PUT", upload_url, error)) from error
            except OSError as error:
                raise SyncError(f"上传附件到 CNB 对象存储失败：{error}") from error

    def confirm_asset_upload(self, verify_url: str) -> None:
        safe_url = sanitize_cnb_verify_url(verify_url)
        _json_request("POST", safe_url, self._headers())

    def delete_release_asset(self, repo: str, release_id: str, asset_id: str) -> None:
        encoded_release = urllib.parse.quote(release_id, safe="")
        encoded_asset = urllib.parse.quote(asset_id, safe="")
        _json_request(
            "DELETE",
            f"{CNB_API_BASE}/{repo}/-/releases/{encoded_release}/assets/{encoded_asset}",
            self._headers(),
        )


def _asset_needs_upload(
    github_asset: dict[str, Any],
    cnb_asset: dict[str, Any] | None,
) -> bool:
    if cnb_asset is None:
        return True
    if int(cnb_asset.get("size") or -1) != int(github_asset.get("size") or -2):
        return True
    gh_updated = parse_iso_timestamp(github_asset.get("updated_at"))
    cnb_updated = parse_iso_timestamp(cnb_asset.get("updated_at"))
    if gh_updated and cnb_updated and gh_updated > cnb_updated:
        return True
    return False


def sync_repo_metadata(
    github: GitHubClient,
    cnb: CnbClient,
    github_repo: str,
    cnb_repo: str,
    *,
    dry_run: bool = False,
) -> bool:
    gh_info = github.get_repo(github_repo)
    cnb_info = cnb.get_repo(cnb_repo)
    patch = build_repo_patch(gh_info, cnb_info)
    if patch is None:
        print("仓库元信息已同步，无需更新")
        return False

    if dry_run:
        print(
            f"[dry-run] 将更新 CNB 仓库元信息：{json.dumps(patch, ensure_ascii=False)}"
        )
        return True

    cnb.update_repo(cnb_repo, patch)
    print(f"已更新 CNB 仓库元信息：{json.dumps(patch, ensure_ascii=False)}")
    return True


def _sync_release_assets(
    github: GitHubClient,
    cnb: CnbClient,
    github_repo: str,
    cnb_repo: str,
    tag_name: str,
    cnb_release_id: str,
    github_assets: list[dict[str, Any]],
    cnb_assets: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> tuple[int, int]:
    cnb_by_name = {
        str(asset["name"]): asset
        for asset in cnb_assets
        if isinstance(asset, dict) and asset.get("name")
    }
    github_names: set[str] = set()
    uploaded = 0
    deleted = 0

    for gh_asset in github_assets:
        if not isinstance(gh_asset, dict):
            continue
        asset_name = str(gh_asset.get("name") or "").strip()
        asset_id = gh_asset.get("id")
        if not asset_name or asset_id is None:
            continue
        github_names.add(asset_name)
        if not _asset_needs_upload(gh_asset, cnb_by_name.get(asset_name)):
            continue

        if dry_run:
            print(f"[dry-run] 将上传 Release {tag_name} 附件：{asset_name}")
            uploaded += 1
            continue

        with tempfile.TemporaryDirectory(prefix="cnb-release-asset-") as tmp_dir:
            tmp_file = Path(tmp_dir) / "asset.bin"
            actual_size = github.download_asset(github_repo, asset_id, tmp_file)
            upload_url, verify_url = cnb.request_asset_upload_url(
                cnb_repo,
                cnb_release_id,
                asset_name,
                actual_size,
            )
            cnb.upload_asset_file(upload_url, tmp_file, actual_size)
            cnb.confirm_asset_upload(verify_url)
        print(f"已上传 Release {tag_name} 附件：{asset_name}（{actual_size} 字节）")
        uploaded += 1

    for asset_name, cnb_asset in cnb_by_name.items():
        if asset_name in github_names:
            continue
        cnb_asset_id = str(cnb_asset.get("id") or "").strip()
        if not cnb_asset_id:
            continue
        if dry_run:
            print(f"[dry-run] 将删除 CNB 多余附件：{tag_name}/{asset_name}")
            deleted += 1
            continue
        cnb.delete_release_asset(cnb_repo, cnb_release_id, cnb_asset_id)
        print(f"已删除 CNB 多余附件：{tag_name}/{asset_name}")
        deleted += 1

    return uploaded, deleted


def sync_releases(
    github: GitHubClient,
    cnb: CnbClient,
    github_repo: str,
    cnb_repo: str,
    *,
    dry_run: bool = False,
) -> dict[str, int]:
    gh_releases = github.list_published_releases(github_repo)
    latest_tag = github.get_latest_release_tag(github_repo) if gh_releases else None
    cnb_releases = cnb.list_releases(cnb_repo)

    cnb_by_tag: dict[str, dict[str, Any]] = {}
    for item in cnb_releases:
        tag = str(item.get("tag_name") or "").strip()
        if tag and tag not in cnb_by_tag:
            cnb_by_tag[tag] = item

    stats = {
        "created": 0,
        "updated": 0,
        "deleted": 0,
        "assets_uploaded": 0,
        "assets_deleted": 0,
    }
    github_tags: set[str] = set()

    # Create oldest releases first so CNB preserves chronological order.
    for gh_rel in reversed(gh_releases):
        tag_name = str(gh_rel["tag_name"]).strip()
        github_tags.add(tag_name)
        name = str(gh_rel.get("name") or tag_name)
        body = str(gh_rel.get("body") or "")
        prerelease = bool(gh_rel.get("prerelease", False))
        target_commitish = str(gh_rel.get("target_commitish") or "")
        is_latest = tag_name == latest_tag
        make_latest = "true" if is_latest else "false"

        existing = cnb_by_tag.get(tag_name)
        if existing is None:
            create_payload: dict[str, Any] = {
                "tag_name": tag_name,
                "name": name,
                "body": body,
                "draft": False,
                "prerelease": prerelease,
                "make_latest": make_latest,
            }
            if target_commitish:
                create_payload["target_commitish"] = target_commitish

            if dry_run:
                print(f"[dry-run] 将创建 CNB Release：{tag_name}")
                stats["created"] += 1
                gh_assets = gh_rel.get("assets") or []
                for gh_asset in gh_assets:
                    if isinstance(gh_asset, dict) and gh_asset.get("name"):
                        print(
                            f"[dry-run] 将上传 Release {tag_name} 附件：{gh_asset['name']}"
                        )
                        stats["assets_uploaded"] += 1
                continue

            created = cnb.create_release(cnb_repo, create_payload)
            print(f"已创建 CNB Release：{tag_name}")
            stats["created"] += 1
            cnb_release_id = str(created["id"])
            cnb_assets: list[dict[str, Any]] = []
        else:
            cnb_release_id = str(existing.get("id") or "").strip()
            cnb_assets = list(existing.get("assets") or [])
            cnb_is_latest = bool(existing.get("is_latest", False))
            needs_latest_change = (is_latest and not cnb_is_latest) or (
                latest_tag is None and cnb_is_latest
            )
            needs_update = (
                str(existing.get("name") or "") != name
                or str(existing.get("body") or "") != body
                or bool(existing.get("draft", False))
                or bool(existing.get("prerelease", False)) != prerelease
                or needs_latest_change
            )
            if needs_update:
                update_payload = {
                    "name": name,
                    "body": body,
                    "draft": False,
                    "prerelease": prerelease,
                    "make_latest": make_latest,
                }
                if dry_run:
                    print(f"[dry-run] 将更新 CNB Release：{tag_name}")
                else:
                    cnb.update_release(cnb_repo, cnb_release_id, update_payload)
                    print(f"已更新 CNB Release：{tag_name}")
                stats["updated"] += 1

        uploaded, deleted = _sync_release_assets(
            github,
            cnb,
            github_repo,
            cnb_repo,
            tag_name,
            cnb_release_id,
            list(gh_rel.get("assets") or []),
            cnb_assets,
            dry_run=dry_run,
        )
        stats["assets_uploaded"] += uploaded
        stats["assets_deleted"] += deleted

    for cnb_rel in cnb_releases:
        tag_name = str(cnb_rel.get("tag_name") or "").strip()
        cnb_release_id = str(cnb_rel.get("id") or "").strip()
        if not cnb_release_id or tag_name in github_tags:
            continue
        if dry_run:
            print(f"[dry-run] 将删除 CNB 多余 Release：{tag_name or cnb_release_id}")
        else:
            cnb.delete_release(cnb_repo, cnb_release_id)
            print(f"已删除 CNB 多余 Release：{tag_name or cnb_release_id}")
        stats["deleted"] += 1

    if not any(stats.values()):
        print("Release 已同步，无需更新")
    return stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="通过 CNB Open API 同步 GitHub 仓库元信息与 Release 到 CNB。",
    )
    parser.add_argument(
        "--github-repo",
        default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPOSITORY),
        help="GitHub 仓库路径，格式为 owner/repo",
    )
    parser.add_argument(
        "--cnb-repo",
        default=os.environ.get("CNB_REPO", DEFAULT_REPOSITORY),
        help="CNB 仓库路径，格式为 group/repo",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只输出计划变更，不向 CNB 写入",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    github_repo = validate_repo_slug(args.github_repo, "GitHub 仓库路径")
    cnb_repo = validate_repo_slug(args.cnb_repo, "CNB 仓库路径")

    github_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    cnb_token = os.environ.get("CNB_TOKEN") or ""

    github = GitHubClient(token=github_token)
    cnb = CnbClient(token=cnb_token)

    sync_repo_metadata(github, cnb, github_repo, cnb_repo, dry_run=args.dry_run)
    sync_releases(github, cnb, github_repo, cnb_repo, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SyncError as error:
        raise SystemExit(f"CNB 同步失败：{error}") from None
