from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import inspect
import logging
import os
import re
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ...artifacts.runner_contract import (
    ASTRBOT_4266_SOURCE_COMMIT,
    FailedPluginRecord,
    MetadataProbeResult,
    ProbeResult,
    ProbeStatus,
    RegistrationProbeResult,
    RuntimeDispatchRequest,
    SmokeResult,
    StartupProbeResult,
)
from .command import redact_probe_text

ASTRBOT_4266_VERSION = "4.26.6"
# 该版本保留经源码核对的提交号，其他版本在加载时检查生命周期接口。
_ASTRBOT_SOURCE_COMMITS = {ASTRBOT_4266_VERSION: ASTRBOT_4266_SOURCE_COMMIT}

_PLUGIN_DIR = re.compile(r"^astrbot_plugin_[a-z0-9][a-z0-9_]{0,95}$")
_HOOK_EVENT_NAMES = {
    "OnAstrBotLoadedEvent",
    "OnPlatformLoadedEvent",
    "OnWaitingLLMRequestEvent",
    "OnLLMRequestEvent",
    "OnLLMResponseEvent",
    "OnAgentBeginEvent",
    "OnAgentDoneEvent",
    "OnDecoratingResultEvent",
    "OnCallingFuncToolEvent",
    "OnUsingLLMToolEvent",
    "OnLLMToolRespondEvent",
    "OnAfterMessageSentEvent",
    "OnPluginErrorEvent",
    "OnPluginLoadedEvent",
    "OnPluginUnloadedEvent",
}


@dataclass(frozen=True, slots=True)
class AstrBotPluginObservation:
    name: str = ""
    version: str = ""
    author: str = ""
    module_loaded: bool = False
    instance_created: bool = False
    initialized: bool = False
    handler_names: tuple[str, ...] = ()
    hook_names: tuple[str, ...] = ()
    llm_tool_names: tuple[str, ...] = ()
    failed_error: str = ""
    failed_traceback: str = ""


@runtime_checkable
class AstrBotLifecycleSession(Protocol):
    async def initialize(self) -> AstrBotPluginObservation:
        """初始化 AstrBot 并返回目标插件的加载和注册情况。"""

    async def startup(self) -> None:
        """启动 AstrBot 并运行已注册的加载完成钩子。"""

    async def terminate_plugin(self) -> None:
        """如果本次探测加载了目标插件，就执行它的终止流程。"""

    async def close(self) -> None:
        """释放会话资源，并恢复探测前的运行环境。"""


SessionFactory = Callable[
    [RuntimeDispatchRequest, Path, str],
    AstrBotLifecycleSession,
]


class SubmittedHookError(RuntimeError):
    """A submitted plugin's identified lifecycle callback raised an exception."""


class PlatformSmokeError(RuntimeError):
    pass


