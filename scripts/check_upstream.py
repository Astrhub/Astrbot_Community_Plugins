"""Compare the upstream AstrBot plugin market specification with the recorded baseline."""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

UPSTREAM_REPOSITORY = "AstrBotDevs/AstrBot"
SPEC_INDEX_PATH = "docs/zh/dev/plugin-market/index.md"
SPEC_PAGE_PATH = "docs/zh/dev/plugin-market/{version}.md"
LOCAL_SPEC_CONSTANT = "ASTRBOT_MARKET_SPEC_VERSION"
SPEC_CONSTANT_PATTERN = re.compile(
    r'^ASTRBOT_MARKET_SPEC_VERSION = "([^"]+)"$', re.MULTILINE
)
VERSION_ROW_PATTERN = re.compile(
    r"^\|\s*\[(?P<version>\d{4}-\d{2}-\d{2})\]\(\./(?P<link>[\w.\-]+)\)"
    r"\s*\|\s*(?P<schema>`[^`]*`)\s*\|\s*(?P<status>[^|]+?)\s*\|\s*$",
    re.MULTILINE,
)
CURRENT_STATUS_MARKERS = ("当前", "Current")

CHANGED_EXIT_CODE = 3
REPO_ROOT = Path(__file__).resolve().parent.parent


def http_get_text(url: str) -> str:
    request = urllib.request.Request(
        url, headers={"User-Agent": "astrbot-market-upstream-watch"}
    )
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def http_get_text_or_empty(url: str) -> str:
    try:
        return http_get_text(url)
    except OSError:
        return ""


def fetch_default_branch() -> str:
    override = os.environ.get("UPSTREAM_BRANCH", "").strip()
    if override:
        return override
    try:
        payload = json.loads(
            http_get_text(f"https://api.github.com/repos/{UPSTREAM_REPOSITORY}")
        )
    except OSError:
        return "master"
    return str(payload.get("default_branch") or "master")


def raw_url(branch: str, path: str) -> str:
    return f"https://raw.githubusercontent.com/{UPSTREAM_REPOSITORY}/{branch}/{path}"


def sha256_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_spec_versions(index_text: str) -> list[dict[str, str]]:
    versions: list[dict[str, str]] = []
    for match in VERSION_ROW_PATTERN.finditer(index_text):
        versions.append(
            {
                "version": match.group("version"),
                "schema": match.group("schema").strip("`"),
                "status": match.group("status").strip(),
            }
        )
    return versions


def current_version(versions: list[dict[str, str]]) -> str:
    for item in versions:
        if any(marker in item["status"] for marker in CURRENT_STATUS_MARKERS):
            return item["version"]
    return versions[0]["version"] if versions else ""


