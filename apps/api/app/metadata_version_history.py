"""Resolve the commit timestamp when a plugin's metadata version last changed."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any

import yaml

MAX_VERSION_HISTORY_COMMITS = 15
MAX_METADATA_HISTORY_BYTES = 1024 * 1024
METADATA_HISTORY_FILENAMES = ("metadata.yaml", "metadata.yml")
COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


class FileAtCommitStatus(str, Enum):
    FOUND = "found"
    NOT_FOUND = "not_found"
    TRANSIENT_ERROR = "transient_error"


@dataclass(frozen=True, slots=True)
class FileAtCommitResult:
    status: FileAtCommitStatus
    text: str = ""


@dataclass(frozen=True, slots=True)
class MetadataCommit:
    sha: str
    committed_at: str


@dataclass(frozen=True, slots=True)
class VersionTimestampLookup:
    timestamp: str = ""
    definitive: bool = False


def normalize_commit_timestamp(value: Any) -> str:
    """Convert an ISO 8601 timestamp or datetime into a normalized UTC Z string."""
    if isinstance(value, datetime):
        parsed = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        return parsed.isoformat().replace("+00:00", "Z")
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def should_resolve_version_timestamp(
    current_version: str,
    *,
    previous_version: str = "",
    calibrated_version: str = "",
    force: bool = False,
) -> bool:
    """Return True when the plugin's version commit time needs to be resolved."""
    version = str(current_version or "").strip()
    if not version:
        return False
    if force:
        return True
    return version != str(previous_version or "").strip() or (
        str(calibrated_version or "").strip() != version
    )


def extract_version_from_metadata_text(text: str) -> str:
    """Parse the top-level version value from metadata.yaml / metadata.yml content."""
    if not text or len(text.encode("utf-8", errors="ignore")) > MAX_METADATA_HISTORY_BYTES:
        return ""
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        return ""
    if not isinstance(loaded, dict):
        return ""
    raw = loaded.get("version")
    if isinstance(raw, (bool, list, dict)) or raw is None:
        return ""
    return str(raw).strip()


def _extract_commit_timestamp(entry: Mapping[str, Any], flat_date_keys: tuple[str, ...]) -> str:
    commit = entry.get("commit")
    if isinstance(commit, Mapping):
        for role in ("committer", "author"):
            actor = commit.get(role)
            if isinstance(actor, Mapping):
                normalized = normalize_commit_timestamp(actor.get("date"))
                if normalized:
                    return normalized
    for key in flat_date_keys:
        normalized = normalize_commit_timestamp(entry.get(key))
        if normalized:
            return normalized
    return ""


def parse_git_commit_entries(
    payload: Any,
    *,
    sha_key: str = "sha",
    flat_date_keys: tuple[str, ...] = (),
    limit: int = MAX_VERSION_HISTORY_COMMITS,
) -> list[MetadataCommit]:
    """Extract normalized (sha, committed_at) records from a provider commit list."""
    if not isinstance(payload, list):
        return []
    commits: list[MetadataCommit] = []
    seen_shas: set[str] = set()
    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        sha = str(entry.get(sha_key) or "").strip()
        if not sha or not COMMIT_SHA_RE.fullmatch(sha) or sha in seen_shas:
            continue
        committed_at = _extract_commit_timestamp(entry, flat_date_keys)
        if not committed_at:
            continue
        seen_shas.add(sha)
        commits.append(MetadataCommit(sha=sha, committed_at=committed_at))
        if len(commits) >= limit:
            break
    return commits


async def resolve_version_change_timestamp(
    current_version: str,
    commits: Sequence[MetadataCommit],
    fetch_file_at_commit: Callable[[str], Awaitable[FileAtCommitResult]],
) -> VersionTimestampLookup:
    """Walk metadata commits newest-first to find when current_version was introduced."""
    target = str(current_version or "").strip()
    if not target:
        return VersionTimestampLookup(timestamp="", definitive=False)
    if not commits:
        return VersionTimestampLookup(timestamp="", definitive=True)
    if len(commits) == 1:
        return VersionTimestampLookup(timestamp=commits[0].committed_at, definitive=True)

    candidate_ts = commits[0].committed_at
    for commit in commits[1:]:
        result = await fetch_file_at_commit(commit.sha)
        if result.status is FileAtCommitStatus.TRANSIENT_ERROR:
            return VersionTimestampLookup(timestamp=candidate_ts, definitive=False)
        if result.status is FileAtCommitStatus.NOT_FOUND:
            return VersionTimestampLookup(timestamp=candidate_ts, definitive=True)
        older_version = extract_version_from_metadata_text(result.text)
        if older_version != target:
            return VersionTimestampLookup(timestamp=candidate_ts, definitive=True)
        candidate_ts = commit.committed_at

    return VersionTimestampLookup(timestamp=candidate_ts, definitive=True)