class AstrBotSmokeProbe:
    def __init__(self, session_factory: SessionFactory | None = None) -> None:
        self.session_factory = session_factory or build_astrbot_lifecycle_session

    async def execute(
        self,
        request: RuntimeDispatchRequest,
        *,
        runtime_root: Path,
        plugin_dir_name: str,
    ) -> SmokeResult:
        started = time.monotonic()
        session: AstrBotLifecycleSession | None = None
        metadata = _skipped_metadata()
        instance = _skipped_probe()
        initialize = _skipped_probe()
        startup = _skipped_startup()
        handlers = _skipped_registration()
        hooks = _skipped_registration()
        llm_tools = _skipped_registration()
        termination = _skipped_probe()
        failed_plugin = FailedPluginRecord(present=False)
        smoke_error = ""
        smoke_message = ""
        try:
            session = self.session_factory(request, runtime_root, plugin_dir_name)
            phase_started = time.monotonic()
            observation = await session.initialize()
            phase_duration = _duration_ms(phase_started)
            if observation.failed_error:
                failure_code = _failed_plugin_error_code(observation.failed_traceback)
                failed_plugin = FailedPluginRecord(
                    present=True,
                    error_code=failure_code,
                    message=_safe_message(observation.failed_error),
                )
                (
                    import_probe,
                    instance,
                    initialize,
                    handlers,
                    hooks,
                    llm_tools,
                ) = _failed_observation_probes(failure_code, phase_duration)
                smoke_error = failure_code
                smoke_message = "AstrBot reported the submitted plugin as failed"
            else:
                metadata = _metadata_result(request, observation, phase_duration)
                import_probe = _boolean_probe(
                    observation.module_loaded,
                    "plugin_import_failed",
                    phase_duration,
                )
                instance = _boolean_probe(
                    observation.instance_created,
                    "plugin_instance_failed",
                    phase_duration,
                )
                initialize = _boolean_probe(
                    observation.initialized,
                    "plugin_initialize_failed",
                    phase_duration,
                )
                handlers = _registration_result(observation.handler_names, phase_duration)
                hooks = _registration_result(observation.hook_names, phase_duration)
                llm_tools = _registration_result(observation.llm_tool_names, phase_duration)
                failed_code = _first_failed_code(
                    metadata,
                    import_probe,
                    instance,
                    initialize,
                    handlers,
                    hooks,
                    llm_tools,
                )
                if failed_code:
                    smoke_error = failed_code
                    smoke_message = "Plugin lifecycle initialization did not pass"

            if not smoke_error:
                startup_started = time.monotonic()
                try:
                    await session.startup()
                except Exception as exc:
                    code = (
                        "plugin_startup_failed"
                        if isinstance(exc, SubmittedHookError)
                        else "runtime_startup_unverified"
                    )
                    startup = StartupProbeResult(
                        status=ProbeStatus.FAILED,
                        duration_ms=_duration_ms(startup_started),
                        error_code=code,
                        message=_exc_detail(exc),
                    )
                    smoke_error, smoke_message = code, startup.message
                else:
                    startup_duration = _duration_ms(startup_started)
                    startup = StartupProbeResult(
                        status=ProbeStatus.PASSED,
                        duration_ms=startup_duration,
                        ready_ms=startup_duration,
                    )

            termination_started = time.monotonic()
            try:
                await session.terminate_plugin()
            except Exception as exc:
                code = (
                    "plugin_terminate_failed"
                    if isinstance(exc, SubmittedHookError)
                    else "runtime_termination_unverified"
                )
                termination = ProbeResult(
                    status=ProbeStatus.FAILED,
                    duration_ms=_duration_ms(termination_started),
                    error_code=code,
                    message=_exc_detail(exc),
                )
                smoke_error = smoke_error or code
                smoke_message = smoke_message or termination.message
            else:
                termination = ProbeResult(
                    status=ProbeStatus.PASSED,
                    duration_ms=_duration_ms(termination_started),
                )
        except Exception as exc:
            detail = _exc_detail(exc)
            import_probe = ProbeResult(
                status=ProbeStatus.FAILED,
                duration_ms=_duration_ms(started),
                error_code=(
                    "unsupported_astrbot_smoke_adapter"
                    if "unsupported_astrbot_smoke_adapter" in detail
                    else "astrbot_lifecycle_failed"
                ),
                message=_safe_message(
                    f"AstrBot lifecycle could not initialize the smoke environment: {detail}"
                ),
            )
            smoke_error = import_probe.error_code
            smoke_message = _safe_message(f"AstrBot lifecycle initialization failed: {detail}")
        finally:
            if session is not None:
                try:
                    await session.close()
                except Exception as exc:
                    if termination.status != ProbeStatus.FAILED:
                        termination = ProbeResult(
                            status=ProbeStatus.FAILED,
                            error_code="runtime_shutdown_unverified",
                            message=_exc_detail(exc),
                        )
                    smoke_error = smoke_error or termination.error_code
                    smoke_message = smoke_message or termination.message

        status = ProbeStatus.PASSED if not smoke_error else ProbeStatus.FAILED
        return SmokeResult(
            status=status,
            duration_ms=_duration_ms(started),
            metadata=metadata,
            import_probe=import_probe,
            instance=instance,
            initialize=initialize,
            startup=startup,
            handlers=handlers,
            hooks=hooks,
            llm_tools=llm_tools,
            failed_plugin=failed_plugin,
            termination=termination,
            violations=(),
            error_code=smoke_error,
            message=smoke_message,
        )


