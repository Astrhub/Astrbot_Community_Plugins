from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import zipfile
from unittest.mock import AsyncMock

import httpx
import pytest
from packaging.version import Version

from app.artifacts.advisory import LocalDependencyAdvisoryProvider
from app.artifacts.archive import ArchivePrechecker
from app.artifacts.metadata_runtime import (
    INDEX_URL,
    MINIMUM_STAGE,
    SHADOW_STAGE,
    MetadataRuntimePolicy,
    ReleaseDirectory,
    ReleaseIndex,
    precheck_selection,
    select_runtime,
)
from app.artifacts.orchestration import ReviewOrchestrator, StageToolSnapshot
from app.artifacts.policy import parse_review_policy, review_policy_sha256
from app.artifacts.repository import InMemoryArtifactRepository
from app.artifacts.routing_evaluator import RouteKind, RoutingEvaluator
from app.artifacts.runner_contract import build_runtime_dispatch_result, runtime_result_object_key
from app.artifacts.runtime_dispatch import RuntimeDispatchController
from app.artifacts.stages import DependencyStage, RuntimeDispatchStage, StageContext
from app.artifacts.stages.precheck import PrecheckStage
from app.artifacts.storage import LocalArtifactStorage
from app.config import load_settings
from app.runtime_runner.queue import RunnerTerminalStatus, RuntimeRunnerQueue
from test_artifact_pipeline import byte_stream, plugin_zip
from test_dependency_stages import advisory_snapshot, build_result, policy_payload

DIGEST = "sha256:" + "d" * 64
CONFIG = MetadataRuntimePolicy(mode="minimum", astrbot="4.30.3", python="3.12")
INDEX = ReleaseIndex(
    tuple(map(Version, ["4.10.0", "4.16.0", "4.16.2", "4.26.6", "4.30.3"])), "123", "c" * 64
)


@pytest.mark.parametrize(
    ("constraint", "version", "reason", "error"),
    [
        (">=4.10", "4.10.0", "minimum", ""),
        (">4.10,!=4.16.0,<5", "4.16.2", "minimum", ""),
        ("~=4.16.1", "4.16.2", "minimum", ""),
        ("==4.16.*", "4.16.0", "minimum", ""),
        ("==4.26.6", "4.26.6", "minimum", ""),
        ("<5,!=4.10.0", "4.30.3", "baseline", ""),
        ([">=4.16"], "4.30.3", "baseline", ""),
        (4.16, "4.30.3", "baseline", ""),
        (False, "4.30.3", "baseline", ""),
        (None, "4.30.3", "baseline", ""),
        ({"min": "4.16"}, "4.30.3", "baseline", ""),
        ("!=4.30.*", "", "baseline", "baseline_unavailable"),
        (">=8", "", "minimum", "no_matching_release"),
        ("4.16.0", "", "", "invalid_astrbot_specifier"),
        ("https://example.invalid", "", "", "invalid_astrbot_specifier"),
    ],
)
def test_published_minimum_or_satisfying_baseline(constraint, version, reason, error):
    snapshot = select_runtime(CONFIG, {"astrbot_version": constraint}, DIGEST, INDEX)
    assert (snapshot["astrbot"], snapshot["reason"], snapshot["error"]) == (version, reason, error)
    assert snapshot["constraint"] == constraint
    if not isinstance(constraint, str):
        assert snapshot["diagnostic"] == "non_string_ignored"
    if version == "4.26.6":
        assert snapshot["target"]["astrbot_commit"] == "5d10e0d428b41308cc63215db00359c61ee17195"


def test_unavailable_lowest_is_not_replaced_by_a_supported_release():
    index = ReleaseIndex((Version("4.0.post1"), Version("4.16.0")), "1", "a" * 64)
    selected = select_runtime(CONFIG, {"astrbot_version": ">=4"}, "unavailable", index)
    assert selected["astrbot"] == "4.0.post1" and selected["error"] == "unsupported_runtime_target"
    assert (
        select_runtime(CONFIG, {"astrbot_version": ">=4"}, DIGEST, index)["target"][
            "astrbot_version"
        ]
        == "4.0.post1"
    )
    assert select_runtime(CONFIG, {}, DIGEST, None)["error"] == "pypi_directory_unavailable"
    assert select_runtime(CONFIG, {}, DIGEST, INDEX)["reason"] == "baseline"


def test_pypi_directory_coalesces_requests_and_filters_files(monkeypatch):
    requests = []

    def reply(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "name": "astrbot",
                "files": [
                    {"filename": "astrbot-4.15.0.tar.gz", "yanked": ""},
                    {"filename": "astrbot-4.16.0rc1.tar.gz"},
                    {"filename": "astrbot-4.16.0.tar.gz", "yanked": True},
                    {"filename": "astrbot-4.16.0-py3-none-any.whl", "yanked": False},
                ],
            },
            headers={"X-PyPI-Last-Serial": "91"},
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reply), **kw)
    )

    async def scenario():
        directory = ReleaseDirectory()
        return await asyncio.gather(*(directory.get() for _ in range(10)))

    indices = asyncio.run(scenario())
    assert len(requests) == 1 and str(requests[0].url) == INDEX_URL
    assert requests[0].headers["Accept"] == "application/vnd.pypi.simple.v1+json"
    assert all(index.versions == (Version("4.16.0"),) and index.serial == "91" for index in indices)


