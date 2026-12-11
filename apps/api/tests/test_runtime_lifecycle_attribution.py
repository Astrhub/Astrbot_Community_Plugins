from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
from types import SimpleNamespace

import pytest

from app.runtime_runner.probe.smoke import AstrBot4266LifecycleSession, AstrBotSmokeProbe
from tests.runtime_runner_helpers import runtime_request
from test_smoke_probe import successful_observation


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("framework_start", "runtime_startup_unverified"),
        ("builtin_start", "runtime_startup_unverified"),
        ("target_start", "plugin_startup_failed"),
        ("both_start", "plugin_startup_failed"),
        ("framework_terminate", "runtime_termination_unverified"),
        ("target_terminate", "plugin_terminate_failed"),
        ("builtin_stop", "runtime_shutdown_unverified"),
        ("framework_stop", "runtime_shutdown_unverified"),
        ("target_and_framework_stop", "plugin_terminate_failed"),
    ],
)
def test_lifecycle_attributes_only_target_callback_failures(tmp_path, monkeypatch, failure, code):
    name = "astrbot_plugin_demo"
    path = tmp_path / "data" / "plugins" / name / "main.py"
    path.parent.mkdir(parents=True)
    path.write_text('async def terminate():\n    raise RuntimeError("submitted termination")\n')
    module_name = f"data.plugins.{name}.main"
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    session = AstrBot4266LifecycleSession(tmp_path, name, expected_version="4.16.0")
    session.plugin_metadata = SimpleNamespace(module_path=module_name, activated=True)
    calls = []

    def load():
        if failure == "framework_start":
            raise RuntimeError("framework startup")

    async def builtin():
        if failure in {"builtin_start", "both_start"}:
            raise RuntimeError("builtin startup")

    async def target():
        calls.append("target_start")
        if failure in {"target_start", "both_start"}:
            raise RuntimeError("submitted startup")

    async def terminate(metadata):
        assert metadata is session.plugin_metadata
        if failure == "framework_terminate":
            raise RuntimeError("framework termination")
        if failure in {"target_terminate", "target_and_framework_stop"}:
            await module.terminate()

    async def stop():
        if failure in {"framework_stop", "target_and_framework_stop"}:
            raise RuntimeError("framework shutdown")
        if failure == "builtin_stop":
            log = logging.getLogger("astrbot")
            log.handle(
                log.makeRecord(
                    "astrbot",
                    logging.WARNING,
                    "/pkg/astrbot/core/core_lifecycle.py",
                    1,
                    "插件 builtin 未被正常终止 X, 可能会导致资源泄露等问题。",
                    (),
                    None,
                    func="stop",
                )
            )

    async def initialize():
        session._initialized = True
        return successful_observation()

    registry = SimpleNamespace(
        get_handlers_by_event_type=lambda event: [
            SimpleNamespace(
                handler_module_path="astrbot.builtin_stars.other.main", handler=builtin
            ),
            SimpleNamespace(handler_module_path=module_name, handler=target),
        ]
    )
    monkeypatch.setitem(
        sys.modules,
        "astrbot.core.star.star_handler",
        SimpleNamespace(
            EventType=SimpleNamespace(OnAstrBotLoadedEvent=1), star_handlers_registry=registry
        ),
    )
    session.lifecycle = SimpleNamespace(
        _load=load, stop=stop, plugin_manager=SimpleNamespace(_terminate_plugin=terminate)
    )
    monkeypatch.setattr(session, "initialize", initialize)
    result = asyncio.run(
        AstrBotSmokeProbe(lambda *_: session).execute(
            runtime_request(), runtime_root=tmp_path, plugin_dir_name=name
        )
    )
    assert result.status == "failed" and result.error_code == code
    assert result.import_probe.status == "passed"
    if failure == "both_start":
        assert calls == ["target_start"] and "submitted startup" in result.startup.message
    if failure == "target_and_framework_stop":
        assert "submitted termination" in result.termination.message
