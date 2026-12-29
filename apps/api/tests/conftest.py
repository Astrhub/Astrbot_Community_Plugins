from __future__ import annotations

import ipaddress
import json
import os
import socket
import sys
from collections.abc import Generator, Sequence
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, Protocol, TypeGuard, cast
from urllib.parse import urlsplit

import pytest

if TYPE_CHECKING:
    from execnet import XSpec

    class _Gateway(Protocol):
        id: str

    class WorkerController(Protocol):
        gateway: _Gateway
        config: pytest.Config


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_Selection = tuple[list[str], list[str]]
_Address = tuple[str, int] | tuple[str, int, int, int] | str | bytes
_SELECTION = pytest.StashKey[_Selection]()
_SERVICE_PORTS = pytest.StashKey[set[int]]()


@pytest.fixture(autouse=True)
def isolate_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.config as config_module

    monkeypatch.setattr(config_module, "DEFAULT_ENV_FILE_PATH", tmp_path / ".env")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--market-report",
        type=Path,
        metavar="JSON",
        help="Write collected, selected and outcome nodeids to a JSON report.",
    )


def pytest_configure(config: pytest.Config) -> None:
    # xdist forwards runtime and collection reports to the controller.
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(_MarketReport())


def _services_required() -> bool:
    return os.environ.get("ASTRBOT_TEST_REQUIRE_SERVICES") == "1"


def pytest_sessionstart(session: pytest.Session) -> None:
    config = session.config
    if (
        config.option.collectonly
        or not _services_required()
        or config.pluginmanager.has_plugin("dsession")
    ):
        return

    from tests.support.services import prepare_services, select_worker

    worker = getattr(config, "workerinput", None)
    if worker is None:
        prepare_services(1)
        select_worker("master")
    else:
        select_worker(worker["workerid"])
    config.stash[_SERVICE_PORTS] = _service_ports()


def _reject_collection(session: pytest.Session, message: str) -> NoReturn:
    # pytest still calls collection_finish on errors, so xdist must not schedule these items.
    session.items.clear()
    session.shouldfail = message
    raise session.Failed(message)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_modifyitems(
    session: pytest.Session, items: list[pytest.Item]
) -> Generator[None, list[object], list[object]]:
    lanes: dict[str, str] = {}
    for item in items:
        if item.nodeid in lanes:
            _reject_collection(session, f"Duplicate test nodeid: {item.nodeid}")
        marks = [m.name for m in item.iter_markers() if m.name in ("unit", "integration")]
        if len(marks) != 1:
            _reject_collection(
                session, f"{item.nodeid} requires exactly one unit or integration mark, got {marks}"
            )
        lanes[item.nodeid] = marks[0]

    collected = list(lanes)
    result = yield

    config = session.config
    selected = [item.nodeid for item in items]
    selection = (collected, selected)
    if not _valid_selection(selection):
        _reject_collection(session, "Selection contains duplicate or uncollected test nodeids")
    worker_output: dict[str, object] | None = getattr(config, "workeroutput", None)
    if worker_output is None:
        config.stash[_SELECTION] = selection
    else:
        worker_output["market_report"] = selection

    if not config.option.collectonly:
        services = _SERVICE_PORTS in config.stash
        for nodeid in selected:
            if lanes[nodeid] == "integration" and not services:
                _reject_collection(
                    session, f"{nodeid} requires scripts/market_sandbox.py --services"
                )
            if lanes[nodeid] == "unit" and services:
                _reject_collection(session, f"{nodeid} must run without --services")
    return result


def _valid_ids(value: object) -> TypeGuard[list[str]]:
    if not isinstance(value, list):
        return False
    items = cast(list[object], value)
    return all(isinstance(s, str) and s.strip() for s in items) and len(items) == len(set(items))


def _valid_selection(value: object) -> TypeGuard[_Selection]:
    if not isinstance(value, tuple):
        return False
    parts = cast(tuple[object, ...], value)
    if len(parts) != 2:
        return False
    collected, selected = parts
    return _valid_ids(collected) and _valid_ids(selected) and set(selected).issubset(collected)