def build_astrbot_lifecycle_session(
    request: RuntimeDispatchRequest,
    runtime_root: Path,
    plugin_dir_name: str,
) -> AstrBotLifecycleSession:
    version = request.target.astrbot_version
    pinned_commit = _ASTRBOT_SOURCE_COMMITS.get(version)
    if (
        pinned_commit
        and request.target.astrbot_commit
        and request.target.astrbot_commit != pinned_commit
    ):
        raise ValueError("astrbot_smoke_adapter_commit_mismatch")
    return AstrBot4266LifecycleSession(runtime_root, plugin_dir_name, expected_version=version)


class AstrBot4266LifecycleSession:
    def __init__(
        self,
        runtime_root: Path,
        plugin_dir_name: str,
        *,
        expected_version: str = ASTRBOT_4266_VERSION,
    ) -> None:
        self.runtime_root = runtime_root.resolve(strict=True)
        if not _PLUGIN_DIR.fullmatch(plugin_dir_name):
            raise ValueError("invalid_runtime_plugin_directory")
        self.plugin_dir_name = plugin_dir_name
        self.expected_version = expected_version
        self.lifecycle: Any | None = None
        self.plugin_metadata: Any | None = None
        self._initialized = False
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._previous_environment: dict[str, str | None] = {}
        self._path_inserted = False
        _validate_runtime_root(self.runtime_root, plugin_dir_name)

    async def initialize(self) -> AstrBotPluginObservation:
        if self._initialized:
            raise RuntimeError("astrbot_lifecycle_already_initialized")
        runtime_environment = {
            "ASTRBOT_ROOT": str(self.runtime_root),
            "ASTRBOT_RELOAD": "0",
            "TESTING": "1",
        }
        self._previous_environment = {name: os.environ.get(name) for name in runtime_environment}
        os.environ.update(runtime_environment)
        root_path = str(self.runtime_root)
        if root_path not in sys.path:
            sys.path.insert(0, root_path)
            self._path_inserted = True
        before_tasks = set(asyncio.all_tasks())
        installed_version = importlib.metadata.version("AstrBot")
        if installed_version != self.expected_version:
            raise RuntimeError(
                f"installed_astrbot_version_mismatch: "
                f"expected {self.expected_version}, got {installed_version}"
            )
        importlib.invalidate_caches()
        from astrbot.core import LogBroker, db_helper
        from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
        from astrbot.core.star.star_handler import star_handlers_registry

        _verify_astrbot_contract(AstrBotCoreLifecycle, star_handlers_registry)

        self.lifecycle = AstrBotCoreLifecycle(LogBroker(), db_helper)
        errors = _LegacyLoadErrors(self.plugin_dir_name)
        logger = logging.getLogger("astrbot")
        logger.addHandler(errors)
        try:
            await self.lifecycle.initialize()
        finally:
            logger.removeHandler(errors)
        self._initialized = True
        self._background_tasks = set(asyncio.all_tasks()) - before_tasks
        plugin_manager = self.lifecycle.plugin_manager
        _verify_plugin_manager_contract(plugin_manager)
        failed = getattr(plugin_manager, "failed_plugin_dict", {}).get(self.plugin_dir_name) or {}
        if not failed and not hasattr(plugin_manager, "failed_plugin_dict"):
            prefix = f"加载 {self.plugin_dir_name} 插件时出现问题，原因 "
            message = next(
                (
                    line
                    for line in plugin_manager.failed_plugin_info.splitlines()
                    if line.startswith(prefix)
                ),
                errors.message,
            )
            if message:
                failed = {"error": message, "traceback": errors.traceback}
        candidates = [
            item
            for item in plugin_manager.context.get_all_stars()
            if getattr(item, "root_dir_name", "") == self.plugin_dir_name
            and not getattr(item, "reserved", False)
        ]
        metadata = candidates[0] if len(candidates) == 1 else None
        self.plugin_metadata = metadata
        if failed:
            return AstrBotPluginObservation(
                name=str(failed.get("name") or ""),
                version=str(failed.get("version") or ""),
                author=str(failed.get("author") or ""),
                failed_error=_safe_message(str(failed.get("error") or "plugin load failed")),
                failed_traceback=redact_probe_text(
                    str(failed.get("traceback") or ""),
                    maximum=8192,
                ),
            )
        if metadata is None:
            raise RuntimeError(
                "unsupported_astrbot_smoke_adapter: submitted plugin registration not observable"
            )
        module_path = str(metadata.module_path or "")
        registered = star_handlers_registry.get_handlers_by_module_name(module_path)
        handlers = tuple(
            sorted(
                handler.handler_full_name
                for handler in registered
                if getattr(handler.event_type, "name", "") == "AdapterMessageEvent"
            )
        )
        hooks = tuple(
            sorted(
                handler.handler_full_name
                for handler in registered
                if getattr(handler.event_type, "name", "") in _HOOK_EVENT_NAMES
            )
        )
        tools = _plugin_tool_names(plugin_manager, module_path)
        return AstrBotPluginObservation(
            name=str(metadata.name or ""),
            version=str(metadata.version or ""),
            author=str(metadata.author or ""),
            module_loaded=metadata.module is not None,
            instance_created=metadata.star_cls is not None,
            initialized=metadata.star_cls is not None,
            handler_names=handlers,
            hook_names=hooks,
            llm_tool_names=tools,
        )

    async def startup(self) -> None:
        if not self._initialized or self.lifecycle is None:
            raise RuntimeError("astrbot_lifecycle_not_initialized")
        from astrbot.core.star.star_handler import EventType, star_handlers_registry

        before_tasks = set(asyncio.all_tasks())
        try:
            self.lifecycle._load()
            handlers = star_handlers_registry.get_handlers_by_event_type(
                EventType.OnAstrBotLoadedEvent
            )
        except Exception as exc:
            raise PlatformSmokeError("AstrBot startup is unavailable") from exc
        framework_error = None
        for handler in handlers:
            owner = handler.handler_module_path
            callback = handler.handler
            try:
                await callback()
            except Exception as exc:
                if owner == self.plugin_metadata.module_path:
                    raise SubmittedHookError(_exc_detail(exc)) from exc
                framework_error = PlatformSmokeError(f"Startup handler {owner}: {_exc_detail(exc)}")
        if framework_error is not None:
            raise framework_error
        self._background_tasks.update(set(asyncio.all_tasks()) - before_tasks)

    async def terminate_plugin(self) -> None:
        if self.plugin_metadata is None:
            return
        plugin_class = getattr(self.plugin_metadata, "star_cls_type", None)
        if plugin_class is not None and "__del__" in plugin_class.__dict__:
            raise PlatformSmokeError("unsupported_astrbot_smoke_adapter: legacy plugin finalizer")
        try:
            await self.lifecycle.plugin_manager._terminate_plugin(self.plugin_metadata)
        except Exception as exc:
            plugin_root = self.runtime_root / "data" / "plugins" / self.plugin_dir_name
            tb = exc.__traceback__
            while tb is not None:
                if Path(tb.tb_frame.f_code.co_filename).is_relative_to(plugin_root):
                    raise SubmittedHookError(_exc_detail(exc)) from exc
                tb = tb.tb_next
            raise PlatformSmokeError(f"Framework termination: {_exc_detail(exc)}") from exc
        finally:
            self.plugin_metadata.activated = False

    async def close(self) -> None:
        stop_error = None
        if self.lifecycle is not None and self._initialized:
            log = logging.getLogger("astrbot")
            failures = _ShutdownErrors()
            log.addHandler(failures)
            try:
                await self.lifecycle.stop()
            except Exception as exc:
                stop_error = _exc_detail(exc)
            finally:
                log.removeHandler(failures)
            stop_error = stop_error or failures.message
        for task in self._background_tasks:
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        if self._path_inserted:
            with suppress(ValueError):
                sys.path.remove(str(self.runtime_root))
            self._path_inserted = False
        for name, previous in self._previous_environment.items():
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
        self._previous_environment.clear()
        if stop_error:
            raise PlatformSmokeError(stop_error)


