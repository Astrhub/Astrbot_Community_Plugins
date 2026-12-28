"""Resolve a ZIP's AstrBot target against the official PyPI project index."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import parse_sdist_filename, parse_wheel_filename
from packaging.version import Version

from .policy import MetadataRuntimePolicy, ReviewPolicyV1
from .runner_contract import ASTRBOT_4266_SOURCE_COMMIT, RuntimeTarget

INDEX_URL = "https://pypi.org/simple/astrbot/"
INDEX_FAILURE_TTL = 30
SHADOW_STAGE = "runtime:shadow"
MINIMUM_STAGE = "runtime:minimum"
SHADOW_TOOL = "runtime-shadow"


def is_shadow_collect(job: Mapping[str, Any]) -> bool:
    return job.get("type") == "runtime_collect" and job.get("stage_name") == SHADOW_STAGE


@dataclass(frozen=True)
class ReleaseIndex:
    versions: tuple[Version, ...]
    serial: str
    sha256: str

    @classmethod
    def parse(cls, content: bytes, serial: str) -> ReleaseIndex:
        document = json.loads(content)
        if (
            not isinstance(document, dict)
            or str(document.get("name", "")).casefold() != "astrbot"
            or not isinstance(document.get("files"), list)
        ):
            raise ValueError("invalid AstrBot index")
        if not all(isinstance(item, dict) for item in document["files"]):
            raise ValueError("invalid AstrBot index file")
        versions = set()
        for file in document["files"]:
            # An empty yank reason still marks the distribution as yanked.
            if file.get("yanked", False) is not False:
                continue
            filename = file["filename"]
            if not isinstance(filename, str):
                raise ValueError("invalid AstrBot distribution name")
            if filename.endswith(".whl"):
                name, version, *_ = parse_wheel_filename(filename)
            elif filename.endswith((".tar.gz", ".zip")):
                name, version = parse_sdist_filename(filename)
            else:
                continue
            if name == "astrbot" and not version.is_prerelease and version.local is None:
                versions.add(version)
        return cls(tuple(sorted(versions)), serial, hashlib.sha256(content).hexdigest())


class ReleaseDirectory:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._expires = 0.0
        self._index: ReleaseIndex | None = None

    async def get(self) -> ReleaseIndex | None:
        async with self._lock:
            if time.monotonic() < self._expires:
                return self._index
            try:
                async with asyncio.timeout(8), httpx.AsyncClient(trust_env=False) as client:
                    async with client.stream(
                        "GET",
                        INDEX_URL,
                        headers={
                            "Accept": "application/vnd.pypi.simple.v1+json",
                        },
                    ) as response:
                        response.raise_for_status()
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > 8 * 1024 * 1024:
                                raise ValueError("AstrBot index exceeds limit")
                        self._index = ReleaseIndex.parse(
                            bytes(body), response.headers.get("X-PyPI-Last-Serial", "")
                        )
            except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
                self._index = None
            self._expires = time.monotonic() + (
                900 if self._index is not None else INDEX_FAILURE_TTL
            )
            return self._index


def select_runtime(
    config: MetadataRuntimePolicy,
    metadata: Mapping[str, Any],
    digest: str,
    index: ReleaseIndex | None,
) -> dict[str, Any]:
    raw = metadata.get("astrbot_version")
    spec = raw.strip() if isinstance(raw, str) else ""
    try:
        json.dumps(raw, allow_nan=False)
        constraint = raw
    except (TypeError, ValueError):
        constraint = {"yaml": yaml.safe_dump(raw)}
    snapshot = {
        "mode": config.mode,
        "constraint": constraint,
        "declared": "astrbot_version" in metadata,
        "diagnostic": "non_string_ignored"
        if "astrbot_version" in metadata and not isinstance(raw, str)
        else "",
        "source": INDEX_URL,
        "serial": index.serial if index else "",
        "index_sha256": index.sha256 if index else "",
        "baseline": config.astrbot,
        "python": config.python,
        "image_digest": digest,
        "astrbot": "",
        "reason": "",
        "error": "",
    }
    try:
        requirement = SpecifierSet(spec)
    except InvalidSpecifier:
        return {**snapshot, "error": "invalid_astrbot_specifier"}
    minimum = any(s.operator in {">", ">=", "==", "~=", "==="} for s in requirement)
    latest = "astrbot_version" not in metadata or isinstance(raw, str) and not spec
    snapshot["reason"] = "latest" if latest else "minimum" if minimum else "baseline"
    if index is None:
        return {**snapshot, "error": "pypi_directory_unavailable"}
    if latest:
        if not index.versions:
            return {**snapshot, "error": "no_stable_release"}
        candidates = iter((index.versions[-1],))
    else:
        candidates = (v for v in index.versions if minimum or v == Version(config.astrbot))
    selected = next((v for v in candidates if requirement.contains(v, prereleases=False)), None)
    if selected is None:
        return {**snapshot, "error": "no_matching_release" if minimum else "baseline_unavailable"}
    snapshot["astrbot"] = str(selected)
    try:
        target = RuntimeTarget(
            astrbot_version=str(selected),
            python_version=config.python,
            image_digest=digest,
            astrbot_commit=ASTRBOT_4266_SOURCE_COMMIT if str(selected) == "4.26.6" else "",
        )
    except ValueError:
        return {**snapshot, "error": "unsupported_runtime_target"}
    return {**snapshot, "target": target.model_dump(mode="json")}


def precheck_selection(runs: Sequence[Mapping[str, Any]], policy_id: str) -> Mapping[str, Any]:
    for run in runs:
        if (
            run.get("type") == "precheck"
            and run.get("status") == "succeeded"
            and run.get("policy_version_id") == policy_id
        ):
            selection = (run.get("raw_result") or {}).get("runtime_selection")
            if selection:
                return selection
    return {"error": "runtime_selection_missing"}


@dataclass(frozen=True)
class RuntimeUnit:
    name: str
    astrbot: str
    python: str
    digest: str = ""


def runtime_units(
    policy: ReviewPolicyV1, selection: Mapping[str, Any], *, shadow: bool = False
) -> tuple[RuntimeUnit, ...]:
    config = policy.metadata_runtime
    units = []
    if not config or config.mode == "shadow":
        units.extend(
            RuntimeUnit(f"runtime:{t.astrbot}:python-{t.python}", t.astrbot, t.python)
            for t in policy.runtime_targets
        )
    if config and (config.mode == "minimum" or shadow):
        units.append(
            RuntimeUnit(
                SHADOW_STAGE if config.mode == "shadow" else MINIMUM_STAGE,
                selection.get("astrbot", ""),
                selection.get("python", ""),
                selection.get("image_digest", ""),
            )
        )
    return tuple(units)