class _MarketReport:
    def __init__(self) -> None:
        self.pending: set[str] = set()
        self.errors: list[str] = []
        self.passed: list[str] = []
        self.skipped: list[str] = []
        self.failed: list[str] = []

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_setupnodes(self, specs: Sequence[XSpec]) -> None:
        self.pending = {str(spec.id) for spec in specs}
        if _services_required():
            from tests.support.services import prepare_services

            prepare_services(len(specs))

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: WorkerController, error: object | None) -> None:
        worker = node.gateway.id
        if worker not in self.pending:
            self.errors.append(f"Unexpected worker report from {worker}")
            return
        self.pending.remove(worker)
        if error is not None:
            self.errors.append(f"{worker} crashed")
            return

        output = getattr(node, "workeroutput", None)
        if not isinstance(output, dict):
            self.errors.append(f"Missing worker output from {worker}")
            return
        fields = cast(dict[str, object], output)
        selection = fields.get("market_report")
        status = fields.get("exitstatus")
        if not _valid_selection(selection):
            self.errors.append(f"Missing or invalid collection report from {worker}")
        elif node.config.stash.setdefault(_SELECTION, selection) != selection:
            self.errors.append(f"{worker} collected or selected different tests")
        elif status != pytest.ExitCode.OK and selection[1] and not self.failed:
            self.errors.append(f"{worker} exited with status {status}")

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.skipped:
            self.errors.append(f"Skipped collection: {report.nodeid}")

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.failed:
            self.failed.append(report.nodeid)
        elif report.skipped:
            self.skipped.append(report.nodeid)
        elif report.when == "call" and report.passed:
            self.passed.append(report.nodeid)

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        config = session.config
        if self.pending:
            self.errors.append(f"Missing worker reports: {', '.join(sorted(self.pending))}")
        collected, selected = config.stash.get(_SELECTION, (list[str](), list[str]()))
        # The offline checker must not accept one worker's partial collection as authoritative.
        report = {
            "collected": sorted(collected) if not self.errors else [],
            "selected": sorted(selected),
            "passed": sorted(self.passed),
            "skipped": sorted(self.skipped),
            "failed": sorted(self.failed),
        }
        if path := config.getoption("market_report"):
            path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(report, ensure_ascii=False, indent=2)
            path.write_text(data + "\n", encoding="utf-8")

        if self.skipped:
            self.errors.append(f"{len(self.skipped)} skipped tests")
        elif not config.option.collectonly and not session.exitstatus:
            if self.failed or report["passed"] != report["selected"]:
                self.errors.append("Each selected test must pass exactly once")
        if self.errors:
            session.shouldfail = "; ".join(self.errors)
            session.exitstatus = session.exitstatus or pytest.ExitCode.TESTS_FAILED


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _service_ports() -> set[int]:
    ports: set[int] = set()
    for variable in ("ASTRBOT_TEST_DATABASE_URL", "ASTRBOT_TEST_REDIS_URL"):
        value = os.environ.get(variable, "")
        try:
            parsed = urlsplit(value)
            host = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise pytest.UsageError(f"Invalid {variable} service URL: {exc}") from exc
        if host is None or port is None or not _is_loopback_host(host):
            raise pytest.UsageError(f"{variable} must use a loopback host and explicit port")
        ports.add(port)
    return ports


@pytest.fixture(autouse=True)
def block_external_http(pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.network import registered_loopback_ports

    service_ports = pytestconfig.stash.get(_SERVICE_PORTS, set[int]())

    def _assert_network_target(host: str | None, port: int | None) -> None:
        if _is_loopback_host(host) and (
            port in service_ports or port in registered_loopback_ports()
        ):
            return
        pytest.fail(f"Unregistered network request to {host}:{port}", pytrace=False)

    def _assert_socket_target(sock: socket.socket, address: _Address) -> None:
        if sock.family == socket.AF_UNIX:
            return
        if not isinstance(address, tuple):
            pytest.fail(f"Unsupported socket destination: {address!r}", pytrace=False)
        _assert_network_target(address[0], address[1])

    original_lookup = socket.getaddrinfo

    @wraps(original_lookup)
    def guarded_lookup(host: str | bytes | None, port: str | int | None, *args: int, **kwargs: int):
        name = host.decode("ascii") if isinstance(host, bytes) else host
        if name and not _is_loopback_host(name):
            pytest.fail(f"Unregistered hostname: {name}", pytrace=False)
        return original_lookup(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_lookup)

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    @wraps(original_connect)
    def guarded_connect(sock: socket.socket, address: _Address) -> None:
        _assert_socket_target(sock, address)
        return original_connect(sock, address)

    @wraps(original_connect_ex)
    def guarded_connect_ex(sock: socket.socket, address: _Address) -> int:
        _assert_socket_target(sock, address)
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
