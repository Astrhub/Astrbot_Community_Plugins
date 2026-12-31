"""Local HTTP contract peer, controllable clock, and v1.2 report builders for external review tests."""

from __future__ import annotations

import inspect
import json
import socket
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from tests.support.network import register_loopback_port, unregister_loopback_port
from app.artifacts.external_review import PRIVATE_NO_STORE_HEADERS
from app.artifacts.external_review_contract import (
    ArchiveVerifyCheck,
    ArchiveVerifyEvidence,
    CALLBACK_PATH,
    CheckId,
    CheckResult,
    CheckStatus,
    DISPATCH_PATH,
    EgressEvent,
    EgressObservationCheck,
    EgressObservationEvidence,
    Engine,
    EngineSnapshot,
    HEADER_IDEMPOTENCY_KEY,
    HEARTBEAT_PATH,
    ImportGraphEvidence,
    MARKET_SENDER,
    MAX_DISPATCH_BYTES,
    Meta,
    NONCE_TTL_SECONDS,
    OcrDeepReviewCheck,
    OcrDeepReviewEvidence,
    OsvDependencyCheck,
    OsvDependencyEvidence,
    Progress,
    ProtocolError,
    Recommendation,
    ReportCoverage,
    ReportFinding,
    ReportStatus,
    ReviewReport,
    ReviewRequest,
    ReviewRequestAccepted,
    ReviewerHeartbeat,
    RuntimeCheck,
    RuntimeEvidence,
    RuntimeTargetRef,
    Severity,
    SourceVerification,
    StaticAstGraphCheck,
    StaticAstGraphEvidence,
    StaticEvidence,
    TERMINAL_REPORT_STATUSES,
    TargetCoverage,
    TriageSmallLlmCheck,
    TriageSmallLlmEvidence,
    YaraOfflineCheck,
    YaraOfflineEvidence,
    body_sha256,
    callback_idempotency_key,
    canonical_json_bytes,
    dispatch_idempotency_key,
    heartbeat_idempotency_key,
)
from app.artifacts.external_review_signing import (
    SignatureError,
    build_headers,
    generate_nonce,
    load_public_key,
    unix_timestamp,
    verify_request,
)
from app.artifacts.runner_contract import ASTRBOT_4266_SOURCE_COMMIT

DEFAULT_IMAGE_DIGEST = "sha256:" + "ab" * 32
DEFAULT_SBOM_SHA256 = "3c" * 32
DEFAULT_ALT_SBOM_SHA256 = "4d" * 32
DEFAULT_ADVISORY_SHA256 = "5e" * 32
DEFAULT_YARA_SHA256 = "7a" * 32

OUTCOME_SCENARIOS = (
    "clean_pass",
    "deterministic_critical",
    "py006_confirmed",
    "py006_cooccurrence",
    "source_anomaly",
    "runtime_or_dep_incomplete",
    "ocr_partial",
    "ocr_optional_skip_valid",
    "ocr_optional_skip_unauthorized",
    "llm_unavailable",
    "llm_unavailable_with_critical",
    "transient_service_error",
)


@dataclass(frozen=True, slots=True)
class TestKeyPair:
    __test__ = False

    key_id: str
    private_pem: str
    public_pem: str
    private_key: Ed25519PrivateKey
    public_key: Ed25519PublicKey


def generate_test_keypair(key_id: str) -> TestKeyPair:
    """Generate a fresh Ed25519 key pair for contract tests."""
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return TestKeyPair(
        key_id=key_id,
        private_pem=private_pem,
        public_pem=public_pem,
        private_key=private_key,
        public_key=public_key,
    )


class ControllableClock:
    """Thread-safe UTC clock that tests advance deterministically without sleeping."""

    def __init__(self, initial: datetime | None = None) -> None:
        self._lock = threading.Lock()
        self._now = (
            _to_utc(initial) if initial is not None else datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
        )

    def __call__(self) -> datetime:
        return self.now()

    def now(self) -> datetime:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> datetime:
        with self._lock:
            self._now = self._now + timedelta(seconds=float(seconds))
            return self._now

    def set(self, moment: datetime) -> datetime:
        utc_moment = _to_utc(moment)
        with self._lock:
            self._now = utc_moment
            return self._now


class _BackgroundUvicornServer(uvicorn.Server):
    def install_signal_handlers(self) -> None:
        return None


def _bind_ephemeral_socket(host: str, port: int = 0) -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    sock.setblocking(False)
    bound_port = int(sock.getsockname()[1])
    return sock, bound_port


class _UvicornThreadRunner:
    def __init__(
        self,
        app: FastAPI,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        health_path: str | None = "/health",
    ) -> None:
        self.app = app
        self.host = host
        self._requested_port = port
        self.port = 0
        self._health_path = health_path
        self._sock: socket.socket | None = None
        self._server: _BackgroundUvicornServer | None = None
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None

        self._registered_port: int | None = None

    @property
    def base_url(self) -> str:
        if self.port <= 0:
            raise RuntimeError("Server is not started")
        return f"http://{self.host}:{self.port}"

    def start(self, timeout_seconds: float = 10.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._error = None
        sock, bound_port = _bind_ephemeral_socket(self.host, self._requested_port)
        self._sock = sock
        self.port = bound_port
        register_loopback_port(bound_port)
        self._registered_port = bound_port
        config = uvicorn.Config(
            self.app,
            host=self.host,
            port=bound_port,
            loop="asyncio",
            log_level="warning",
            access_log=False,
        )
        server = _BackgroundUvicornServer(config)
        self._server = server

        def _target() -> None:
            try:
                server.run(sockets=[sock])
            except BaseException as exc:  # pragma: no cover - surfaced in start()
                self._error = exc

        thread = threading.Thread(target=_target, daemon=True, name=f"uvicorn-{bound_port}")
        self._thread = thread
        thread.start()
        self._wait_ready(timeout_seconds=timeout_seconds)

    def _wait_ready(self, *, timeout_seconds: float) -> None:
        deadline = time.monotonic() + timeout_seconds
        url = f"http://{self.host}:{self.port}{self._health_path or ''}"
        while time.monotonic() < deadline:
            if self._error is not None:
                self.stop()
                raise RuntimeError("Background HTTP server failed to start") from self._error
            if self._thread is not None and not self._thread.is_alive():
                self.stop()
                raise RuntimeError("Background HTTP server exited prematurely")
            if self._server is not None and self._server.started:
                if self._health_path is None:
                    return
                try:
                    with httpx.Client(trust_env=False, timeout=1.0) as client:
                        resp = client.get(url)
                        if resp.status_code < 500:
                            return
                except httpx.HTTPError:
                    pass
            time.sleep(0.02)
        self.stop()
        raise TimeoutError(f"Timed out waiting for server at {url}")

    def stop(self, timeout_seconds: float = 5.0) -> None:
        server = self._server
        thread = self._thread
        sock = self._sock
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_seconds)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self._server = None
        if self._registered_port is not None:
            unregister_loopback_port(self._registered_port)
            self._registered_port = None
        self._thread = None
        self._sock = None


class LiveMarketServer:
    """Host the real FastAPI market app on a loopback TCP port in a background thread."""

    def __init__(
        self,
        app: FastAPI,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        health_path: str | None = "/health",
    ) -> None:
        self._runner = _UvicornThreadRunner(app, host=host, port=port, health_path=health_path)

    @property
    def app(self) -> FastAPI:
        return self._runner.app

    @property
    def host(self) -> str:
        return self._runner.host

    @property
    def port(self) -> int:
        return self._runner.port

    @property
    def base_url(self) -> str:
        return self._runner.base_url

    @property
    def callback_url(self) -> str:
        return f"{self.base_url}{CALLBACK_PATH}"

    def start(self, timeout_seconds: float = 10.0) -> LiveMarketServer:
        self._runner.start(timeout_seconds=timeout_seconds)
        return self

    def stop(self, timeout_seconds: float = 5.0) -> None:
        self._runner.stop(timeout_seconds=timeout_seconds)

    def __enter__(self) -> LiveMarketServer:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()

    async def __aenter__(self) -> LiveMarketServer:
        return self.start()

    async def __aexit__(self, *_: object) -> None:
        self.stop()


@dataclass(slots=True)
class _PeerRequestState:
    request_id: str
    attempt: int
    idempotency_key: str
    body_sha256: str
    request: ReviewRequest
    external_job_id: str
    phase: Literal["queued", "running", "completed", "degraded", "failed"]
    queue_position: int | None
    accepted_at: datetime
    queued_at: datetime
    started_at: datetime | None
    last_heartbeat_at: datetime
    deadline_at: datetime
    latest_report: ReviewReport
    latest_report_bytes: bytes

    def accepted_model(self) -> ReviewRequestAccepted:
        return ReviewRequestAccepted(
            schema_version="1.2",
            request_id=self.request_id,
            attempt=self.attempt,
            external_job_id=self.external_job_id,
            status=self.phase,
            accepted_at=self.accepted_at,
            deadline_at=self.deadline_at,
            queue_position=self.queue_position if self.phase == "queued" else None,
        )


