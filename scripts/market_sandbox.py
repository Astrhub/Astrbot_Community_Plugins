r"""Run a command on a private Linux loopback with optional disposable test services.

    python scripts/market_sandbox.py [--services] -- COMMAND ...

Use a systemd host with cgroup v2, util-linux, iproute2 and iptables-legacy.
On a non-root CI runner, pre-load the two images for service jobs, then use:

    sudo -n --preserve-env=CI,PLAYWRIGHT_BROWSERS_PATH,NODE_OPTIONS \
        /usr/bin/env PATH="$PATH" "$(command -v python)" -I \
        scripts/market_sandbox.py [--services] -- COMMAND ...

Add any worker and thread limits to sudo's preserve list as needed. The command
runs as the invoking sudo user, without supplementary groups or capabilities.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
RUN_LABEL = "org.astrhub.market.test-run"
LOOPBACK = "127.0.0.1"
COMMAND_TIMEOUT = 30 * 60
COMMAND_LIMITS = ("MemoryMax=3G", "MemorySwapMax=0", "CPUQuota=200%", "TasksMax=512")
cancelled = 0


def request_stop(signum: int, _frame: object) -> None:
    # Finish any in-flight Docker operation before looking up resources for cleanup.
    global cancelled
    cancelled = signum


def check_stop() -> None:
    if cancelled:
        raise InterruptedError(f"received signal {cancelled}")


def cgroup(pid: int) -> str:
    for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
        if line.startswith("0::/") and line != "0::/":
            return line.removeprefix("0::/")
    raise RuntimeError(f"missing private cgroup v2 for PID {pid}")


def docker(*args: str, **env: str) -> str:
    result = subprocess.run(
        ["docker", "--host=unix:///run/docker.sock", *args],
        env={"PATH": SYSTEM_PATH, "HOME": "/nonexistent", **env},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
        timeout=30,
        check=True,
    )
    return result.stdout.strip()


@dataclass
class Container:
    run_id: str
    role: str
    network: str
    port: int
    container_id: str = ""

    @property
    def name(self) -> str:
        return f"market-{self.run_id}-{self.role}"

    def inspect(self, container_id: str) -> dict[str, Any]:
        (info,) = json.loads(docker("container", "inspect", container_id))
        if (
            info["Id"] != container_id
            or (self.container_id and self.container_id != container_id)
            or info["Name"] != f"/{self.name}"
            or info["Config"]["Labels"].get(RUN_LABEL) != self.run_id
        ):
            raise RuntimeError(f"container ownership mismatch: {self.name}")
        return info

    def remove(self) -> None:
        # A timed-out create may have reached the daemon without returning its ID.
        ids = self.container_id or docker(
            "container", "ls", "-aq", "--no-trunc",
            "--filter", f"label={RUN_LABEL}={self.run_id}",
            "--filter", f"name=^/{self.name}$",
        )
        for container_id in ids.splitlines():
            self.inspect(container_id)
            docker("container", "rm", "--force", "--volumes", container_id)

    def start(
        self, stack: ExitStack, memory: str, tmpfs: str, health: str, *args: str, **env: str
    ) -> None:
        check_stop()
        stack.callback(self.remove)
        self.container_id = docker(
            "container", "create", "--pull=never", "--name", self.name,
            "--label", f"{RUN_LABEL}={self.run_id}", "--network", self.network,
            "--cpus=1", f"--memory={memory}", f"--memory-swap={memory}", "--pids-limit=128",
            "--tmpfs", tmpfs, "--health-cmd", health, "--health-interval=1s",
            "--health-timeout=3s", "--health-retries=30", *args, **env,
        )
        info = self.inspect(self.container_id)
        host = info["HostConfig"]
        if host["NetworkMode"] != self.network or host["PortBindings"] or host["PublishAllPorts"]:
            raise RuntimeError(f"unexpected network configuration: {self.name}")
        check_stop()
        docker("container", "start", self.container_id)

    def ready(self) -> tuple[int, str]:
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            check_stop()
            info = self.inspect(self.container_id)
            state = info["State"]
            if not state["Running"] or state["Health"]["Status"] == "unhealthy":
                raise RuntimeError(f"service failed to start: {self.name}")
            if state["Health"]["Status"] == "healthy":
                pid = state["Pid"]
                group = cgroup(pid)
                ports = info["NetworkSettings"]["Ports"] or {}
                if self.container_id not in group or any(ports.values()):
                    raise RuntimeError(f"unexpected service process or published port: {self.name}")
                return pid, group
            time.sleep(0.25)
        raise TimeoutError(f"service did not become ready: {self.name}")


def start_services(
    stack: ExitStack, run_id: str, env: dict[str, str]
) -> tuple[int, dict[int, str]]:
    pg = Container(run_id, "pg", "none", 10000 + secrets.randbelow(10000))
    password = secrets.token_hex(24)
    pg.start(
        stack, "1g", "/var/lib/postgresql/data:rw,nosuid,nodev,size=640m",
        f'PGPASSWORD="$POSTGRES_PASSWORD" psql -h {LOOPBACK} -p {pg.port} -U postgres '
        "-d postgres -Atc 'SHOW server_version_num' | grep -Eq '^16[0-9]{4}$'",
        "--env", "POSTGRES_PASSWORD", "--env", "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
        "postgres:16-alpine", "postgres", "-p", str(pg.port), "-c", f"listen_addresses={LOOPBACK}",
        "-c", "max_wal_size=128MB",
        POSTGRES_PASSWORD=password,
    )
    redis = Container(
        run_id, "redis", f"container:{pg.container_id}", 20000 + secrets.randbelow(10000)
    )
    redis.start(
        stack, "256m", "/data:rw,nosuid,nodev,size=64m",
        f"redis-cli -h {LOOPBACK} -p {redis.port} -n 15 INFO server "
        "| grep -q '^redis_version:8[.]'",
        "redis:8.6.3", "redis-server", "--bind", LOOPBACK, "--port", str(redis.port),
        "--save", "", "--appendonly", "no",
    )
    pg_pid, pg_group = pg.ready()
    redis_pid, redis_group = redis.ready()
    net = os.open(f"/proc/{pg_pid}/ns/net", os.O_RDONLY)
    stack.callback(os.close, net)
    if (
        os.path.samefile(net, "/proc/self/ns/net")
        or not os.path.samefile(net, f"/proc/{redis_pid}/ns/net")
        or cgroup(pg_pid) != pg_group
        or cgroup(redis_pid) != redis_group
    ):
        raise RuntimeError("services do not share an isolated network namespace")
    env.update(
        MARKET_TEST_RUN_ID=run_id,
        ASTRBOT_TEST_REQUIRE_SERVICES="1",
        ASTRBOT_TEST_DATABASE_URL=f"postgresql://postgres:{password}@{LOOPBACK}:{pg.port}/postgres",
        ASTRBOT_TEST_REDIS_URL=f"redis://{LOOPBACK}:{redis.port}/15",
    )
    return net, {pg.port: pg_group, redis.port: redis_group}


def command_environment(home: Path, uid: int, gid: int) -> dict[str, str]:
    home.mkdir(mode=0o700)
    for name in ("data", "artifacts", "results", "tmp"):
        (home / name).mkdir()
    (home / "empty.env").touch(mode=0o600)
    for path in [*home.iterdir(), home]:
        os.chown(path, uid, gid)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "LANG": "C.UTF-8",
        "APP_ENV_FILE": str(home / "empty.env"),
        "MARKET_STORAGE_MODE": "local",
        "LOCAL_DATA_PATH": str(home / "data/market-state.json"),
        "ARTIFACT_LOCAL_ROOT": str(home / "artifacts"),
        "ARTIFACT_RUNTIME_RESULT_ROOT": str(home / "results"),
        "ARTIFACTS_ENABLED": "false",
        "GITHUB_METADATA_SYNC_ENABLED": "false",
        "EMAIL_PROVIDER": "disabled",
        "EMAIL_VERIFICATION_REQUIRED": "false",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTEST_XDIST_AUTO_NUM_WORKERS": "2",
        "RAYON_NUM_THREADS": "2",
        "OMP_NUM_THREADS": "1",
        "UV_OFFLINE": "1",
        "npm_config_offline": "true",
        "PLAYWRIGHT_BROWSERS_PATH": os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH", str(Path(pwd.getpwuid(uid).pw_dir) / ".cache/ms-playwright")
        ),
    }
    for key in (
        "PYTEST_XDIST_AUTO_NUM_WORKERS", "RAYON_NUM_THREADS", "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "UV_THREADPOOL_SIZE",
        "GOMAXPROCS", "VITEST_MAX_THREADS", "VITEST_MAX_FORKS", "VITEST_MAX_WORKERS",
        "PLAYWRIGHT_WORKERS", "CARGO_BUILD_JOBS", "UV_CONCURRENT_BUILDS", "UV_CONCURRENT_INSTALLS",
        "UV_CONCURRENT_DOWNLOADS", "npm_config_jobs",
    ):
        value = os.environ.get(key, "")
        if re.fullmatch(r"[1-9][0-9]*", value):
            env[key] = value
    # NODE_OPTIONS can load arbitrary modules; only forward heap limits.
    limits = [
        option
        for option in os.environ.get("NODE_OPTIONS", "").split()
        if re.fullmatch(r"--max[-_](old|semi)[-_]space[-_]size=[1-9][0-9]*", option)
    ]
    if limits:
        env["NODE_OPTIONS"] = " ".join(limits)
    if os.environ.get("CI"):
        env["CI"] = "true"
    return env


def restrict_loopback(scope: str, services: dict[str, str]) -> None:
    # The kernel socket lookup registers explicit loopback binds, including ephemeral ports.
    # Only this scope and the two containers on their assigned ports can reply.
    local = f"-s {LOOPBACK} -d {LOOPBACK} -p tcp"
    rules = [
        "*filter", ":INPUT DROP [0:0]", ":FORWARD DROP [0:0]", ":OUTPUT DROP [0:0]",
        f"-A INPUT -i lo {local} -m socket -j ACCEPT",
        f"-A INPUT -i lo {local} -j REJECT --reject-with tcp-reset",
        # The kernel creates SYN-ACK packets without the listening process's cgroup.
        f"-A OUTPUT -o lo {local} -m conntrack --ctstate ESTABLISHED -j ACCEPT",
        f"-A OUTPUT -o lo {local} -m cgroup --path {scope} -j ACCEPT",
        f"-A OUTPUT -o lo {local} --tcp-flags RST RST -j ACCEPT",
    ]
    for port, group in services.items():
        # Docker health checks connect from the same cgroup as their service.
        for side in ("sport", "dport"):
            rules.append(
                f"-A OUTPUT -o lo {local} --{side} {port} -m cgroup --path {group} -j ACCEPT"
            )
    rules.append("COMMIT")
    subprocess.run(
        ["iptables-legacy-restore"], input="\n".join(rules) + "\n", text=True, check=True
    )
    subprocess.run(
        ["ip6tables-legacy-restore"],
        input="*filter\n:INPUT DROP [0:0]\n:FORWARD DROP [0:0]\n:OUTPUT DROP [0:0]\nCOMMIT\n",
        text=True,
        check=True,
    )


def enter_command() -> int:
    scope = cgroup(os.getpid())
    if (
        Path(scope).name != os.environ.pop("SANDBOX_SCOPE")
        or os.getpid() != 1
        or os.readlink("/proc/self/ns/net") == os.environ.pop("SANDBOX_HOST_NET")
        or os.readlink("/proc/self/ns/mnt") == os.environ.pop("SANDBOX_HOST_MNT")
        or socket.if_nameindex() != [(1, "lo")]
    ):
        raise RuntimeError("refusing to configure a non-private namespace")
    # Hide host service sockets and give each run its own xtables lock.
    subprocess.run(
        ["mount", "-t", "tmpfs", "-o", "nosuid,nodev,noexec,size=4m", "tmpfs", "/run"],
        check=True,
    )
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    restrict_loopback(scope, json.loads(os.environ.pop("SANDBOX_SERVICES")))
    uid = os.environ.pop("SANDBOX_UID")
    gid = os.environ.pop("SANDBOX_GID")
    os.environ["PATH"] = os.environ.pop("SANDBOX_PATH")
    command = json.loads(os.environ.pop("SANDBOX_COMMAND"))
    # Keep PID 1 separate so the command receives normal signal dispositions.
    result = subprocess.run(
        [
            "/usr/bin/setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups",
            "--no-new-privs", "--bounding-set=-all", "--inh-caps=-all", "--ambient-caps=-all",
            "--", *command,
        ],
    )
    return shell_status(result.returncode)


def shell_status(code: int) -> int:
    return 128 - code if code < 0 else code


def run_command(
    run_id: str, command: list[str], env: dict[str, str], net: int | None, services: dict[int, str]
) -> int:
    unit = f"market-{run_id}.scope"
    env.update(
        SANDBOX_SCOPE=unit,
        SANDBOX_HOST_NET=os.readlink("/proc/self/ns/net"),
        SANDBOX_HOST_MNT=os.readlink("/proc/self/ns/mnt"),
        SANDBOX_SERVICES=json.dumps(services),
        SANDBOX_COMMAND=json.dumps(command),
        SANDBOX_PATH=env["PATH"],
        PATH=SYSTEM_PATH,
    )
    namespace = ["unshare", "--net"]
    if net is not None:
        namespace = ["nsenter", f"--net=/proc/{os.getpid()}/fd/{net}", "unshare"]
    args = [
        "systemd-run", "--quiet", "--scope", "--collect", f"--unit={unit}",
        *(f"--property={limit}" for limit in COMMAND_LIMITS),
        "--", *namespace, "--mount-proc", "--pid", "--fork", "--kill-child=KILL",
        sys.executable, "-I", "-S", str(Path(__file__).resolve()), "--inside",
    ]
    check_stop()
    deadline = time.monotonic() + COMMAND_TIMEOUT
    with subprocess.Popen(args, env=env, start_new_session=True) as process:
        try:
            while process.poll() is None:
                check_stop()
                if time.monotonic() >= deadline:
                    raise TimeoutError("command exceeded the sandbox time limit")
                try:
                    process.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    continue
            return process.returncode
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # Killing unshare also kills PID 1 and every descendant, including new sessions.
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(usage="%(prog)s [--services] -- COMMAND ...")
    parser.add_argument(
        "--services", action="store_true", help="start isolated PostgreSQL and Redis"
    )
    if "--" not in argv:
        parser.parse_args(argv)
        parser.error("expected -- COMMAND ...")
    split = argv.index("--")
    options = parser.parse_args(argv[:split])
    command = argv[split + 1:]
    if not command:
        parser.error("expected a command after --")
    if sys.platform != "linux" or os.geteuid() != 0:
        parser.error("requires Linux root; see the sudo invocation in scripts/market_sandbox.py")
    for key in ("ASTRBOT_TEST_DATABASE_URL", "ASTRBOT_TEST_REDIS_URL", "MARKET_TEST_RUN_ID"):
        if key in os.environ:
            parser.error(f"refusing externally supplied {key}; the sandbox owns its services")
    uid = int(os.environ.get("SUDO_UID", os.getuid()))
    gid = int(os.environ.get("SUDO_GID", os.getgid()))
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, request_stop)
    run_id = secrets.token_hex(16)
    with tempfile.TemporaryDirectory(prefix=f"market-{run_id}-", dir="/tmp") as directory:
        root = Path(directory)
        root.chmod(0o711)
        env = command_environment(root / "home", uid, gid)
        env.update(SANDBOX_UID=str(uid), SANDBOX_GID=str(gid))
        with ExitStack() as stack:
            net, services = start_services(stack, run_id, env) if options.services else (None, {})
            result = run_command(run_id, command, env, net, services)
    check_stop()
    return shell_status(result)


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--inside"]:
            sys.exit(enter_command())
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"market sandbox: {exc}", file=sys.stderr)
        sys.exit(128 + cancelled if cancelled else 1)