def _validate_runtime_root(root: Path, plugin_dir_name: str) -> None:
    plugins_root = root / "data" / "plugins"
    target = plugins_root / plugin_dir_name
    if not target.is_dir() or target.is_symlink():
        raise ValueError("runtime_plugin_directory_missing")
    entries = {
        item.name
        for item in plugins_root.iterdir()
        if item.name not in {"__init__.py", "__pycache__"}
    }
    if entries != {plugin_dir_name}:
        raise ValueError("runtime_plugin_directory_not_isolated")
    (root / "data" / "__init__.py").touch(mode=0o600, exist_ok=True)
    (plugins_root / "__init__.py").touch(mode=0o600, exist_ok=True)


def _metadata_result(
    request: RuntimeDispatchRequest,
    observation: AstrBotPluginObservation,
    duration_ms: int,
) -> MetadataProbeResult:
    if (
        observation.name != request.expected_plugin.name
        or observation.version != request.expected_plugin.version
        or not observation.author
    ):
        return MetadataProbeResult(
            status=ProbeStatus.FAILED,
            duration_ms=duration_ms,
            error_code="plugin_metadata_mismatch",
            message="Loaded plugin metadata differs from the submitted artifact",
            name=_safe_name(observation.name),
            version=_safe_name(observation.version),
            author=_safe_name(observation.author),
        )
    return MetadataProbeResult(
        status=ProbeStatus.PASSED,
        duration_ms=duration_ms,
        name=observation.name,
        version=observation.version,
        author=observation.author,
    )


