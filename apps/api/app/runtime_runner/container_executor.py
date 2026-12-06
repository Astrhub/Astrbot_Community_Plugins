from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from ..artifacts.runner_contract import (
    CleanupResult,
    InstallResult,
    NetworkAttestation,
    SmokeResult,
    build_runtime_dispatch_result,
    runtime_sbom_object_key,
)
from ..artifacts.sbom import MAX_SBOM_BYTES, build_cyclonedx_sbom
from .execution import (
    RuntimeExecutionError,
    RuntimeExecutionOutput,
    RuntimeExecutionService,
    RuntimePrivateObject,
)
from .queue import RuntimeDispatchWorkItem


@dataclass(frozen=True, slots=True)
class PreparedRuntime:
    dispatch_id: str
    resource_id: str
    resolved_python_version: str


@dataclass(frozen=True, slots=True)
class InstallExecutionOutput:
    result: InstallResult
    sbom: bytes | None = None

    def __post_init__(self) -> None:
        if self.sbom is None:
            if self.result.sbom_sha256 is not None:
                raise ValueError("runtime_install_sbom_content_missing")
            return
        if self.result.sbom_sha256 is None:
            raise ValueError("runtime_install_sbom_sha256_missing")
        if hashlib.sha256(self.sbom).hexdigest() != self.result.sbom_sha256:
            raise ValueError("runtime_install_sbom_sha256_invalid")