@pytest.mark.parametrize(
    ("mode", "plugin_changed"), [("shadow", False), ("minimum", False), ("minimum", True)]
)
def test_zip_snapshot_drives_dispatch_dependency_and_route(tmp_path, mode, plugin_changed):
    async def scenario():
        repo = InMemoryArtifactRepository()
        storage = LocalArtifactStorage(tmp_path, "https://cdn.example.test")
        policy_data = policy_payload(targets=[{"astrbot": "4.16.0", "python": "3.12"}])
        policy_data["routing"].update(auto_approve=True, degraded_action="fail_closed")
        policy_data["metadata_runtime"] = {**CONFIG.model_dump(), "mode": mode}
        policy = await repo.create_review_policy(
            {
                "version": "minimum-v1",
                "status": "active",
                "schema_version": "1",
                "policy": policy_data,
                "policy_sha256": review_policy_sha256(policy_data),
            }
        )
        archive = io.BytesIO()
        with (
            zipfile.ZipFile(io.BytesIO(plugin_zip(version="v1.2.3"))) as src,
            zipfile.ZipFile(archive, "w") as dest,
        ):
            for name in src.namelist():
                content = src.read(name)
                if name == "metadata.yaml":
                    content += b'astrbot_version: ">=4.16.0"\n'
                dest.writestr(name, content)
        data = archive.getvalue()
        stored = await storage.put_quarantine(
            byte_stream(data), "artifacts/artifact_01/source.zip", len(data)
        )
        artifact = await repo.create_artifact(
            {
                "id": "artifact_01",
                "plugin_id": "astrbot_plugin_demo",
                "source_type": "upload",
                "source_repo": "https://github.com/alice/astrbot_plugin_demo",
                "version": "v1.2.3",
                "repo_version": "v1.2.3",
                "size_bytes": len(data),
                "quarantine_key": stored.key,
                "archive_sha256": hashlib.sha256(data).hexdigest(),
                "policy_version_id": policy["id"],
            }
        )

        def ctx(job):
            return StageContext.create(
                job=job,
                artifact=artifact,
                policy=policy,
                repository=repo,
                storage=storage,
                tools={"prechecker": ArchivePrechecker(load_settings({}).artifacts)},
                logger=logging.getLogger(__name__),
            )

        precheck = PrecheckStage(advanced_review_enabled=True, image_digest=DIGEST)
        precheck.directory.get = AsyncMock(return_value=INDEX)
        pre = await precheck.execute(ctx({"id": "pre", "type": "precheck", "attempts": 1}))
        assert pre.kind.value == "completed"
        artifact = await repo.get_artifact(artifact["id"])
        runs = await repo.list_review_runs(artifact["id"])
        snapshot = precheck_selection(runs, policy["id"])
        assert snapshot["constraint"] == ">=4.16.0" and snapshot["index_sha256"] == INDEX.sha256
        assert runs[0]["raw_result"]["pypi_stable_releases"] == [str(v) for v in INDEX.versions]
        prekey = next(r["idempotency_key"] for r in runs if r["type"] == "precheck")
        retries = await asyncio.gather(
            *(
                repo.create_review_run(
                    {
                        "artifact_id": artifact["id"],
                        "type": "precheck",
                        "policy_version_id": policy["id"],
                        "idempotency_key": prekey,
                        "raw_result": {"runtime_selection": {"astrbot": "9.0.0"}},
                    }
                )
                for _ in range(2)
            )
        )
        assert all(r["raw_result"]["runtime_selection"] == snapshot for r in retries)
        await repo.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "static",
                "status": "succeeded",
                "policy_version_id": policy["id"],
                "coverage": {"outcome": "completed", "stage_name": "static"},
            }
        )
        controller = RuntimeDispatchController(repo, storage)
        # A worker restart after precheck may load a different current image digest.
        stage = RuntimeDispatchStage(controller, image_digest="sha256:" + "e" * 64)
        provider = LocalDependencyAdvisoryProvider(advisory_snapshot())
        dag = ReviewOrchestrator(
            repo,
            tool_snapshots={
                "runtime": StageToolSnapshot(stage.version),
                "dependency": StageToolSnapshot(provider.version),
            },
        )
        await dag.reconcile(artifact["id"])
        jobs = [
            j
            for j in await repo.list_artifact_jobs(artifact["id"])
            if j["type"] == "runtime_dispatch"
        ]
        dynamic_name = SHADOW_STAGE if mode == "shadow" else MINIMUM_STAGE
        assert {j["stage_name"] for j in jobs} == (
            {dynamic_name, "runtime:4.16.0:python-3.12"} if mode == "shadow" else {dynamic_name}
        )
        for j in jobs:
            assert (await stage.execute(ctx(j))).kind.value == "completed"
        queue = RuntimeRunnerQueue(repo, runner_id="test")
        shadow_work = None
        for work in await queue.claim(limit=len(jobs), lease_seconds=60):
            request = work.request
            if request.metadata_probe:
                assert request.target.model_dump(mode="json") == snapshot["target"]
            if mode == "shadow" and request.metadata_probe:
                # This optional result is still outstanding when dependency starts.
                shadow_work = work
                continue
            result, sbom = build_result(request, b"", work.attempt)
            document = result.model_dump(mode="json")
            if request.metadata_probe:
                document["install"]["plugin_packages"] = ["demo-lib"] if plugin_changed else []
                if plugin_changed:
                    document["install"]["core_after_sha256"] = "e" * 64
            result = build_runtime_dispatch_result(document)
            await storage.put_text_content(result.install.sbom_key, sbom)
            await storage.put_text_content(
                runtime_result_object_key(request, work.attempt, result.result_sha256),
                result.model_dump_json().encode(),
            )
            await queue.complete_result(work, result)
            await controller.collect(work.dispatch_id)
        await dag.reconcile(artifact["id"])
        depjob = next(
            j
            for j in await repo.list_artifact_jobs(artifact["id"])
            if j["type"] == "dependency_scan"
        )
        dep = await DependencyStage(provider, storage).execute(ctx(depjob))
        blocking = mode == "shadow" or plugin_changed
        assert dep.kind.value == ("blocked" if blocking else "completed")
        findings = await repo.list_findings(artifact["id"])
        assert findings and all(f["deterministic"] == blocking for f in findings)
        if shadow_work:
            await queue.complete_failure(
                shadow_work,
                status=RunnerTerminalStatus.FAILED,
                error_code="runtime_image_unavailable",
                error_message="Image unavailable",
            )
            await controller.collect(shadow_work.dispatch_id)
            assert findings == await repo.list_findings(artifact["id"])
            shadow_report = repo.runs[shadow_work.run_id]
            assert shadow_report["coverage"]["outcome"] == "degraded"
            assert shadow_report["raw_result"]["shadow_findings"]
            assert all(
                r["id"] != shadow_work.run_id for r in await repo.list_review_runs(artifact["id"])
            )
        evaluation = RoutingEvaluator().evaluate(
            artifact=artifact,
            policy=parse_review_policy(policy_data),
            runs=await repo.list_review_runs(artifact["id"], include_shadow=True),
            findings=findings,
        )
        assert evaluation.kind == (RouteKind.AUTO_REJECT if blocking else RouteKind.MANUAL_REVIEW)

    asyncio.run(scenario())