def _failed_observation_probes(
    error_code: str,
    duration_ms: int,
) -> tuple[
    ProbeResult,
    ProbeResult,
    ProbeResult,
    RegistrationProbeResult,
    RegistrationProbeResult,
    RegistrationProbeResult,
]:
    import_passed = error_code not in {
        "plugin_import_failed",
        "handler_registration_failed",
        "llm_tool_registration_failed",
    }
    instance_passed = import_passed and error_code != "plugin_instance_failed"
    initialize_passed = instance_passed and error_code != "plugin_initialize_failed"
    return (
        _boolean_probe(import_passed, error_code, duration_ms),
        _boolean_probe(instance_passed, error_code, duration_ms),
        _boolean_probe(initialize_passed, error_code, duration_ms),
        _failed_registration(error_code, duration_ms),
        _failed_registration(error_code, duration_ms),
        _failed_registration(error_code, duration_ms),
    )


def _failed_plugin_error_code(traceback_text: str) -> str:
    normalized = traceback_text.lower()
    if "register_llm_tool" in normalized or "llm_tool" in normalized:
        return "llm_tool_registration_failed"
    if (
        "register_command" in normalized
        or "get_handler_or_create" in normalized
        or "star_handlers_registry" in normalized
    ):
        return "handler_registration_failed"
    if "initialize" in normalized:
        return "plugin_initialize_failed"
    if "star_cls_type" in normalized or "plugin_cls(" in normalized:
        return "plugin_instance_failed"
    return "plugin_import_failed"


def _boolean_probe(passed: bool, error_code: str, duration_ms: int) -> ProbeResult:
    if passed:
        return ProbeResult(status=ProbeStatus.PASSED, duration_ms=duration_ms)
    return ProbeResult(
        status=ProbeStatus.FAILED,
        duration_ms=duration_ms,
        error_code=error_code,
        message="Plugin lifecycle phase did not pass",
    )


def _registration_result(names: tuple[str, ...], duration_ms: int) -> RegistrationProbeResult:
    normalized = tuple(sorted(dict.fromkeys(_safe_name(name) for name in names)))
    return RegistrationProbeResult(
        status=ProbeStatus.PASSED,
        duration_ms=duration_ms,
        count=len(normalized),
        names=normalized,
    )


def _failed_registration(error_code: str, duration_ms: int) -> RegistrationProbeResult:
    return RegistrationProbeResult(
        status=ProbeStatus.FAILED,
        duration_ms=duration_ms,
        error_code=error_code,
        message="Plugin registration could not be verified",
        count=0,
        names=(),
    )


def _first_failed_code(*probes: Any) -> str:
    for probe in probes:
        if probe.status != ProbeStatus.PASSED:
            return str(probe.error_code or "plugin_startup_failed")
    return ""


def _skipped_probe() -> ProbeResult:
    return ProbeResult(
        status=ProbeStatus.SKIPPED,
        error_code="probe_not_reached",
        message="Probe phase was not reached",
    )


def _skipped_metadata() -> MetadataProbeResult:
    return MetadataProbeResult(
        status=ProbeStatus.SKIPPED,
        error_code="probe_not_reached",
        message="Metadata probe was not reached",
    )


def _skipped_startup() -> StartupProbeResult:
    return StartupProbeResult(
        status=ProbeStatus.SKIPPED,
        error_code="probe_not_reached",
        message="Startup probe was not reached",
    )


def _skipped_registration() -> RegistrationProbeResult:
    return RegistrationProbeResult(
        status=ProbeStatus.SKIPPED,
        error_code="probe_not_reached",
        message="Registration probe was not reached",
        count=0,
        names=(),
    )