@runtime_checkable
class ContainerExecutor(Protocol):
    async def prepare(self, work: RuntimeDispatchWorkItem) -> PreparedRuntime:
        """为本次任务准备容器运行环境，并返回资源标识和实际的 Python 版本。"""

    async def install(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> InstallExecutionOutput | InstallResult:
        """在准备好的环境中安装插件依赖，返回安装结果和可选的 SBOM。"""

    async def smoke(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> SmokeResult:
        """在准备好的环境中探测插件的生命周期并返回结果。"""

    async def attest(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> NetworkAttestation:
        """返回安装和冒烟测试阶段的网络隔离状态。"""

    async def cleanup(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> CleanupResult:
        """清理本次任务的容器资源，并报告移除数量和遗留资源。"""

    async def abort(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> None:
        """中止本次任务正在运行的容器。"""

    async def cleanup_orphans(self) -> int:
        """清理未被活动任务使用的遗留资源，并返回移除数量。"""

    async def close(self) -> None:
        """释放容器执行器持有的客户端资源。"""


class ContainerExecutionPipeline(RuntimeExecutionService):
    """把分阶段容器操作收敛为 runner 使用的单次执行接口。"""

    def __init__(self, executor: ContainerExecutor) -> None:
        self.executor = executor
        self._prepared: dict[str, PreparedRuntime] = {}

    async def execute(self, work: RuntimeDispatchWorkItem) -> RuntimeExecutionOutput:
        prepared = await self.executor.prepare(work)
        if prepared.dispatch_id != work.dispatch_id:
            raise RuntimeExecutionError(
                "runtime_prepare_identity_mismatch",
                "Prepared runtime does not match the claimed dispatch",
            )
        self._prepared[work.dispatch_id] = prepared
        try:
            install_output = await self.executor.install(prepared, work)
            if isinstance(install_output, InstallResult):
                install_output = InstallExecutionOutput(install_output)
            install = install_output.result
            private_objects: tuple[RuntimePrivateObject, ...] = ()
            if install_output.sbom is not None:
                assert install.sbom_sha256 is not None
                sbom_key = runtime_sbom_object_key(
                    work.request,
                    work.attempt,
                    install.sbom_sha256,
                )
                install = install.model_copy(update={"sbom_key": sbom_key})
                private_objects = (
                    RuntimePrivateObject(
                        key=sbom_key,
                        content=install_output.sbom,
                        sha256=install.sbom_sha256,
                        max_bytes=MAX_SBOM_BYTES,
                    ),
                )
            smoke = await self.executor.smoke(prepared, work)
            attestation = await self.executor.attest(prepared, work)
        except BaseException as phase_error:
            try:
                cleanup = await self.executor.cleanup(prepared, work)
            except BaseException as cleanup_error:
                raise RuntimeExecutionError(
                    "runtime_cleanup_failed",
                    "Runtime resources could not be confirmed as removed",
                ) from cleanup_error
            if cleanup.status.value != "passed":
                raise RuntimeExecutionError(
                    "runtime_cleanup_failed",
                    "Runtime resources could not be confirmed as removed",
                ) from phase_error
            self._prepared.pop(work.dispatch_id, None)
            raise
        try:
            cleanup = await self.executor.cleanup(prepared, work)
        except BaseException as exc:
            raise RuntimeExecutionError(
                "runtime_cleanup_failed",
                "Runtime resources could not be confirmed as removed",
            ) from exc
        if cleanup.status.value == "passed":
            self._prepared.pop(work.dispatch_id, None)
        result = build_runtime_dispatch_result(
            {
                "schema_version": work.request.schema_version,
                "dispatch_id": work.dispatch_id,
                "artifact_sha256": work.request.artifact_sha256,
                "target": {
                    **work.request.target.model_dump(mode="json"),
                    "resolved_python_version": prepared.resolved_python_version,
                },
                "install": install.model_dump(mode="json"),
                "smoke": smoke.model_dump(mode="json"),
                "network_attestation": attestation.model_dump(mode="json"),
                "cleanup": cleanup.model_dump(mode="json"),
            }
        )
        return RuntimeExecutionOutput(result=result, private_objects=private_objects)

    async def abort(self, work: RuntimeDispatchWorkItem) -> None:
        prepared = self._prepared.get(work.dispatch_id)
        if prepared is not None:
            await self.executor.abort(prepared, work)

    async def cleanup_dispatch(self, work: RuntimeDispatchWorkItem) -> None:
        prepared = self._prepared.get(work.dispatch_id)
        if prepared is None:
            return
        cleanup = await self.executor.cleanup(prepared, work)
        if cleanup.status.value == "passed":
            self._prepared.pop(work.dispatch_id, None)

    async def cleanup_orphans(self) -> int:
        return await self.executor.cleanup_orphans()

    async def close(self) -> None:
        await self.executor.close()


class FakeFailureMode(StrEnum):
    NONE = "none"
    DEPENDENCY_CONFLICT = "dependency_conflict"
    IMPORT_FAILURE = "import_failure"
    INITIALIZE_FAILURE = "initialize_failure"
    HANDLER_FAILURE = "handler_failure"
    TOOL_FAILURE = "tool_failure"
    TERMINATION_FAILURE = "termination_failure"
    TIMEOUT = "timeout"
    OOM = "oom"
    CRASH = "crash"
    CLEANUP_FAILURE = "cleanup_failure"


class DeterministicFakeContainerExecutor:
    """仅供 contract 和 worker 测试使用，不接生产构建器。"""

    def __init__(
        self,
        *,
        default_failure: FakeFailureMode = FakeFailureMode.NONE,
        failures: Mapping[str, FakeFailureMode] | None = None,
    ) -> None:
        self.default_failure = default_failure
        self.failures = dict(failures or {})
        self.resources: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.closed = False

    async def prepare(self, work: RuntimeDispatchWorkItem) -> PreparedRuntime:
        self._record("prepare", work)
        resource_id = f"fake-runtime-{work.dispatch_id}"
        self.resources.add(resource_id)
        python_version = work.request.target.python_version
        if python_version.count(".") == 1:
            python_version = f"{python_version}.0"
        return PreparedRuntime(work.dispatch_id, resource_id, python_version)

    async def install(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> InstallExecutionOutput:
        self._record("install", work)
        mode = self._mode(work)
        if mode == FakeFailureMode.TIMEOUT:
            raise TimeoutError
        if mode == FakeFailureMode.OOM:
            raise RuntimeExecutionError(
                "runtime_container_oom",
                "Runtime install container exceeded its memory limit",
            )
        snapshot = hashlib.sha256(
            f"{work.request.target.astrbot_version}:{prepared.resolved_python_version}".encode()
        ).hexdigest()
        if mode == FakeFailureMode.DEPENDENCY_CONFLICT:
            changed_snapshot = hashlib.sha256(f"{snapshot}:pydantic:1.10.22".encode()).hexdigest()
            result = InstallResult.model_validate(
                {
                    "status": "failed",
                    "duration_ms": 20,
                    "error_code": "dependency_conflict",
                    "message": "Plugin requirements conflict with AstrBot dependencies",
                    "astrbot_version": work.request.target.astrbot_version,
                    "requirements_sha256": "9" * 64,
                    "pip_check": {
                        "status": "failed",
                        "duration_ms": 1,
                        "error_code": "dependency_conflict",
                        "message": "AstrBot requires pydantic>=2.7",
                    },
                    "packages": [
                        {
                            "name": "astrbot",
                            "version": work.request.target.astrbot_version,
                            "source": "index",
                        },
                        {"name": "pydantic", "version": "1.10.22", "source": "index"},
                    ],
                    "conflicts": [
                        {
                            "package": "pydantic",
                            "installed_version": "1.10.22",
                            "requirement": ">=2.7",
                            "required_by": "AstrBot",
                        }
                    ],
                    "core_before_sha256": snapshot,
                    "core_after_sha256": changed_snapshot,
                }
            )
            return _fake_install_output(result)
        result = InstallResult.model_validate(
            {
                "status": "passed",
                "duration_ms": 20,
                "astrbot_version": work.request.target.astrbot_version,
                "requirements_sha256": "9" * 64,
                "pip_check": {"status": "passed", "duration_ms": 1},
                "packages": [
                    {
                        "name": "astrbot",
                        "version": work.request.target.astrbot_version,
                        "source": "index",
                    }
                ],
                "conflicts": [],
                "core_before_sha256": snapshot,
                "core_after_sha256": snapshot,
            }
        )
        return _fake_install_output(result)

    async def smoke(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> SmokeResult:
        self._record("smoke", work)
        mode = self._mode(work)
        if mode == FakeFailureMode.CRASH:
            raise RuntimeExecutionError(
                "runtime_container_crashed",
                "Runtime smoke container exited unexpectedly",
            )
        return _fake_smoke_result(work, mode)

    async def attest(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> NetworkAttestation:
        self._record("attest", work)
        return NetworkAttestation.model_validate(
            {
                "status": "passed",
                "backend": "fake-container-v1",
                "install_profile": work.request.install_network_profile,
                "smoke_profile": work.request.smoke_network_profile,
                "install_egress_enforced": True,
                "private_network_blocked": True,
                "metadata_endpoint_blocked": True,
                "smoke_network_disabled": True,
                "violations": [],
            }
        )

    async def cleanup(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> CleanupResult:
        self._record("cleanup", work)
        if self._mode(work) == FakeFailureMode.CLEANUP_FAILURE:
            return CleanupResult.model_validate(
                {
                    "status": "failed",
                    "duration_ms": 1,
                    "error_code": "runtime_cleanup_failed",
                    "message": "Deterministic cleanup failure",
                    "leaked_resources": [prepared.resource_id],
                }
            )
        removed = int(prepared.resource_id in self.resources)
        self.resources.discard(prepared.resource_id)
        return CleanupResult.model_validate(
            {
                "status": "passed",
                "duration_ms": 1,
                "removed_containers": removed,
                "removed_volumes": 0,
                "removed_networks": 0,
                "removed_temp_roots": 0,
                "leaked_resources": [],
            }
        )

    async def abort(
        self,
        prepared: PreparedRuntime,
        work: RuntimeDispatchWorkItem,
    ) -> None:
        self._record("abort", work)

    async def cleanup_orphans(self) -> int:
        removed = len(self.resources)
        self.resources.clear()
        self.calls.append(("cleanup_orphans", ""))
        return removed

    async def close(self) -> None:
        self.closed = True

    def _mode(self, work: RuntimeDispatchWorkItem) -> FakeFailureMode:
        return self.failures.get(work.dispatch_id, self.default_failure)

    def _record(self, action: str, work: RuntimeDispatchWorkItem) -> None:
        self.calls.append((action, work.dispatch_id))


def _fake_install_output(result: InstallResult) -> InstallExecutionOutput:
    sbom = build_cyclonedx_sbom(result.astrbot_version, result.packages)
    signed = result.model_copy(update={"sbom_sha256": hashlib.sha256(sbom).hexdigest()})
    return InstallExecutionOutput(result=signed, sbom=sbom)


def _fake_smoke_result(
    work: RuntimeDispatchWorkItem,
    mode: FakeFailureMode,
) -> SmokeResult:
    passed = {"status": "passed", "duration_ms": 1}
    skipped = {
        "status": "skipped",
        "duration_ms": 0,
        "error_code": "probe_not_reached",
        "message": "Probe phase was not reached",
    }
    registration_passed = {**passed, "count": 1}
    plugin_name = work.request.expected_plugin.name
    payload = {
        "status": "passed",
        "duration_ms": 10,
        "metadata": {
            **passed,
            "name": plugin_name,
            "version": work.request.expected_plugin.version,
            "author": "Runtime fixture",
        },
        "import_probe": passed,
        "instance": passed,
        "initialize": passed,
        "startup": {**passed, "ready_ms": 1},
        "handlers": {
            **registration_passed,
            "names": [f"data.plugins.{plugin_name}.main_runtime_fixture"],
        },
        "hooks": {
            **registration_passed,
            "names": [f"data.plugins.{plugin_name}.main_on_loaded"],
        },
        "llm_tools": {**registration_passed, "names": ["runtime_fixture_tool"]},
        "failed_plugin": {"present": False},
        "termination": passed,
        "violations": [],
    }
    error_codes = {
        FakeFailureMode.IMPORT_FAILURE: "plugin_import_failed",
        FakeFailureMode.INITIALIZE_FAILURE: "plugin_initialize_failed",
        FakeFailureMode.HANDLER_FAILURE: "handler_registration_failed",
        FakeFailureMode.TOOL_FAILURE: "llm_tool_registration_failed",
        FakeFailureMode.TERMINATION_FAILURE: "plugin_terminate_failed",
    }
    error_code = error_codes.get(mode)
    if error_code is None:
        return SmokeResult.model_validate(payload)

    failed = {
        "status": "failed",
        "duration_ms": 1,
        "error_code": error_code,
        "message": "Deterministic plugin fixture failure",
    }
    failed_registration = {**failed, "count": 0, "names": []}
    skipped_registration = {**skipped, "count": 0, "names": []}
    payload.update(
        {
            "status": "failed",
            "error_code": error_code,
            "message": "Deterministic plugin fixture did not pass",
        }
    )
    if mode == FakeFailureMode.TERMINATION_FAILURE:
        payload["termination"] = failed
        return SmokeResult.model_validate(payload)

    payload.update(
        {
            "metadata": skipped,
            "startup": skipped,
            "hooks": skipped_registration,
            "failed_plugin": {
                "present": True,
                "error_code": error_code,
                "message": "AstrBot reported the deterministic fixture as failed",
            },
            "termination": passed,
        }
    )
    if mode == FakeFailureMode.IMPORT_FAILURE:
        payload.update(
            {
                "import_probe": failed,
                "instance": skipped,
                "initialize": skipped,
                "handlers": skipped_registration,
                "llm_tools": skipped_registration,
            }
        )
    elif mode == FakeFailureMode.INITIALIZE_FAILURE:
        payload.update(
            {
                "initialize": failed,
                "handlers": skipped_registration,
                "llm_tools": skipped_registration,
            }
        )
    elif mode == FakeFailureMode.HANDLER_FAILURE:
        payload.update(
            {
                "import_probe": failed,
                "instance": skipped,
                "initialize": skipped,
                "handlers": failed_registration,
                "llm_tools": skipped_registration,
            }
        )
    else:
        payload.update(
            {
                "import_probe": failed,
                "instance": skipped,
                "initialize": skipped,
                "handlers": skipped_registration,
                "llm_tools": failed_registration,
            }
        )
    return SmokeResult.model_validate(payload)