@pytest.mark.parametrize("independent", [False, True])
def test_fail_closed_accounts_for_causal_skips_without_suppressing_independent_risk(independent):
    from test_artifact_routing import _artifact, _runs

    data = policy_payload()
    data["metadata_runtime"] = CONFIG.model_dump()
    data["routing"].update(auto_approve=True, degraded_action="fail_closed")
    artifact = _artifact(repo_version="v1.0.0")
    policy_id = artifact["policy_version_id"]
    selection = select_runtime(CONFIG, {"astrbot_version": ">=4.10"}, DIGEST, INDEX)
    runs = [
        _runs()[0],
        {
            "id": "pre",
            "policy_version_id": policy_id,
            "status": "succeeded",
            "type": "precheck",
            "raw_result": {"runtime_selection": selection},
        },
        {
            "id": "rt",
            "type": "runtime",
            "policy_version_id": policy_id,
            "status": "failed",
            "astrbot_version": "4.10.0",
            "python_version": "3.12",
            "coverage": {"stage_name": MINIMUM_STAGE, "outcome": "degraded"},
        },
        {
            "id": "deps",
            "type": "dependency",
            "policy_version_id": policy_id,
            "status": "cancelled",
            "coverage": {
                "stage_name": "dependency",
                "outcome": "skipped",
                "synthetic": True,
                "upstream": {"runtime": "degraded"},
            },
        },
    ]
    findings = (
        [
            {
                "run_id": "run-static",
                "severity": "critical",
                "deterministic": True,
                "fingerprint": "independent",
            }
        ]
        if independent
        else []
    )
    result = RoutingEvaluator().evaluate(
        artifact=artifact, policy=parse_review_policy(data), runs=runs, findings=findings
    )
    assert result.kind == (RouteKind.AUTO_REJECT if independent else RouteKind.MANUAL_REVIEW)
    assert not result.complete


def test_runtime_without_snapshot_cannot_approve():
    from test_artifact_routing import _artifact, _runs

    data = policy_payload()
    data["required_stages"] = ["static", "runtime"]
    data["dependency"]["enabled"] = False
    data["routing"]["auto_approve"] = True
    data["metadata_runtime"] = CONFIG.model_dump()
    result = RoutingEvaluator().evaluate(
        artifact=_artifact(repo_version="v1.0.0"),
        policy=parse_review_policy(data),
        runs=_runs(),
        findings=[],
    )
    assert (
        result.kind == RouteKind.MANUAL_REVIEW and MINIMUM_STAGE in result.coverage["missing_units"]
    )