def _safe_name(value: str) -> str:
    return redact_probe_text(str(value or ""), maximum=160)


def _verify_astrbot_contract(core_lifecycle_cls: Any, star_handlers_registry: Any) -> None:
    """校验 AstrBot 内部 API 结构契约，缺失时点名具体位置。"""
    problems: list[str] = []
    params = list(inspect.signature(core_lifecycle_cls.__init__).parameters)
    if params[1:] != ["log_broker", "db"]:
        problems.append(f"AstrBotCoreLifecycle.__init__{tuple(params[1:])}")
    for name in ("initialize", "_load", "stop"):
        if not callable(getattr(core_lifecycle_cls, name, None)):
            problems.append(f"AstrBotCoreLifecycle.{name}")
    for name in ("get_handlers_by_module_name", "get_handlers_by_event_type"):
        if not callable(getattr(star_handlers_registry, name, None)):
            problems.append(f"star_handlers_registry.{name}")
    if problems:
        raise RuntimeError("unsupported_astrbot_smoke_adapter: missing " + ", ".join(problems))


class _ShutdownErrors(logging.Handler):
    """Old AstrBot logs and consumes exceptions from terminating other plugins."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.message = ""

    def emit(self, record: logging.LogRecord) -> None:
        if record.funcName == "stop" and record.pathname.endswith(
            "/astrbot/core/core_lifecycle.py"
        ):
            message = record.getMessage()
            if "未被正常终止" in message:
                self.message = _safe_message(message)


class _LegacyLoadErrors(logging.Handler):
    """Capture only the old manager's errors for the submitted directory."""

    def __init__(self, directory: str) -> None:
        super().__init__(logging.ERROR)
        self.directory = directory
        self.message = ""
        self.traceback = ""
        self._in_trace = False

    def emit(self, record: logging.LogRecord) -> None:
        if record.funcName != "load" or not record.pathname.endswith(
            "/astrbot/core/star/star_manager.py"
        ):
            return
        line = record.getMessage()
        if line.startswith(f"插件 {self.directory} 导入失败。原因："):
            self.message = line[:500]
        elif line == f"----- 插件 {self.directory} 载入失败 -----":
            self._in_trace = True
        elif self._in_trace and line.startswith("| "):
            self.traceback = (self.traceback + line + "\n")[-8192:]
        else:
            self._in_trace = False


def _plugin_tool_names(manager: Any, module_path: str) -> tuple[str, ...]:
    iterator = getattr(manager, "_iter_plugin_llm_tools", None)
    if callable(iterator):
        return tuple(sorted(tool.name for tool in iterator(module_path)))
    from astrbot.core.agent.handoff import FunctionTool, HandoffTool
    from astrbot.core.provider.register import llm_tools

    names = []
    for tool in llm_tools.func_list:
        entries = (tool.agent.tools or ()) if isinstance(tool, HandoffTool) else (tool,)
        for entry in entries:
            if (
                isinstance(entry, FunctionTool)
                and getattr(entry, "handler_module_path", None) == module_path
            ):
                names.append(entry.name)
    return tuple(sorted(names))


def _verify_plugin_manager_contract(plugin_manager: Any) -> None:
    problems = []
    if not callable(getattr(plugin_manager, "_terminate_plugin", None)):
        problems.append("_terminate_plugin")
    if not isinstance(getattr(plugin_manager, "failed_plugin_dict", None), dict) and not isinstance(
        getattr(plugin_manager, "failed_plugin_info", None), str
    ):
        problems.append("failed_plugin_dict or failed_plugin_info")
    context = getattr(plugin_manager, "context", None)
    if not callable(getattr(context, "get_all_stars", None)):
        problems.append("plugin_manager.context.get_all_stars")
    if problems:
        raise RuntimeError("unsupported_astrbot_smoke_adapter: missing " + ", ".join(problems))


def _exc_detail(exc: BaseException) -> str:
    return redact_probe_text(f"{type(exc).__name__}: {exc}", maximum=380)


def _safe_message(value: str) -> str:
    return redact_probe_text(str(value or ""), maximum=500)


def _duration_ms(started: float) -> int:
    return min(int((time.monotonic() - started) * 1000), 3_600_000)