def load_baseline(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def local_spec_version() -> str:
    source = (REPO_ROOT / "apps/api/app/main.py").read_text(encoding="utf-8")
    match = SPEC_CONSTANT_PATTERN.search(source)
    if not match:
        raise SystemExit(f"apps/api/app/main.py 中找不到 {LOCAL_SPEC_CONSTANT}")
    return match.group(1)


def collect_upstream(branch: str) -> dict[str, Any]:
    index_text = http_get_text(raw_url(branch, SPEC_INDEX_PATH))
    versions = parse_spec_versions(index_text)
    version = current_version(versions)
    page_text = (
        http_get_text_or_empty(raw_url(branch, SPEC_PAGE_PATH.format(version=version)))
        if version
        else ""
    )
    return {
        "branch": branch,
        "market_spec_version": version,
        "spec_index_sha256": sha256_of(index_text),
        "spec_page_sha256": sha256_of(page_text) if page_text else "",
        "versions": versions,
        "spec_page_available": bool(page_text),
    }


def changed_fields(baseline: dict[str, Any], upstream: dict[str, Any]) -> list[str]:
    changes: list[str] = []
    if baseline.get("market_spec_version") != upstream["market_spec_version"]:
        changes.append("规范版本")
    if baseline.get("spec_index_sha256") != upstream["spec_index_sha256"]:
        changes.append("规范列表")
    if baseline.get("spec_page_sha256") != upstream["spec_page_sha256"]:
        changes.append("规范正文")
    return changes


def render_report(
    baseline: dict[str, Any], upstream: dict[str, Any], changes: list[str]
) -> tuple[str, str]:
    listing = "、".join(
        f"{item['version']}（{item['status']}）" for item in upstream["versions"]
    )
    digest = sha256_of(
        f"{upstream['market_spec_version']}:{upstream['spec_index_sha256']}:"
        f"{upstream['spec_page_sha256']}"
    )[:12]
    title = f"上游插件市场规范更新：{upstream['market_spec_version']}（spec {digest}）"
    rows = [
        ("规范版本", baseline.get("market_spec_version", "")),
        ("规范列表哈希", str(baseline.get("spec_index_sha256", ""))[:12]),
        ("规范正文哈希", str(baseline.get("spec_page_sha256", ""))[:12]),
    ]
    current_values = [
        upstream["market_spec_version"],
        upstream["spec_index_sha256"][:12],
        upstream["spec_page_sha256"][:12] or "（正文暂不可取）",
    ]
    lines = [
        "## 上游插件市场规范变化",
        "",
        f"变化项：{'、'.join(changes)}",
        "",
        "| 项 | 基线 | 上游 |",
        "| --- | --- | --- |",
    ]
    lines.extend(
        f"| {name} | {before} | {after} |"
        for (name, before), after in zip(rows, current_values, strict=True)
    )
    lines.extend(
        [
            "",
            f"上游已发布版本：{listing or '（未解析到）'}",
            "",
            f"上游分支：`{upstream['branch']}`；规范列表："
            f"https://github.com/{UPSTREAM_REPOSITORY}/blob/{upstream['branch']}/{SPEC_INDEX_PATH}",
            "",
            "处理建议：确认差异后同步 `ASTRBOT_MARKET_SPEC_VERSION`、`/plugins.json` 输出与 `docs/`，"
            "再执行 `python scripts/check_upstream.py --update-baseline` 刷新基线。",
        ]
    )
    return title, "\n".join(lines)


def write_baseline(path: Path, upstream: dict[str, Any]) -> None:
    payload = {
        "market_spec_version": upstream["market_spec_version"],
        "spec_index_sha256": upstream["spec_index_sha256"],
        "spec_page_sha256": upstream["spec_page_sha256"],
        "recorded_at": datetime.date.today().isoformat(),
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline",
        type=Path,
        default=REPO_ROOT / ".github/upstream-baseline.json",
    )
    parser.add_argument("--report", type=Path, help="写入 Markdown 报告")
    parser.add_argument("--title", type=Path, help="写入报告标题")
    parser.add_argument(
        "--check-local",
        action="store_true",
        help="只校验本地规范常量与基线的关系，不访问网络",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="用上游当前状态覆盖基线文件",
    )
    args = parser.parse_args(argv)

    baseline = load_baseline(args.baseline)

    if args.check_local:
        version = local_spec_version()
        recorded = str(baseline.get("market_spec_version") or "")
        if version > recorded:
            print(
                f"{LOCAL_SPEC_CONSTANT} 为 {version}，基线仍为 {recorded}；"
                "升级规范时请同步刷新 .github/upstream-baseline.json"
            )
            return 1
        if version < recorded:
            print(
                f"本仓库实现 {version}，基线已记录上游 {recorded}；"
                "同步新规范后刷新代码与基线"
            )
            return 0
        print(f"{LOCAL_SPEC_CONSTANT} 与基线一致：{version}")
        return 0

    upstream = collect_upstream(fetch_default_branch())

    if args.update_baseline:
        write_baseline(args.baseline, upstream)
        print(f"已刷新基线：{upstream['market_spec_version']}")
        return 0

    changes = changed_fields(baseline, upstream)
    if not changes:
        print(f"上游规范未变化：{upstream['market_spec_version']}")
        return 0

    title, report = render_report(baseline, upstream, changes)
    if args.report:
        args.report.write_text(report + "\n", encoding="utf-8")
    if args.title:
        args.title.write_text(title, encoding="utf-8")
    print(report)
    return CHANGED_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