class LocalExternalReviewPeer:
    """Real loopback HTTP contract peer implementing External Review Protocol v1.2."""

    def __init__(
        self,
        *,
        market_public_keys: Mapping[str, str],
        reviewer_keys: Mapping[str, TestKeyPair],
        reviewer_id: str = "reviewer-test-1",
        capacity: int = 1,
        market_base_url: str = "",
        callback_path: str = CALLBACK_PATH,
        active_reviewer_key_id: str | None = None,
        clock: ControllableClock | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        if not reviewer_keys:
            raise ValueError("reviewer_keys must contain at least one TestKeyPair")
        if capacity < 1:
            raise ValueError("capacity must be at least 1")

        self.market_public_keys: dict[str, str] = dict(market_public_keys)
        self.reviewer_keys: dict[str, TestKeyPair] = dict(reviewer_keys)
        self.active_reviewer_key_id = active_reviewer_key_id or next(iter(self.reviewer_keys))
        if self.active_reviewer_key_id not in self.reviewer_keys:
            raise ValueError("active_reviewer_key_id must exist in reviewer_keys")

        self.reviewer_id = reviewer_id
        self.capacity = int(capacity)
        self.market_base_url = market_base_url.rstrip("/")
        self.callback_path = callback_path
        self.clock = clock or ControllableClock()

        self._lock = threading.Lock()
        self._nonces: dict[tuple[str, str, str], datetime] = {}
        self._requests_by_id: dict[str, _PeerRequestState] = {}
        self._idempotency_index: dict[str, str] = {}

        self.active_request_ids: list[str] = []
        self.queued_request_ids: list[str] = []
        self.received_dispatches: list[dict[str, Any]] = []
        self.received_reconciles: list[dict[str, Any]] = []
        self.next_dispatch_responses: deque[Any] | list[Any] = deque()
        self.reconcile_override: Any = None
        self.reconcile_overrides: dict[str, Any] = {}

        self._app = self._build_app()
        self._runner = _UvicornThreadRunner(self._app, host=host, port=port, health_path="/health")

    @property
    def host(self) -> str:
        return self._runner.host

    @property
    def port(self) -> int:
        return self._runner.port

    @property
    def base_url(self) -> str:
        return self._runner.base_url

    @property
    def endpoint(self) -> str:
        return self._runner.base_url

    def start(self, timeout_seconds: float = 10.0) -> LocalExternalReviewPeer:
        self._runner.start(timeout_seconds=timeout_seconds)
        return self

    def stop(self, timeout_seconds: float = 5.0) -> None:
        self._runner.stop(timeout_seconds=timeout_seconds)

    def __enter__(self) -> LocalExternalReviewPeer:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()

    async def __aenter__(self) -> LocalExternalReviewPeer:
        return self.start()

    async def __aexit__(self, *_: object) -> None:
        self.stop()

    def set_report(self, request_id: str, report: ReviewReport | Mapping[str, Any] | bytes) -> None:
        """Update stored ReviewReport for a request and advance queue slots if terminal."""
        with self._lock:
            state = self._requests_by_id.get(request_id)
            if state is None:
                raise KeyError(f"Unknown request_id: {request_id}")
            raw_bytes, parsed = self._normalize_report(report)
            state.latest_report = parsed
            state.latest_report_bytes = raw_bytes
            if parsed.status in TERMINAL_REPORT_STATUSES:
                terminal_phases: dict[ReportStatus, Literal["completed", "degraded", "failed"]] = {
                    ReportStatus.COMPLETED: "completed",
                    ReportStatus.DEGRADED: "degraded",
                    ReportStatus.FAILED: "failed",
                }
                state.phase = terminal_phases[parsed.status]
                state.queue_position = None
                self._release_slot_locked(request_id)
            elif parsed.progress is not None:
                state.phase = parsed.progress.phase
                state.queue_position = parsed.progress.queue_position
                state.started_at = parsed.progress.started_at
                state.last_heartbeat_at = parsed.progress.last_heartbeat_at

    def get_request_state(self, request_id: str) -> _PeerRequestState | None:
        with self._lock:
            return self._requests_by_id.get(request_id)

    def _build_app(self) -> FastAPI:
        app = FastAPI(
            title="Local External Review Peer", docs_url=None, redoc_url=None, openapi_url=None
        )

        @app.get("/health")
        async def health() -> JSONResponse:
            return JSONResponse(
                status_code=200, content={"status": "ok"}, headers=dict(PRIVATE_NO_STORE_HEADERS)
            )

        @app.post(DISPATCH_PATH)
        async def handle_dispatch(request: Request) -> Response:
            return await self._handle_dispatch(request)

        @app.get("/v1/review-requests/{request_id}")
        async def handle_reconcile(request: Request, request_id: str) -> Response:
            return await self._handle_reconcile(request, request_id)

        return app

    async def _verify_market_request(self, request: Request, raw_body: bytes) -> dict[str, str]:
        if request.query_params:
            raise _PeerError(400, "unexpected_query", "Query parameters are not allowed")
        loaded_keys = {
            kid: load_public_key(material) for kid, material in self.market_public_keys.items()
        }
        senders = {MARKET_SENDER: loaded_keys}

        async def consume_nonce(sender: str, key_id: str, nonce: str) -> bool:
            now = self.clock.now()
            with self._lock:
                expired = [k for k, exp in self._nonces.items() if now >= exp]
                for item in expired:
                    self._nonces.pop(item, None)
                key = (sender, key_id, nonce)
                if key in self._nonces:
                    return False
                self._nonces[key] = now + timedelta(seconds=NONCE_TTL_SECONDS)
                return True

        try:
            await verify_request(
                headers=request.headers,
                method=request.method,
                path=request.url.path,
                body=raw_body,
                senders=senders,
                consume_nonce=consume_nonce,
                now=self.clock.now(),
            )
        except SignatureError as exc:
            raise _PeerError(401, exc.code, str(exc)) from exc
        return {k.lower(): v for k, v in request.headers.items()}

    async def _handle_dispatch(self, request: Request) -> Response:
        raw_body = await request.body()
        if len(raw_body) > MAX_DISPATCH_BYTES:
            return _error_response(
                413, "external_review_payload_too_large", "Dispatch body exceeds limit"
            )

        try:
            headers = await self._verify_market_request(request, raw_body)
        except _PeerError as exc:
            return exc.to_response()

        try:
            text = raw_body.decode("utf-8")
            json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _error_response(
                400, "external_review_payload_invalid", "Dispatch body must be valid UTF-8 JSON"
            )

        try:
            dispatch_req = ReviewRequest.model_validate_json(text)
        except ValidationError:
            return _error_response(
                422, "external_review_payload_invalid", "Dispatch failed contract validation"
            )

        idem_key = headers.get(HEADER_IDEMPOTENCY_KEY, "").strip()
        expected_idem = dispatch_idempotency_key(dispatch_req.request_id, dispatch_req.attempt)
        if not idem_key or idem_key != expected_idem:
            return _error_response(
                400, "external_review_payload_invalid", "Missing or mismatched idempotency key"
            )

        digest = body_sha256(raw_body)

        with self._lock:
            existing_id = self._idempotency_index.get(idem_key)
            if existing_id is not None:
                existing_state = self._requests_by_id[existing_id]
                if existing_state.body_sha256 != digest:
                    self.received_dispatches.append(
                        {
                            "request_id": dispatch_req.request_id,
                            "attempt": dispatch_req.attempt,
                            "idempotency_key": idem_key,
                            "headers": headers,
                            "raw_body": raw_body,
                            "body_sha256": digest,
                            "payload": dispatch_req.model_dump(mode="json"),
                            "received_at": self.clock.now(),
                            "outcome": "conflict_409",
                        }
                    )
                    return _error_response(
                        409,
                        "idempotency_key_conflict",
                        "Idempotency key reused with different body",
                    )

                accepted = existing_state.accepted_model()
                self.received_dispatches.append(
                    {
                        "request_id": dispatch_req.request_id,
                        "attempt": dispatch_req.attempt,
                        "idempotency_key": idem_key,
                        "headers": headers,
                        "raw_body": raw_body,
                        "body_sha256": digest,
                        "payload": dispatch_req.model_dump(mode="json"),
                        "received_at": self.clock.now(),
                        "outcome": "accepted_replay_202",
                        "external_job_id": accepted.external_job_id,
                    }
                )
                return JSONResponse(
                    status_code=202,
                    content=accepted.model_dump(mode="json", exclude_none=True),
                    headers=dict(PRIVATE_NO_STORE_HEADERS),
                )

            hook = self._pop_dispatch_hook_locked()

        if hook is not None:
            hook_kind, hook_arg = _normalize_hook(hook)
            if hook_kind == "rate_limited":
                retry_after = int(hook_arg) if hook_arg is not None else 15
                with self._lock:
                    self.received_dispatches.append(
                        {
                            "request_id": dispatch_req.request_id,
                            "attempt": dispatch_req.attempt,
                            "idempotency_key": idem_key,
                            "headers": headers,
                            "raw_body": raw_body,
                            "body_sha256": digest,
                            "payload": dispatch_req.model_dump(mode="json"),
                            "received_at": self.clock.now(),
                            "outcome": "rate_limited_429",
                            "retry_after_seconds": retry_after,
                        }
                    )
                return _error_response(
                    429,
                    "rate_limited",
                    "Reviewer queue is full",
                    retry_after_seconds=retry_after,
                )

            if hook_kind in {"http_error", "transient_error"}:
                status_code = int(hook_arg) if hook_arg is not None else 503
                with self._lock:
                    self.received_dispatches.append(
                        {
                            "request_id": dispatch_req.request_id,
                            "attempt": dispatch_req.attempt,
                            "idempotency_key": idem_key,
                            "headers": headers,
                            "raw_body": raw_body,
                            "body_sha256": digest,
                            "payload": dispatch_req.model_dump(mode="json"),
                            "received_at": self.clock.now(),
                            "outcome": f"http_{status_code}",
                        }
                    )
                return _error_response(
                    status_code, "reviewer_unavailable", "Injected dispatch error"
                )

        state = self._accept_dispatch(dispatch_req, idem_key=idem_key, digest=digest)
        accepted = state.accepted_model()

        if hook is not None:
            hook_kind, hook_arg = _normalize_hook(hook)
            if hook_kind == "drop_after_accept":
                status_code = int(hook_arg) if isinstance(hook_arg, int) else 502
                with self._lock:
                    self.received_dispatches.append(
                        {
                            "request_id": dispatch_req.request_id,
                            "attempt": dispatch_req.attempt,
                            "idempotency_key": idem_key,
                            "headers": headers,
                            "raw_body": raw_body,
                            "body_sha256": digest,
                            "payload": dispatch_req.model_dump(mode="json"),
                            "received_at": self.clock.now(),
                            "outcome": f"drop_after_accept_{status_code}",
                            "external_job_id": accepted.external_job_id,
                        }
                    )
                return _error_response(
                    status_code,
                    "reviewer_gateway_error",
                    "Simulated dropped 202 response after acceptance",
                )

            if hook_kind == "callback_before_202":
                await self._run_callback_before_202(dispatch_req, accepted, hook_arg)

        with self._lock:
            self.received_dispatches.append(
                {
                    "request_id": dispatch_req.request_id,
                    "attempt": dispatch_req.attempt,
                    "idempotency_key": idem_key,
                    "headers": headers,
                    "raw_body": raw_body,
                    "body_sha256": digest,
                    "payload": dispatch_req.model_dump(mode="json"),
                    "received_at": self.clock.now(),
                    "outcome": "accepted_202",
                    "external_job_id": accepted.external_job_id,
                }
            )
        return JSONResponse(
            status_code=202,
            content=accepted.model_dump(mode="json", exclude_none=True),
            headers=dict(PRIVATE_NO_STORE_HEADERS),
        )

    async def _run_callback_before_202(
        self,
        dispatch_req: ReviewRequest,
        accepted: ReviewRequestAccepted,
        builder: Any,
    ) -> None:
        if not self.market_base_url:
            raise RuntimeError("market_base_url must be set for callback_before_202")
        built = _invoke_builder(builder, dispatch_req, accepted)
        if inspect.isawaitable(built):
            built = await built
        items = list(built) if isinstance(built, (list, tuple)) else [built]
        for item in items:
            raw_bytes, parsed = self._normalize_report(item)
            self.set_report(dispatch_req.request_id, parsed)
            await self.send_callback(
                raw_bytes,
                request_id=parsed.request_id,
                attempt=parsed.attempt,
                sequence=parsed.sequence,
            )

    def _accept_dispatch(
        self,
        dispatch_req: ReviewRequest,
        *,
        idem_key: str,
        digest: str,
    ) -> _PeerRequestState:
        now = self.clock.now()
        with self._lock:
            external_job_id = f"job_{uuid.uuid4().hex[:20]}"
            if len(self.active_request_ids) < self.capacity:
                self.active_request_ids.append(dispatch_req.request_id)
                phase: Literal["queued", "running"] = "running"
                queue_position: int | None = None
                started_at: datetime | None = now
                initial_report = build_progress_report(
                    request=dispatch_req,
                    sequence=1,
                    phase="running",
                    queue_position=None,
                    queued_at=now,
                    started_at=now,
                    last_heartbeat_at=now,
                    message="Review execution started",
                )
            else:
                self.queued_request_ids.append(dispatch_req.request_id)
                queue_position = len(self.queued_request_ids)
                phase = "queued"
                started_at = None
                initial_report = build_progress_report(
                    request=dispatch_req,
                    sequence=1,
                    phase="queued",
                    queue_position=queue_position,
                    queued_at=now,
                    started_at=None,
                    last_heartbeat_at=now,
                    message=f"Queued at position {queue_position}",
                )

            state = _PeerRequestState(
                request_id=dispatch_req.request_id,
                attempt=dispatch_req.attempt,
                idempotency_key=idem_key,
                body_sha256=digest,
                request=dispatch_req,
                external_job_id=external_job_id,
                phase=phase,
                queue_position=queue_position,
                accepted_at=now,
                queued_at=now,
                started_at=started_at,
                last_heartbeat_at=now,
                deadline_at=dispatch_req.technical_context.time_limits.deadline_at,
                latest_report=initial_report,
                latest_report_bytes=canonical_json_bytes(initial_report),
            )
            self._requests_by_id[dispatch_req.request_id] = state
            self._idempotency_index[idem_key] = dispatch_req.request_id
            return state

    def _release_slot_locked(self, request_id: str) -> None:
        if request_id in self.active_request_ids:
            self.active_request_ids.remove(request_id)
        if request_id in self.queued_request_ids:
            self.queued_request_ids.remove(request_id)

        now = self.clock.now()
        while len(self.active_request_ids) < self.capacity and self.queued_request_ids:
            next_id = self.queued_request_ids.pop(0)
            self.active_request_ids.append(next_id)
            next_state = self._requests_by_id.get(next_id)
            if next_state is not None and next_state.phase == "queued":
                next_state.phase = "running"
                next_state.queue_position = None
                next_state.started_at = now
                next_state.last_heartbeat_at = now
                next_report = build_progress_report(
                    request=next_state.request,
                    sequence=next_state.latest_report.sequence + 1,
                    phase="running",
                    queue_position=None,
                    queued_at=next_state.queued_at,
                    started_at=now,
                    last_heartbeat_at=now,
                    message="Promoted from queue to running",
                )
                next_state.latest_report = next_report
                next_state.latest_report_bytes = canonical_json_bytes(next_report)

        for idx, queued_id in enumerate(self.queued_request_ids, start=1):
            queued_state = self._requests_by_id.get(queued_id)
            if queued_state is not None and queued_state.phase == "queued":
                queued_state.queue_position = idx
                if queued_state.latest_report.status is ReportStatus.QUEUED:
                    updated = build_progress_report(
                        request=queued_state.request,
                        sequence=queued_state.latest_report.sequence + 1,
                        phase="queued",
                        queue_position=idx,
                        queued_at=queued_state.queued_at,
                        started_at=None,
                        last_heartbeat_at=now,
                        message=f"Queued at position {idx}",
                    )
                    queued_state.latest_report = updated
                    queued_state.latest_report_bytes = canonical_json_bytes(updated)

    def _pop_dispatch_hook_locked(self) -> Any:
        if not self.next_dispatch_responses:
            return None
        if isinstance(self.next_dispatch_responses, deque):
            return self.next_dispatch_responses.popleft()
        return self.next_dispatch_responses.pop(0)

    async def _handle_reconcile(self, request: Request, request_id: str) -> Response:
        try:
            headers = await self._verify_market_request(request, b"")
        except _PeerError as exc:
            return exc.to_response()

        with self._lock:
            override = self.reconcile_overrides.get(request_id, self.reconcile_override)
            state = self._requests_by_id.get(request_id)
            report_bytes = state.latest_report_bytes if state is not None else None

        if callable(override):
            override = override(request_id)
            if inspect.isawaitable(override):
                override = await override

        if override is not None:
            resp = self._render_reconcile_override(override)
            with self._lock:
                self.received_reconciles.append(
                    {
                        "request_id": request_id,
                        "headers": headers,
                        "received_at": self.clock.now(),
                        "outcome": f"override_{resp.status_code}",
                    }
                )
            return resp

        if report_bytes is None:
            with self._lock:
                self.received_reconciles.append(
                    {
                        "request_id": request_id,
                        "headers": headers,
                        "received_at": self.clock.now(),
                        "outcome": "not_found_404",
                    }
                )
            return _error_response(
                404, "external_review_not_found", "Request not found on reviewer"
            )

        signed_headers = self._sign_headers(
            method="POST",
            path=self.callback_path,
            body=report_bytes,
        )
        with self._lock:
            self.received_reconciles.append(
                {
                    "request_id": request_id,
                    "headers": headers,
                    "received_at": self.clock.now(),
                    "outcome": "report_200",
                }
            )
        return Response(
            status_code=200,
            content=report_bytes,
            media_type="application/json",
            headers={**PRIVATE_NO_STORE_HEADERS, **signed_headers},
        )

    def _render_reconcile_override(self, override: Any) -> Response:
        if isinstance(override, Response):
            return override
        if isinstance(override, int):
            if override == 429:
                return _error_response(
                    429, "rate_limited", "Reconcile rate limited", retry_after_seconds=5
                )
            if override == 404:
                return _error_response(404, "external_review_not_found", "Injected reconcile 404")
            return _error_response(
                override, f"http_{override}", f"Injected reconcile status {override}"
            )
        if isinstance(override, tuple) and len(override) == 2:
            kind, arg = override
            if kind in {429, "rate_limited"}:
                retry_after = int(arg) if arg is not None else 5
                return _error_response(
                    429, "rate_limited", "Reconcile rate limited", retry_after_seconds=retry_after
                )
            if kind in {404, "not_found"}:
                return _error_response(404, "external_review_not_found", "Injected reconcile 404")
            if isinstance(kind, int):
                return _error_response(kind, str(arg or f"http_{kind}"), "Injected reconcile error")
        if isinstance(override, (bytes, bytearray, Mapping, ReviewReport)):
            raw_bytes, _ = self._normalize_report(override)
            signed_headers = self._sign_headers(
                method="POST", path=self.callback_path, body=raw_bytes
            )
            return Response(
                status_code=200,
                content=raw_bytes,
                media_type="application/json",
                headers={**PRIVATE_NO_STORE_HEADERS, **signed_headers},
            )
        raise ValueError(f"Unsupported reconcile_override: {override!r}")

    def _normalize_report(
        self, report: ReviewReport | Mapping[str, Any] | bytes | bytearray
    ) -> tuple[bytes, ReviewReport]:
        if isinstance(report, (bytes, bytearray)):
            raw = bytes(report)
            parsed = ReviewReport.model_validate_json(raw.decode("utf-8"))
            return raw, parsed
        if isinstance(report, ReviewReport):
            return canonical_json_bytes(report), report
        if isinstance(report, Mapping):
            parsed = ReviewReport.model_validate(dict(report))
            return canonical_json_bytes(parsed), parsed
        raise TypeError(f"Unsupported report payload type: {type(report)!r}")

    def _sign_headers(
        self,
        *,
        method: str,
        path: str,
        body: bytes,
        key_id: str | None = None,
        sender: str | None = None,
        timestamp_override: int | str | datetime | None = None,
        nonce_override: str | None = None,
    ) -> dict[str, str]:
        effective_kid = key_id or self.active_reviewer_key_id
        key_pair = (
            self.reviewer_keys.get(effective_kid) or self.reviewer_keys[self.active_reviewer_key_id]
        )
        effective_sender = sender or self.reviewer_id
        if timestamp_override is None:
            stamp = unix_timestamp(self.clock.now())
        elif isinstance(timestamp_override, datetime):
            stamp = unix_timestamp(_to_utc(timestamp_override))
        else:
            stamp = str(timestamp_override)
        nonce = nonce_override if nonce_override is not None else generate_nonce()
        return build_headers(
            key_id=effective_kid,
            sender=effective_sender,
            private_key=key_pair.private_key,
            method=method,
            path=path,
            body=body,
            timestamp=stamp,
            nonce=nonce,
        )

    async def send_heartbeat(
        self,
        *,
        ready: bool = True,
        reason: str = "",
        active_count: int = 0,
        queue_length: int = 0,
        capacity: int | None = None,
        tool_versions: Mapping[str, str] | None = None,
        ruleset_updated_at: datetime | str | None = None,
        component_data_updated_at: Mapping[str, datetime | str] | None = None,
        heartbeat_id: str | None = None,
        sampled_at: datetime | str | None = None,
        instance_id: str | None = None,
        key_id: str | None = None,
        sender: str | None = None,
        timestamp_override: int | str | datetime | None = None,
        nonce_override: str | None = None,
        idempotency_key_override: str | None = None,
        extra_query: str = "",
    ) -> httpx.Response:
        hb_id = heartbeat_id or f"hb_{uuid.uuid4().hex[:24]}"
        sampled = (
            _format_iso_ts(sampled_at)
            if sampled_at is not None
            else _format_iso_ts(self.clock.now())
        )
        ruleset_ts = _format_iso_ts(ruleset_updated_at) if ruleset_updated_at is not None else None
        payload: dict[str, Any] = {
            "schema_version": "1.2",
            "reviewer_id": self.reviewer_id,
            "instance_id": instance_id or f"{self.reviewer_id}-1",
            "heartbeat_id": hb_id,
            "sampled_at": sampled,
            "capacity": self.capacity if capacity is None else int(capacity),
            "active_count": int(active_count),
            "queue_length": int(queue_length),
            "tool_versions": (
                dict(tool_versions)
                if tool_versions is not None
                else {
                    "reviewer": "1.2.0",
                    "archive_verify": "1.0.0",
                    "static": "py-rules-v3",
                    "yara": "astrbot-2026.12",
                    "runtime": "probe-1.4.0",
                    "osv": "osv-audit-0.9.2",
                    "triage_small_llm": "triage-v2",
                    "egress_observation": "egress-obs-1.0",
                    "pyright": "1.1.410",
                }
            ),
            "ready": bool(ready),
            "reason": str(reason),
            "ruleset_updated_at": ruleset_ts,
        }
        effective_component_timestamps = component_data_updated_at
        if effective_component_timestamps is None and ruleset_updated_at is not None:
            effective_component_timestamps = {
                "yara_offline": ruleset_updated_at,
                "osv_dependency": ruleset_updated_at,
                "pyright_typecheck": ruleset_updated_at,
            }
        if effective_component_timestamps is not None:
            payload["component_data_updated_at"] = {
                str(name): _format_iso_ts(value)
                for name, value in effective_component_timestamps.items()
            }
        if (ready and not reason) or (not ready and reason):
            ReviewerHeartbeat.model_validate(payload)
        raw_body = canonical_json_bytes(payload)
        idem_key = (
            idempotency_key_override
            if idempotency_key_override is not None
            else heartbeat_idempotency_key(self.reviewer_id, hb_id)
        )
        return await self.send_signed_raw(
            "POST",
            HEARTBEAT_PATH,
            raw_body,
            key_id=key_id,
            sender=sender,
            timestamp_override=timestamp_override,
            nonce_override=nonce_override,
            idempotency_key=idem_key,
            extra_query=extra_query,
        )

    async def download_archive(
        self,
        download_path: str,
        *,
        key_id: str | None = None,
        sender: str | None = None,
        timestamp_override: int | str | datetime | None = None,
        nonce_override: str | None = None,
        extra_query: str = "",
    ) -> httpx.Response:
        clean_path = download_path.split("?", 1)[0]
        return await self.send_signed_raw(
            "GET",
            clean_path,
            b"",
            key_id=key_id,
            sender=sender,
            timestamp_override=timestamp_override,
            nonce_override=nonce_override,
            extra_query=extra_query,
        )

    async def send_callback(
        self,
        report_body: bytes | Mapping[str, Any] | ReviewReport,
        *,
        request_id: str,
        attempt: int,
        sequence: int,
        key_id: str | None = None,
        sender: str | None = None,
        timestamp_override: int | str | datetime | None = None,
        nonce_override: str | None = None,
        idempotency_key_override: str | None = None,
        extra_query: str = "",
        raw_headers_override: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        if isinstance(report_body, (bytes, bytearray)):
            raw_body = bytes(report_body)
        elif isinstance(report_body, ReviewReport):
            raw_body = canonical_json_bytes(report_body)
        else:
            raw_body = canonical_json_bytes(dict(report_body))

        idem_key = (
            idempotency_key_override
            if idempotency_key_override is not None
            else callback_idempotency_key(request_id, attempt, sequence)
        )
        headers = self._sign_headers(
            method="POST",
            path=self.callback_path,
            body=raw_body,
            key_id=key_id,
            sender=sender,
            timestamp_override=timestamp_override,
            nonce_override=nonce_override,
        )
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json"
        headers[HEADER_IDEMPOTENCY_KEY] = idem_key
        if raw_headers_override:
            headers.update({str(k): str(v) for k, v in raw_headers_override.items()})

        target_url = f"{self.callback_path}{extra_query}"
        async with httpx.AsyncClient(
            base_url=self._require_market_base_url(),
            follow_redirects=False,
            trust_env=False,
            timeout=10.0,
        ) as client:
            return await client.post(target_url, content=raw_body, headers=headers)

    async def send_signed_raw(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        *,
        key_id: str | None = None,
        sender: str | None = None,
        timestamp_override: int | str | datetime | None = None,
        nonce_override: str | None = None,
        idempotency_key: str | None = None,
        extra_query: str = "",
    ) -> httpx.Response:
        upper_method = method.upper()
        headers = self._sign_headers(
            method=upper_method,
            path=path,
            body=body,
            key_id=key_id,
            sender=sender,
            timestamp_override=timestamp_override,
            nonce_override=nonce_override,
        )
        headers["Accept"] = "application/json"
        if body or upper_method in {"POST", "PUT", "PATCH"}:
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers[HEADER_IDEMPOTENCY_KEY] = idempotency_key

        target_url = f"{path}{extra_query}"
        async with httpx.AsyncClient(
            base_url=self._require_market_base_url(),
            follow_redirects=False,
            trust_env=False,
            timeout=10.0,
        ) as client:
            return await client.request(upper_method, target_url, content=body, headers=headers)

    def _require_market_base_url(self) -> str:
        if not self.market_base_url:
            raise RuntimeError("market_base_url is not configured on LocalExternalReviewPeer")
        return self.market_base_url


def _meta(**entries: Any) -> Meta:
    return Meta.model_validate(entries)


def build_progress_report(
    *,
    request: ReviewRequest | Mapping[str, Any] | None = None,
    request_id: str | None = None,
    attempt: int | None = None,
    artifact_id: str | None = None,
    policy_version_id: str | None = None,
    archive_sha256: str | None = None,
    sequence: int = 1,
    phase: Literal["queued", "running"] = "running",
    queue_position: int | None = None,
    queued_at: datetime | None = None,
    started_at: datetime | None = None,
    last_heartbeat_at: datetime | None = None,
    message: str = "",
    now: datetime | None = None,
) -> ReviewReport:
    """Build a valid v1.2 queued or in_progress ReviewReport."""
    identity = _extract_request_identity(
        request=request,
        request_id=request_id,
        attempt=attempt,
        artifact_id=artifact_id,
        policy_version_id=policy_version_id,
        archive_sha256=archive_sha256,
    )
    moment = _to_utc(now) if now is not None else datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    q_at = _to_utc(queued_at) if queued_at is not None else moment
    hb_at = _to_utc(last_heartbeat_at) if last_heartbeat_at is not None else moment

    if phase == "queued":
        pos = 1 if queue_position is None else int(queue_position)
        s_at = None
        report_status = ReportStatus.QUEUED
    else:
        pos = None
        s_at = _to_utc(started_at) if started_at is not None else q_at
        report_status = ReportStatus.IN_PROGRESS

    report = ReviewReport(
        schema_version="1.2",
        request_id=identity["request_id"],
        attempt=identity["attempt"],
        artifact_id=identity["artifact_id"],
        policy_version_id=identity["policy_version_id"],
        archive_sha256=identity["archive_sha256"],
        sequence=sequence,
        status=report_status,
        error_code="",
        engine=_default_engine(),
        progress=Progress(
            phase=phase,
            queue_position=pos,
            queued_at=q_at,
            started_at=s_at,
            last_heartbeat_at=hb_at,
            message=message
            or ("Queued for external review" if phase == "queued" else "Running review"),
        ),
    )
    return ReviewReport.model_validate(report.model_dump(mode="json"))


def build_outcome_report(
    scenario: str,
    *,
    request: ReviewRequest | Mapping[str, Any] | None = None,
    request_id: str | None = None,
    attempt: int | None = None,
    artifact_id: str | None = None,
    policy_version_id: str | None = None,
    archive_sha256: str | None = None,
    tree_sha256: str | None = None,
    archive_size_bytes: int | None = None,
    base_archive_sha256: str | None = None,
    base_tree_sha256: str | None = None,
    sequence: int = 2,
    scope: Literal["full", "incremental"] | None = None,
    runtime_targets: Sequence[RuntimeTargetRef | Mapping[str, Any]] | None = None,
    required_checks: Sequence[CheckId | str] | None = None,
    install_profile: str | None = None,
    suggested_category: str = "utility",
    finding_path: str = "main.py",
    finding_file_sha256: str | None = None,
    error_code: str | None = None,
    variant: str | None = None,
    now: datetime | None = None,
) -> ReviewReport:
    """Build one of the standard v1.2 terminal ReviewReport test vectors."""
    if scenario not in OUTCOME_SCENARIOS:
        raise ValueError(f"Unknown outcome scenario: {scenario!r}")

    identity = _extract_request_identity(
        request=request,
        request_id=request_id,
        attempt=attempt,
        artifact_id=artifact_id,
        policy_version_id=policy_version_id,
        archive_sha256=archive_sha256,
        tree_sha256=tree_sha256,
        archive_size_bytes=archive_size_bytes,
        base_archive_sha256=base_archive_sha256,
        base_tree_sha256=base_tree_sha256,
        runtime_targets=runtime_targets,
        required_checks=required_checks,
        install_profile=install_profile,
        suggested_category=suggested_category,
    )
    completed_at = _to_utc(now) if now is not None else datetime(2026, 12, 19, 12, 5, tzinfo=UTC)
    started_at = completed_at - timedelta(seconds=90)
    targets: tuple[RuntimeTargetRef, ...] = identity["runtime_targets"]
    req_checks: tuple[CheckId, ...] = identity["required_checks"]
    profile: str = identity["install_profile"]
    category: str = identity["suggested_category"]
    resolved_scope: Literal["full", "incremental"] = scope or (
        "incremental"
        if identity["base_archive_sha256"]
        and identity["base_tree_sha256"]
        and not identity["full_review_required"]
        else "full"
    )
    base_archive_for_report = (
        identity["base_archive_sha256"] if resolved_scope == "incremental" else None
    )
    base_tree_for_report = identity["base_tree_sha256"] if resolved_scope == "incremental" else None

    if scenario == "source_anomaly":
        err = error_code or "source_digest_mismatch"
        return _build_failed_report(
            identity=identity,
            sequence=sequence,
            started_at=started_at,
            completed_at=completed_at,
            error_code=err,
            archive_check_status=CheckStatus.FAILED,
            archive_reason=err,
            other_reason="source_unverified",
            source_verification=SourceVerification(
                archive_sha256="c" * 64
                if err == "source_digest_mismatch"
                else identity["archive_sha256"],
                archive_size_bytes=identity["archive_size_bytes"],
                scope="unverified",
            ),
            suggested_category=category,
            summary="Source package verification failed before analysis.",
            key_points=("Archive failed verification; no further checks were executed.",),
        )

    if scenario == "transient_service_error":
        err = error_code or "reviewer_internal_error"
        return _build_failed_report(
            identity=identity,
            sequence=sequence,
            started_at=started_at,
            completed_at=completed_at,
            error_code=err,
            archive_check_status=CheckStatus.FAILED,
            archive_reason=err,
            other_reason=err,
            source_verification=SourceVerification(
                archive_sha256=identity["archive_sha256"],
                tree_sha256=identity["tree_sha256"],
                archive_size_bytes=identity["archive_size_bytes"],
                base_archive_sha256=base_archive_for_report,
                base_tree_sha256=base_tree_for_report,
                scope=resolved_scope,
            ),
            suggested_category=category,
            summary="Reviewer encountered a transient internal error.",
            key_points=("Transient reviewer fault; safe for bounded retry.",),
        )

    checks_map: dict[tuple[CheckId, str], CheckResult] = {}
    findings: list[ReportFinding] = []
    report_status = ReportStatus.COMPLETED
    report_error = ""
    risk_level = Severity.LOW
    recommendation = Recommendation.APPROVE
    summary = "All required external review checks completed cleanly."
    key_points: list[str] = ["All deterministic and model checks passed."]

    static_meta = Meta()
    static_finding_count = 0
    triage_confidence = 0.98
    triage_suspicious = False

    if scenario == "deterministic_critical":
        static_finding_count = 1
        findings.append(
            ReportFinding(
                check_id=CheckId.STATIC_AST_GRAPH,
                rule_id="PY001",
                severity=Severity.CRITICAL,
                category="code_execution",
                message="Dynamic exec call executes untrusted payload.",
                suggestion="Remove dynamic exec usage.",
                path=finding_path,
                line_start=10,
                line_end=10,
                file_sha256=finding_file_sha256,
                evidence_excerpt="exec(payload)",
                deterministic=True,
            )
        )
        risk_level = Severity.CRITICAL
        recommendation = Recommendation.REJECT
        summary = "Deterministic critical finding blocks publication."
        key_points = ["PY001 critical code_execution finding in main.py."]

    elif scenario == "py006_confirmed":
        static_finding_count = 1
        static_meta = _meta(flow_confirmed=True, dataflow_proof="response_body_to_exec")
        findings.append(
            ReportFinding(
                check_id=CheckId.STATIC_AST_GRAPH,
                rule_id="PY006",
                severity=Severity.CRITICAL,
                category="download_and_execute",
                message="Confirmed dataflow from network response body to dynamic execution.",
                suggestion="Do not execute downloaded content.",
                path=finding_path,
                line_start=12,
                line_end=14,
                file_sha256=finding_file_sha256,
                evidence_excerpt=(
                    '{"source":"response_body","source_line":12,"sink":"execution","sink_line":14}'
                ),
                deterministic=True,
            )
        )
        risk_level = Severity.CRITICAL
        recommendation = Recommendation.REJECT
        summary = "Confirmed download-and-execute dataflow blocks publication."
        key_points = ["PY006 confirmed response_body_to_exec flow."]

    elif scenario == "py006_cooccurrence":
        static_finding_count = 1
        static_meta = _meta(flow_confirmed=False)
        findings.append(
            ReportFinding(
                check_id=CheckId.STATIC_AST_GRAPH,
                rule_id="PY006",
                severity=Severity.HIGH,
                category="download_and_execute",
                message="Network client and dynamic execution co-occur without confirmed dataflow.",
                suggestion="Inspect network and execution call sites manually.",
                path=finding_path,
                line_start=12,
                line_end=14,
                file_sha256=finding_file_sha256,
                evidence_excerpt="flow_confirmed=false; unconfirmed co-occurrence of httpx.get and eval",
                deterministic=True,
            )
        )
        risk_level = Severity.MEDIUM
        recommendation = Recommendation.MANUAL_REVIEW
        summary = "PY006 co-occurrence without dataflow proof requires manual review."
        key_points = ["PY006 co-occurrence normalized for manual review."]

    elif scenario == "ocr_optional_skip_unauthorized":
        triage_confidence = 0.55
        triage_suspicious = True
        findings.append(
            ReportFinding(
                check_id=CheckId.TRIAGE_SMALL_LLM,
                rule_id="LLM_TRIAGE",
                severity=Severity.LOW,
                category="obfuscation",
                message="Low-confidence triage requires OCR deep review before skipping.",
                path=finding_path,
                line_start=1,
                line_end=1,
                file_sha256=finding_file_sha256,
                evidence_excerpt="suspicious helper requires deeper inspection",
                deterministic=False,
                confidence=0.55,
            )
        )
        risk_level = Severity.LOW
        recommendation = Recommendation.MANUAL_REVIEW
        summary = "Optional OCR skip lacks required triage confidence."
        key_points = ["Triage confidence below threshold; OCR skip unauthorized."]

    elif scenario == "llm_unavailable_with_critical":
        static_finding_count = 1
        findings.append(
            ReportFinding(
                check_id=CheckId.STATIC_AST_GRAPH,
                rule_id="PY001",
                severity=Severity.CRITICAL,
                category="code_execution",
                message="Deterministic critical eval of external input.",
                path=finding_path,
                line_start=8,
                line_end=8,
                file_sha256=finding_file_sha256,
                evidence_excerpt="eval(user_cmd)",
                deterministic=True,
            )
        )
        report_status = ReportStatus.DEGRADED
        report_error = error_code or "llm_unavailable"
        risk_level = Severity.CRITICAL
        recommendation = Recommendation.REJECT
        summary = "LLM triage was unavailable, and a deterministic critical blocker was detected."
        key_points = ["PY001 deterministic critical finding.", "LLM triage unavailable."]

    if scenario in {"clean_pass", "ocr_optional_skip_valid"}:
        findings.append(
            ReportFinding(
                check_id=CheckId.TRIAGE_SMALL_LLM,
                rule_id="LLM_TRIAGE",
                severity=Severity.INFO,
                category="summary",
                message="No risky behavior was found in the reviewed files.",
                evidence_excerpt="clean plugin entrypoint",
                deterministic=False,
                confidence=0.98,
            )
        )

    # Populate baseline completed checks required by the request or scenario.
    if CheckId.ARCHIVE_VERIFY in req_checks:
        checks_map[(CheckId.ARCHIVE_VERIFY, "")] = ArchiveVerifyCheck(
            id=CheckId.ARCHIVE_VERIFY,
            status=CheckStatus.COMPLETED,
            duration_ms=150,
            version="archive-verify-1.0.0",
            reason="",
            evidence=ArchiveVerifyEvidence(
                scope=resolved_scope,
                archive_sha256=identity["archive_sha256"],
                tree_sha256=identity["tree_sha256"],
                archive_size_bytes=identity["archive_size_bytes"],
                base_archive_sha256=base_archive_for_report,
                base_tree_sha256=base_tree_for_report,
                changed_path_count=2 if resolved_scope == "incremental" else 0,
                changed_paths=(
                    ("main.py", "metadata.yaml") if resolved_scope == "incremental" else ()
                ),
            ),
        )

    if CheckId.STATIC_AST_GRAPH in req_checks or static_finding_count > 0:
        checks_map[(CheckId.STATIC_AST_GRAPH, "")] = StaticAstGraphCheck(
            id=CheckId.STATIC_AST_GRAPH,
            status=CheckStatus.COMPLETED,
            duration_ms=800,
            version="static-rules-v3",
            reason="",
            evidence=StaticAstGraphEvidence(
                meta=static_meta,
                static=StaticEvidence(
                    ruleset_version="py-rules-v3",
                    scanned_file_count=4,
                    finding_count=static_finding_count,
                    entrypoints=("main.py",),
                ),
                import_graph=ImportGraphEvidence(
                    tool_version="import-graph-v2",
                    complete=True,
                    node_count=6,
                    edge_count=5,
                    reachable_path_count=2,
                    unreachable_path_count=0,
                    entrypoints=("main.py",),
                ),
            ),
        )

    if CheckId.YARA_OFFLINE in req_checks:
        checks_map[(CheckId.YARA_OFFLINE, "")] = YaraOfflineCheck(
            id=CheckId.YARA_OFFLINE,
            status=CheckStatus.COMPLETED,
            duration_ms=250,
            version="yara-4.5.4",
            reason="",
            evidence=YaraOfflineEvidence(
                ruleset_version="astrbot-2026.12",
                ruleset_sha256=DEFAULT_YARA_SHA256,
                ruleset_activated_at=completed_at - timedelta(days=1),
                scanned_file_count=4,
                match_count=0,
            ),
        )

    if (CheckId.RUNTIME in req_checks or CheckId.OSV_DEPENDENCY in req_checks) and targets:
        selected_variant = variant or (
            error_code
            if error_code in {"sbom_missing", "sbom_mismatch"}
            else "runtime_target_incomplete"
        )
        for idx, target in enumerate(targets):
            rt_status = CheckStatus.COMPLETED
            rt_reason = ""
            rt_install: Literal["passed", "failed", "skipped", "timed_out"] = "passed"
            rt_smoke: Literal["passed", "failed", "skipped", "timed_out"] = "passed"
            rt_network: Literal["passed", "failed", "unknown"] = "passed"
            rt_sbom: str | None = DEFAULT_SBOM_SHA256

            dep_status = CheckStatus.COMPLETED
            dep_reason = ""
            dep_sbom: str | None = DEFAULT_SBOM_SHA256

            if scenario == "runtime_or_dep_incomplete" and idx == 0 and target.role != "shadow":
                if selected_variant == "sbom_missing":
                    dep_status = CheckStatus.DEGRADED
                    dep_reason = "sbom_missing"
                    dep_sbom = None
                    report_status = ReportStatus.DEGRADED
                    report_error = error_code or "sbom_missing"
                    recommendation = Recommendation.MANUAL_REVIEW
                    summary = "Dependency audit degraded due to missing SBOM."
                    key_points = ["SBOM missing for runtime target."]
                elif selected_variant == "sbom_mismatch":
                    dep_sbom = DEFAULT_ALT_SBOM_SHA256
                    recommendation = Recommendation.MANUAL_REVIEW
                    summary = "Runtime and dependency SBOM digests do not match."
                    key_points = ["Mismatched SBOM digest between runtime and osv_dependency."]
                else:
                    rt_status = CheckStatus.DEGRADED
                    rt_reason = error_code or "runtime_target_incomplete"
                    rt_smoke = "failed"
                    rt_network = "unknown"
                    rt_sbom = None
                    dep_status = CheckStatus.DEGRADED
                    dep_reason = "sbom_missing"
                    dep_sbom = None
                    report_status = ReportStatus.DEGRADED
                    report_error = error_code or "runtime_target_incomplete"
                    recommendation = Recommendation.MANUAL_REVIEW
                    summary = "Runtime target failed to complete all probes."
                    key_points = ["Runtime probe incomplete; routed to manual review."]

            checks_map[(CheckId.RUNTIME, target.name)] = RuntimeCheck(
                id=CheckId.RUNTIME,
                status=rt_status,
                duration_ms=45000,
                version="probe-1.4.0",
                reason=rt_reason,
                target=target,
                evidence=RuntimeEvidence(
                    meta=_meta(worker="sandbox-a"),
                    astrbot_version=target.astrbot,
                    python_version=target.python,
                    resolved_python_version=f"{target.python}.3",
                    container_image_digest=target.image_digest or DEFAULT_IMAGE_DIGEST,
                    astrbot_commit=target.astrbot_commit,
                    install=rt_install,
                    smoke=rt_smoke,
                    network=rt_network,
                    install_profile=profile,
                    smoke_profile="none",
                    violation_count=0,
                    smoke_message="" if rt_smoke == "passed" else "Smoke probe incomplete",
                    sbom_sha256=rt_sbom,
                ),
            )
            checks_map[(CheckId.OSV_DEPENDENCY, target.name)] = OsvDependencyCheck(
                id=CheckId.OSV_DEPENDENCY,
                status=dep_status,
                duration_ms=2100,
                version="osv-audit-0.9.2",
                reason=dep_reason,
                target=target,
                evidence=OsvDependencyEvidence(
                    astrbot_version=target.astrbot,
                    python_version=target.python,
                    advisory_source="osv-ecosystems-2026-12-19",
                    advisory_generated_at=completed_at - timedelta(hours=1),
                    advisory_sha256=DEFAULT_ADVISORY_SHA256,
                    sbom_sha256=dep_sbom,
                    package_count=42,
                    vulnerability_count=0,
                    denied_license_count=0,
                    dependency_conflict_count=0,
                    direct_url_count=0,
                    vcs_count=0,
                ),
            )

    if CheckId.EGRESS_OBSERVATION in req_checks:
        checks_map[(CheckId.EGRESS_OBSERVATION, "")] = EgressObservationCheck(
            id=CheckId.EGRESS_OBSERVATION,
            status=CheckStatus.COMPLETED,
            duration_ms=900,
            version="netobserve-0.3.1",
            reason="",
            evidence=EgressObservationEvidence(
                install_profile=profile,
                observed_domain_count=1,
                violation_count=0,
                event_count=1,
                events=(
                    EgressEvent(
                        event_id="evt_01",
                        phase="install",
                        host="pypi.org",
                        port=443,
                        protocol="tcp",
                        allowed=True,
                        observed_at=started_at,
                    ),
                ),
            ),
        )

    if scenario in {"llm_unavailable", "llm_unavailable_with_critical"}:
        report_status = ReportStatus.DEGRADED
        report_error = error_code or "llm_unavailable"
        if scenario == "llm_unavailable":
            recommendation = Recommendation.MANUAL_REVIEW
            summary = "Small LLM triage unavailable; deterministic checks completed."
            key_points = ["LLM triage degraded with llm_unavailable."]
        checks_map[(CheckId.TRIAGE_SMALL_LLM, "")] = TriageSmallLlmCheck(
            id=CheckId.TRIAGE_SMALL_LLM,
            status=CheckStatus.DEGRADED,
            duration_ms=500,
            version="triage-v2",
            reason=report_error,
            evidence=TriageSmallLlmEvidence(
                model="small-review-model",
                prompt_version="triage-prompt-v2",
                deterministic=False,
            ),
        )
    elif CheckId.TRIAGE_SMALL_LLM in req_checks or scenario in {
        "ocr_optional_skip_valid",
        "ocr_optional_skip_unauthorized",
    }:
        checks_map[(CheckId.TRIAGE_SMALL_LLM, "")] = TriageSmallLlmCheck(
            id=CheckId.TRIAGE_SMALL_LLM,
            status=CheckStatus.COMPLETED,
            duration_ms=1400,
            version="triage-v2",
            reason="",
            evidence=TriageSmallLlmEvidence(
                meta=_meta(confidence=triage_confidence, suspicious=triage_suspicious),
                model="small-review-model",
                prompt_version="triage-prompt-v2",
                deterministic=False,
                input_tokens=1200,
                output_tokens=180,
                cost_microusd=40,
                truncated=False,
            ),
        )

    if scenario == "ocr_partial":
        ocr_err = error_code or "ocr_partial"
        report_status = ReportStatus.DEGRADED
        report_error = ocr_err
        recommendation = Recommendation.MANUAL_REVIEW
        summary = "OCR deep review completed only partially."
        key_points = [f"OCR deep review degraded ({ocr_err})."]
        checks_map[(CheckId.OCR_DEEP_REVIEW, "")] = OcrDeepReviewCheck(
            id=CheckId.OCR_DEEP_REVIEW,
            status=CheckStatus.DEGRADED,
            duration_ms=12000,
            version="ocr-v1",
            reason=ocr_err,
            evidence=OcrDeepReviewEvidence(
                model="ocr-review-model",
                prompt_version="ocr-prompt-v1",
                deterministic=False,
                command="review",
                input_tokens=15000,
                output_tokens=2000,
                expected_files=4,
                reviewed_files=2,
                partial=(ocr_err != "ocr_budget_exhausted"),
                budget_exhausted=(ocr_err == "ocr_budget_exhausted"),
            ),
        )
    elif scenario in {"ocr_optional_skip_valid", "ocr_optional_skip_unauthorized"}:
        checks_map[(CheckId.OCR_DEEP_REVIEW, "")] = OcrDeepReviewCheck(
            id=CheckId.OCR_DEEP_REVIEW,
            status=CheckStatus.SKIPPED,
            duration_ms=0,
            version="not-executed",
            reason="ocr_not_warranted",
            evidence=OcrDeepReviewEvidence(),
        )
    elif CheckId.OCR_DEEP_REVIEW in req_checks:
        if scenario in {"llm_unavailable", "llm_unavailable_with_critical"}:
            checks_map[(CheckId.OCR_DEEP_REVIEW, "")] = OcrDeepReviewCheck(
                id=CheckId.OCR_DEEP_REVIEW,
                status=CheckStatus.DEGRADED,
                duration_ms=0,
                version="ocr-v1",
                reason="llm_unavailable",
                evidence=OcrDeepReviewEvidence(
                    model="ocr-review-model",
                    prompt_version="ocr-prompt-v1",
                    deterministic=False,
                ),
            )
        else:
            checks_map[(CheckId.OCR_DEEP_REVIEW, "")] = OcrDeepReviewCheck(
                id=CheckId.OCR_DEEP_REVIEW,
                status=CheckStatus.COMPLETED,
                duration_ms=3200,
                version="ocr-v1",
                reason="",
                evidence=OcrDeepReviewEvidence(
                    model="ocr-review-model",
                    prompt_version="ocr-prompt-v1",
                    deterministic=False,
                    command="review",
                    input_tokens=3000,
                    output_tokens=400,
                    expected_files=2,
                    reviewed_files=2,
                    partial=False,
                    budget_exhausted=False,
                ),
            )
    else:
        ocr_reason = (
            "llm_unavailable"
            if scenario in {"llm_unavailable", "llm_unavailable_with_critical"}
            else "ocr_not_warranted"
        )
        checks_map[(CheckId.OCR_DEEP_REVIEW, "")] = OcrDeepReviewCheck(
            id=CheckId.OCR_DEEP_REVIEW,
            status=CheckStatus.SKIPPED,
            duration_ms=0,
            version="not-executed",
            reason=ocr_reason,
            evidence=OcrDeepReviewEvidence(),
        )

    ordered_checks = tuple(checks_map.values())
    coverage = _build_coverage(req_checks, ordered_checks)
    report = ReviewReport(
        schema_version="1.2",
        request_id=identity["request_id"],
        attempt=identity["attempt"],
        artifact_id=identity["artifact_id"],
        policy_version_id=identity["policy_version_id"],
        archive_sha256=identity["archive_sha256"],
        sequence=sequence,
        status=report_status,
        error_code=report_error,
        engine=_default_engine(),
        started_at=started_at,
        completed_at=completed_at,
        source_verification=SourceVerification(
            archive_sha256=identity["archive_sha256"],
            tree_sha256=identity["tree_sha256"],
            archive_size_bytes=identity["archive_size_bytes"],
            base_archive_sha256=base_archive_for_report,
            base_tree_sha256=base_tree_for_report,
            scope=resolved_scope,
        ),
        checks=ordered_checks,
        coverage=coverage,
        findings=tuple(findings),
        suggested_category=category,
        risk_level=risk_level,
        recommendation=recommendation,
        summary=summary,
        key_points=tuple(key_points),
    )
    return ReviewReport.model_validate(report.model_dump(mode="json"))


def _build_failed_report(
    *,
    identity: dict[str, Any],
    sequence: int,
    started_at: datetime,
    completed_at: datetime,
    error_code: str,
    archive_check_status: CheckStatus,
    archive_reason: str,
    other_reason: str,
    source_verification: SourceVerification,
    suggested_category: str,
    summary: str,
    key_points: tuple[str, ...],
) -> ReviewReport:
    req_checks: tuple[CheckId, ...] = identity["required_checks"]
    targets: tuple[RuntimeTargetRef, ...] = identity["runtime_targets"]
    profile: str = identity["install_profile"]

    checks: list[CheckResult] = []
    if CheckId.ARCHIVE_VERIFY in req_checks:
        checks.append(
            ArchiveVerifyCheck(
                id=CheckId.ARCHIVE_VERIFY,
                status=archive_check_status,
                duration_ms=100,
                version="archive-verify-1.0.0",
                reason=archive_reason,
                evidence=ArchiveVerifyEvidence(
                    scope="unverified",
                    archive_sha256=source_verification.archive_sha256,
                ),
            )
        )
    if CheckId.STATIC_AST_GRAPH in req_checks:
        checks.append(
            StaticAstGraphCheck(
                id=CheckId.STATIC_AST_GRAPH,
                status=CheckStatus.SKIPPED,
                duration_ms=0,
                version="not-executed",
                reason=other_reason,
                evidence=StaticAstGraphEvidence(
                    static=StaticEvidence(ruleset_version="py-rules-v3"),
                    import_graph=ImportGraphEvidence(tool_version="import-graph-v2"),
                ),
            )
        )
    if CheckId.YARA_OFFLINE in req_checks:
        checks.append(
            YaraOfflineCheck(
                id=CheckId.YARA_OFFLINE,
                status=CheckStatus.SKIPPED,
                duration_ms=0,
                version="not-executed",
                reason=other_reason,
                evidence=YaraOfflineEvidence(),
            )
        )
    if (CheckId.RUNTIME in req_checks or CheckId.OSV_DEPENDENCY in req_checks) and targets:
        for target in targets:
            checks.append(
                RuntimeCheck(
                    id=CheckId.RUNTIME,
                    status=CheckStatus.SKIPPED,
                    duration_ms=0,
                    version="not-executed",
                    reason=other_reason,
                    target=target,
                    evidence=RuntimeEvidence(install="skipped", smoke="skipped", network="unknown"),
                )
            )
            checks.append(
                OsvDependencyCheck(
                    id=CheckId.OSV_DEPENDENCY,
                    status=CheckStatus.SKIPPED,
                    duration_ms=0,
                    version="not-executed",
                    reason=other_reason,
                    target=target,
                    evidence=OsvDependencyEvidence(),
                )
            )
    if CheckId.EGRESS_OBSERVATION in req_checks:
        checks.append(
            EgressObservationCheck(
                id=CheckId.EGRESS_OBSERVATION,
                status=CheckStatus.SKIPPED,
                duration_ms=0,
                version="not-executed",
                reason=other_reason,
                evidence=EgressObservationEvidence(install_profile=profile, events=()),
            )
        )
    if CheckId.TRIAGE_SMALL_LLM in req_checks:
        checks.append(
            TriageSmallLlmCheck(
                id=CheckId.TRIAGE_SMALL_LLM,
                status=CheckStatus.SKIPPED,
                duration_ms=0,
                version="not-executed",
                reason=other_reason,
                evidence=TriageSmallLlmEvidence(),
            )
        )
    if CheckId.OCR_DEEP_REVIEW in req_checks:
        checks.append(
            OcrDeepReviewCheck(
                id=CheckId.OCR_DEEP_REVIEW,
                status=CheckStatus.SKIPPED,
                duration_ms=0,
                version="not-executed",
                reason=other_reason,
                evidence=OcrDeepReviewEvidence(),
            )
        )

    ordered = tuple(checks)
    coverage = _build_coverage(req_checks, ordered)
    report = ReviewReport(
        schema_version="1.2",
        request_id=identity["request_id"],
        attempt=identity["attempt"],
        artifact_id=identity["artifact_id"],
        policy_version_id=identity["policy_version_id"],
        archive_sha256=identity["archive_sha256"],
        sequence=sequence,
        status=ReportStatus.FAILED,
        error_code=error_code,
        engine=_default_engine(),
        started_at=started_at,
        completed_at=completed_at,
        source_verification=source_verification,
        checks=ordered,
        coverage=coverage,
        findings=(),
        suggested_category=suggested_category,
        risk_level=Severity.HIGH,
        recommendation=Recommendation.MANUAL_REVIEW,
        summary=summary,
        key_points=key_points,
    )
    return ReviewReport.model_validate(report.model_dump(mode="json"))


def _build_coverage(
    required_checks: Sequence[CheckId],
    checks: Sequence[CheckResult],
) -> ReportCoverage:
    order = (
        CheckStatus.FAILED,
        CheckStatus.BLOCKED,
        CheckStatus.DEGRADED,
        CheckStatus.SKIPPED,
        CheckStatus.COMPLETED,
    )
    worst: dict[CheckId, CheckStatus] = {}
    target_checks: dict[RuntimeTargetRef, dict[CheckId, CheckStatus]] = {}

    for check in checks:
        if check.id not in worst or order.index(check.status) < order.index(worst[check.id]):
            worst[check.id] = check.status
        if isinstance(check, (RuntimeCheck, OsvDependencyCheck)):
            target_checks.setdefault(check.target, {})[check.id] = check.status

    buckets: dict[CheckStatus, list[CheckId]] = {status: [] for status in CheckStatus}
    for check_id, status in worst.items():
        buckets[status].append(check_id)

    req_tuple = tuple(required_checks)
    complete = set(req_tuple) <= set(buckets[CheckStatus.COMPLETED])
    targets = tuple(
        TargetCoverage(target=target, checks=status_map)
        for target, status_map in target_checks.items()
    )
    return ReportCoverage(
        required_checks=req_tuple,
        completed=tuple(buckets[CheckStatus.COMPLETED]),
        blocked=tuple(buckets[CheckStatus.BLOCKED]),
        skipped=tuple(buckets[CheckStatus.SKIPPED]),
        degraded=tuple(buckets[CheckStatus.DEGRADED]),
        failed=tuple(buckets[CheckStatus.FAILED]),
        complete=complete,
        targets=targets,
    )


def _extract_request_identity(
    *,
    request: ReviewRequest | Mapping[str, Any] | None,
    request_id: str | None,
    attempt: int | None,
    artifact_id: str | None,
    policy_version_id: str | None,
    archive_sha256: str | None,
    tree_sha256: str | None = None,
    archive_size_bytes: int | None = None,
    base_archive_sha256: str | None = None,
    base_tree_sha256: str | None = None,
    runtime_targets: Sequence[RuntimeTargetRef | Mapping[str, Any]] | None = None,
    required_checks: Sequence[CheckId | str] | None = None,
    install_profile: str | None = None,
    suggested_category: str = "utility",
) -> dict[str, Any]:
    req_model: ReviewRequest | None = None
    if isinstance(request, ReviewRequest):
        req_model = request
    elif isinstance(request, Mapping):
        req_model = ReviewRequest.model_validate(dict(request))

    default_target = RuntimeTargetRef(
        name="runtime:4.26.6:python-3.12",
        role="fixed",
        astrbot="4.26.6",
        python="3.12",
        image_digest="",
        astrbot_commit=ASTRBOT_4266_SOURCE_COMMIT,
    )
    default_checks = (
        CheckId.ARCHIVE_VERIFY,
        CheckId.STATIC_AST_GRAPH,
        CheckId.YARA_OFFLINE,
        CheckId.RUNTIME,
        CheckId.OSV_DEPENDENCY,
        CheckId.EGRESS_OBSERVATION,
        CheckId.TRIAGE_SMALL_LLM,
    )

    if req_model is not None:
        raw_targets = (
            runtime_targets
            if runtime_targets is not None
            else req_model.technical_context.runtime_targets
        )
        raw_checks = (
            required_checks
            if required_checks is not None
            else req_model.technical_context.required_checks
        )
        resolved_profile = (
            install_profile
            or req_model.technical_context.egress_observation.install_profile
            or "pypi-only-v1"
        )
        allowed = req_model.technical_context.allowed_categories
        resolved_category = suggested_category if suggested_category in allowed else allowed[0]
        return {
            "request_id": request_id or req_model.request_id,
            "attempt": attempt if attempt is not None else req_model.attempt,
            "artifact_id": artifact_id or req_model.artifact_id,
            "policy_version_id": policy_version_id or req_model.policy_version_id,
            "archive_sha256": archive_sha256 or req_model.source.archive_sha256,
            "tree_sha256": tree_sha256 or req_model.source.tree_sha256,
            "archive_size_bytes": archive_size_bytes or req_model.source.archive_size_bytes,
            "base_archive_sha256": (
                base_archive_sha256
                if base_archive_sha256 is not None
                else (req_model.base_source.archive_sha256 if req_model.base_source else None)
            ),
            "base_tree_sha256": (
                base_tree_sha256
                if base_tree_sha256 is not None
                else (req_model.base_source.tree_sha256 if req_model.base_source else None)
            ),
            "full_review_required": req_model.technical_context.full_review_required,
            "runtime_targets": tuple(_as_target_ref(item) for item in raw_targets),
            "required_checks": tuple(CheckId(item) for item in raw_checks),
            "install_profile": resolved_profile,
            "suggested_category": resolved_category,
        }

    raw_targets = runtime_targets if runtime_targets is not None else (default_target,)
    raw_checks = required_checks if required_checks is not None else default_checks
    return {
        "request_id": request_id or "xrv_test_01",
        "attempt": attempt if attempt is not None else 1,
        "artifact_id": artifact_id or "art_test_01",
        "policy_version_id": policy_version_id or "pol_test_01",
        "archive_sha256": archive_sha256 or ("a" * 64),
        "tree_sha256": tree_sha256 or ("b" * 64),
        "archive_size_bytes": archive_size_bytes or 1024,
        "base_archive_sha256": base_archive_sha256,
        "base_tree_sha256": base_tree_sha256,
        "full_review_required": False,
        "runtime_targets": tuple(_as_target_ref(item) for item in raw_targets),
        "required_checks": tuple(CheckId(item) for item in raw_checks),
        "install_profile": install_profile or "pypi-only-v1",
        "suggested_category": suggested_category,
    }


def _as_target_ref(value: RuntimeTargetRef | Mapping[str, Any]) -> RuntimeTargetRef:
    if isinstance(value, RuntimeTargetRef):
        return value
    return RuntimeTargetRef.model_validate(dict(value))


def _default_engine() -> Engine:
    return Engine(
        name="astrbot-external-reviewer",
        version="1.2.0",
        snapshot=EngineSnapshot(meta=_meta(image="reviewer-1.2.0")),
    )


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _format_iso_ts(value: datetime | str) -> str:
    if isinstance(value, str):
        return value
    return _to_utc(value).isoformat().replace("+00:00", "Z")


def _normalize_hook(hook: Any) -> tuple[str, Any]:
    if isinstance(hook, tuple) and len(hook) == 2:
        return str(hook[0]), hook[1]
    if isinstance(hook, str):
        return hook, None
    raise ValueError(f"Unsupported dispatch hook: {hook!r}")


def _invoke_builder(
    builder: Any,
    dispatch_req: ReviewRequest,
    accepted: ReviewRequestAccepted,
) -> Any:
    if not callable(builder):
        return builder
    sig = inspect.signature(builder)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if has_varargs or len(positional) >= 2:
        return builder(dispatch_req, accepted)
    if len(positional) == 1:
        return builder(dispatch_req)
    return builder()


class _PeerError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message

    def to_response(self) -> JSONResponse:
        return _error_response(self.status_code, self.error_code, self.message)


def _error_response(
    status_code: int,
    error_code: str,
    message: str,
    *,
    retry_after_seconds: int | None = None,
) -> JSONResponse:
    headers = dict(PRIVATE_NO_STORE_HEADERS)
    if retry_after_seconds is not None:
        headers["Retry-After"] = str(retry_after_seconds)
    payload = ProtocolError(
        error_code=error_code[:96] or "external_review_error",
        message=message[:500],
        retry_after_seconds=retry_after_seconds,
    )
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(mode="json", exclude_none=True),
        headers=headers,
    )


__all__ = [
    "ControllableClock",
    "LiveMarketServer",
    "LocalExternalReviewPeer",
    "OUTCOME_SCENARIOS",
    "TestKeyPair",
    "build_outcome_report",
    "build_progress_report",
    "generate_test_keypair",
]
