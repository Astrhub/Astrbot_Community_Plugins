"""External Review Protocol v1.2 client, request signing, and internal endpoints."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from ..config import ExternalReviewSettings
from .external_review_contract import (
    CheckId,
    DEFAULT_OCR_MAX_TOKENS_BUDGET,
    DISPATCH_PATH,
    HEADER_IDEMPOTENCY_KEY,
    MARKET_SENDER,
    MAX_ARCHIVE_BYTES,
    MAX_DISPATCH_BYTES,
    MAX_HEARTBEAT_BYTES,
    MAX_REPORT_BYTES,
    NONCE_TTL_SECONDS,
    ProtocolError,
    ArchiveSource,
    BaseArchiveSource,
    CallbackResult,
    EgressObservationPolicy,
    OcrPolicy,
    PluginMetadata,
    ReviewHeaders,
    ReviewReport,
    ReviewRequest,
    ReviewRequestAccepted,
    ReviewerHeartbeat,
    ReviewerHeartbeatResult,
    RuntimeSelection,
    RuntimeTargetRef,
    TERMINAL_REPORT_STATUSES,
    TechnicalContext,
    TimeLimits,
    archive_download_path,
    body_sha256,
    callback_idempotency_key,
    canonical_json_bytes,
    dispatch_idempotency_key,
    heartbeat_idempotency_key,
    request_status_path,
)
from .external_review_evidence import (
    MaterializedReviewEvidence,
    heartbeat_to_worker_payload,
    materialize_review_report,
    project_external_review_status,
)
from .external_review_signing import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
    NonceConsumer,
    NonceStoreUnavailable,
    SignatureError,
    build_headers,
    generate_nonce,
    load_private_key,
    load_public_key,
    unix_timestamp,
    verify_request,
)
from .metadata_runtime import MINIMUM_STAGE, SHADOW_STAGE, precheck_selection
from .models import TERMINAL_REVIEW_STATUSES, new_domain_id
from .policy import ReviewPolicyStage, ReviewPolicyV1, parse_review_policy
from .runner_contract import ASTRBOT_4266_SOURCE_COMMIT
from .storage import ArtifactStorageError

PRIVATE_NO_STORE_HEADERS = {"Cache-Control": "private, no-store"}

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
_TERMINAL_REVIEW_STATUS_VALUES = frozenset(status.value for status in TERMINAL_REVIEW_STATUSES)


class ExternalReviewProtocolError(Exception):
    """Protocol-level HTTP error rendered as ProtocolError with private, no-store headers."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        message: str,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.error_code = str(error_code)
        self.message = str(message)
        self.retry_after_seconds = retry_after_seconds

    def to_protocol_error(self) -> ProtocolError:
        return ProtocolError(
            error_code=self.error_code[:96] or "external_review_error",
            message=self.message[:500],
            retry_after_seconds=self.retry_after_seconds,
        )

    def to_response(self) -> JSONResponse:
        headers = dict(PRIVATE_NO_STORE_HEADERS)
        if self.retry_after_seconds is not None:
            headers["Retry-After"] = str(self.retry_after_seconds)
        return JSONResponse(
            status_code=self.status_code,
            content=self.to_protocol_error().model_dump(mode="json", exclude_none=True),
            headers=headers,
        )


@dataclass(frozen=True, slots=True)
class ExternalReviewKeyRing:
    private_key: Ed25519PrivateKey | None
    key_id: str
    senders: dict[str, dict[str, Ed25519PublicKey]]

    @classmethod
    def from_settings(cls, settings: ExternalReviewSettings) -> ExternalReviewKeyRing:
        private_material = settings.signing_private_key or settings.signing_private_key_path
        private_key = load_private_key(private_material) if private_material else None
        senders: dict[str, dict[str, Ed25519PublicKey]] = {}
        for reviewer_id, keys in settings.peer_public_keys.items():
            senders[reviewer_id] = {
                kid: load_public_key(material) for kid, material in keys.items()
            }
        return cls(
            private_key=private_key,
            key_id=settings.signing_key_id,
            senders=senders,
        )

    def public_keys_for(self, sender: str) -> dict[str, Ed25519PublicKey]:
        return dict(self.senders.get(sender) or {})


def build_redis_nonce_store(
    redis_client: Any,
    *,
    ttl_seconds: int = NONCE_TTL_SECONDS,
) -> NonceConsumer:
    """Create an atomic Redis nonce consumer without any in-memory fallback."""

    async def consume_nonce(sender: str, key_id: str, nonce: str) -> bool:
        if redis_client is None:
            raise NonceStoreUnavailable("Redis client is not configured")
        key = f"review:nonce:{sender}:{key_id}:{nonce}"
        try:
            stored = await redis_client.set(key, "1", nx=True, ex=int(ttl_seconds))
        except Exception as exc:
            raise NonceStoreUnavailable("Redis nonce store failed") from exc
        return bool(stored)

    return consume_nonce


async def verify_signed_http_request(
    request: Request,
    raw_body: bytes,
    *,
    settings: ExternalReviewSettings,
    redis_client: Any,
    now: datetime | None = None,
) -> ReviewHeaders:
    """Verify query emptiness, Ed25519 request signature, and Redis nonce uniqueness."""
    if request.query_params:
        raise ExternalReviewProtocolError(
            400,
            "unexpected_query",
            "Query parameters are not allowed on external review endpoints",
        )
    key_ring = ExternalReviewKeyRing.from_settings(settings)
    consume_nonce = build_redis_nonce_store(redis_client, ttl_seconds=NONCE_TTL_SECONDS)
    try:
        return await verify_request(
            headers=request.headers,
            method=request.method,
            path=request.url.path,
            body=raw_body,
            senders=key_ring.senders,
            consume_nonce=consume_nonce,
            now=now,
        )
    except SignatureError as exc:
        raise ExternalReviewProtocolError(401, exc.code, str(exc)) from exc
    except NonceStoreUnavailable as exc:
        raise ExternalReviewProtocolError(
            503,
            "external_review_unavailable",
            "Nonce store is unavailable",
        ) from exc


async def verify_reconcile_report_response(
    headers: Mapping[str, str],
    raw_body: bytes,
    *,
    settings: ExternalReviewSettings,
    expected_sender: str,
    redis_client: Any,
    now: datetime | None = None,
) -> ReviewHeaders:
    """Verify a reconciled ReviewReport payload signed for POST callback_path."""
    key_ring = ExternalReviewKeyRing.from_settings(settings)
    allowed_senders = (
        {expected_sender: key_ring.senders[expected_sender]}
        if expected_sender in key_ring.senders
        else {}
    )
    consume_nonce = build_redis_nonce_store(redis_client, ttl_seconds=NONCE_TTL_SECONDS)
    try:
        return await verify_request(
            headers=headers,
            method="POST",
            path=settings.callback_path,
            body=raw_body,
            senders=allowed_senders,
            consume_nonce=consume_nonce,
            now=now,
        )
    except SignatureError as exc:
        raise ExternalReviewProtocolError(401, exc.code, str(exc)) from exc
    except NonceStoreUnavailable as exc:
        raise ExternalReviewProtocolError(
            503,
            "external_review_unavailable",
            "Nonce store is unavailable",
        ) from exc


def build_external_review_request_record(
    *,
    artifact: Mapping[str, Any],
    plugin: Mapping[str, Any],
    precheck_run: Mapping[str, Any],
    policy_row: Mapping[str, Any],
    base_artifact: Mapping[str, Any] | None,
    settings: ExternalReviewSettings,
    full_review_required: bool = False,
    attempt: int = 1,
    request_id: str | None = None,
    deadline_at: datetime | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a v1.2 dispatch payload and DB record for external_review_requests."""
    moment = _utc_dt(now) or datetime.now(UTC)
    req_id = request_id or new_domain_id("xrv")
    effective_deadline = (
        _utc_dt(deadline_at)
        if deadline_at is not None
        else moment + timedelta(seconds=settings.total_deadline_seconds)
    )
    assert effective_deadline is not None
    queue_deadline_at = min(
        moment + timedelta(seconds=settings.queue_timeout_seconds),
        effective_deadline,
    )
    if queue_deadline_at < moment:
        queue_deadline_at = moment

    artifact_id = str(artifact["id"])
    policy_version_id = str(policy_row.get("id") or artifact.get("policy_version_id") or "")
    policy = parse_review_policy(policy_row.get("policy") or {})

    precheck_raw = (
        precheck_run.get("raw_result")
        if isinstance(precheck_run.get("raw_result"), Mapping)
        else {}
    )
    raw_meta = (
        precheck_raw.get("metadata") if isinstance(precheck_raw.get("metadata"), Mapping) else {}
    )
    selection_raw = (
        precheck_raw.get("runtime_selection")
        if isinstance(precheck_raw.get("runtime_selection"), Mapping)
        else None
    )

    plugin_id = str(
        plugin.get("name")
        or artifact.get("plugin_name")
        or artifact.get("plugin_id")
        or raw_meta.get("name")
        or ""
    )
    version = str(artifact.get("version") or raw_meta.get("version") or "0.0.0")
    normalized_version = str(artifact.get("normalized_version") or version)

    archive_sha256 = str(artifact.get("archive_sha256") or "").lower()
    tree_sha256 = str(artifact.get("tree_sha256") or "").lower()
    size_bytes = int(artifact.get("size_bytes") or 0)

    source = ArchiveSource(
        type="market_archive",
        download_path=archive_download_path(req_id, archive_sha256),
        archive_sha256=archive_sha256,
        tree_sha256=tree_sha256,
        archive_size_bytes=size_bytes,
    )

    base_source, base_snapshot = _resolve_base_source(
        request_id=req_id,
        current_archive_sha256=archive_sha256,
        current_artifact_id=artifact_id,
        current_plugin_id=str(artifact.get("plugin_id") or ""),
        base_artifact=base_artifact,
    )
    source_snapshot: dict[str, Any] = {
        "artifact_id": artifact_id,
        "quarantine_key": str(artifact.get("quarantine_key") or ""),
        "archive_sha256": archive_sha256,
        "tree_sha256": tree_sha256,
        "size_bytes": size_bytes,
        "base": base_snapshot,
    }

    runtime_targets, runtime_selection = _build_runtime_context(policy, selection_raw)
    required_checks = _build_required_checks(policy, runtime_targets)
    allowed_categories = tuple(cat.value for cat in policy.category.allowed_categories)
    raw_category = str(raw_meta.get("category") or "").strip()
    category_explicit = plugin.get("category_explicit") is True
    if not raw_category and category_explicit:
        raw_category = str(plugin.get("category") or "").strip()

    ocr_mode = policy.ocr.mode if policy.ocr is not None else "disabled"
    ocr_min_skip = policy.ocr.min_skip_confidence if policy.ocr is not None else 0.95
    egress_enabled = bool(
        (policy.egress_observation is not None and policy.egress_observation.enabled)
        or CheckId.EGRESS_OBSERVATION in required_checks
    )

    technical_context = TechnicalContext(
        runtime_targets=runtime_targets,
        runtime_selection=runtime_selection,
        required_checks=required_checks,
        full_review_required=full_review_required or base_source is None,
        allowed_categories=allowed_categories,
        ocr_policy=OcrPolicy(
            mode=ocr_mode,
            max_tokens_budget=(
                policy.ocr.max_tokens_budget
                if policy.ocr is not None and policy.ocr.max_tokens_budget is not None
                else DEFAULT_OCR_MAX_TOKENS_BUDGET
            ),
            min_skip_confidence=ocr_min_skip,
        ),
        egress_observation=EgressObservationPolicy(
            enabled=egress_enabled,
            install_profile=policy.network_profiles.install if egress_enabled else "",
            smoke_profile="none",
            on_unverified=policy.network_profiles.on_unverified.value,
        ),
        declared_egress_domains=_extract_declared_domains(raw_meta),
        time_limits=TimeLimits(
            queue_timeout_seconds=settings.queue_timeout_seconds,
            execution_timeout_seconds=settings.execution_timeout_seconds,
            heartbeat_interval_seconds=settings.heartbeat_interval_seconds,
            heartbeat_stale_seconds=settings.heartbeat_stale_seconds,
            deadline_at=effective_deadline,
        ),
    )

    is_zip_upload = plugin.get("hosting_mode") == "zip" or (
        artifact.get("source_type") == "upload" and not str(artifact.get("source_repo") or "")
    )
    metadata = PluginMetadata(
        name=plugin_id,
        display_name=str(raw_meta.get("display_name") or plugin.get("display_name") or "")[:120],
        desc=str(raw_meta.get("desc") or plugin.get("desc") or "")[:500],
        version=version,
        author=str(raw_meta.get("author") or plugin.get("author") or "")[:120],
        repo=(
            ""
            if is_zip_upload
            else str(
                raw_meta.get("repo") or plugin.get("repo") or artifact.get("source_repo") or ""
            )[:500]
        ),
        astrbot_version=(
            str(raw_meta.get("astrbot_version") or "")[:128]
            if isinstance(raw_meta.get("astrbot_version"), str)
            else ""
        ),
        tags=_normalize_tags(raw_meta.get("tags") or plugin.get("tags")),
        category=raw_category[:32],
    )

    dispatch_model = ReviewRequest(
        schema_version="1.2",
        request_id=req_id,
        attempt=attempt,
        artifact_id=artifact_id,
        policy_version_id=policy_version_id,
        plugin_id=plugin_id,
        version=version,
        normalized_version=normalized_version,
        origin_kind=_origin_kind(artifact),
        metadata=metadata,
        technical_context=technical_context,
        callback_url=settings.callback_url,
        source=source,
        base_source=base_source,
    )
    request_body = canonical_json_bytes(dispatch_model)
    if len(request_body) > MAX_DISPATCH_BYTES:
        raise ValueError("external_review_dispatch_too_large")

    target_snapshot = technical_context.model_dump(mode="json")
    target_snapshot["max_attempts"] = settings.max_attempts
    return {
        "request_id": req_id,
        "artifact_id": artifact_id,
        "attempt": attempt,
        "reviewer_id": settings.reviewer_id,
        "policy_version_id": policy_version_id,
        "source_snapshot": source_snapshot,
        "target_snapshot": target_snapshot,
        "request_body": request_body,
        "request_sha256": body_sha256(request_body),
        "phase": "pending_dispatch",
        "queue_deadline_at": queue_deadline_at,
        "deadline_at": effective_deadline,
    }


def build_retry_request(
    row: Mapping[str, Any], evidence: MaterializedReviewEvidence, now: datetime
) -> dict[str, Any] | None:
    """Rebind only request identity and download paths, preserving the original dispatch."""
    deadline = _utc_dt(row.get("deadline_at"))
    max_attempts = row["target_snapshot"].get("max_attempts", 2)
    if (
        row["request_state"] != "active"
        or not evidence.retryable_failure
        or row["attempt"] >= max_attempts
        or deadline is None
        or now >= deadline
    ):
        return None

    request_id = new_domain_id("xrv")
    try:
        previous = ReviewRequest.model_validate_json(bytes(row["request_body"]))
        data = previous.model_dump(mode="json")
        data.update(request_id=request_id, attempt=row["attempt"] + 1)
        for name in ("source", "base_source"):
            source = data.get(name)
            if source:
                source["download_path"] = archive_download_path(
                    request_id, source["archive_sha256"]
                )
        request = ReviewRequest.model_validate(data)
    except ValidationError as exc:
        raise ExternalReviewProtocolError(
            409, "external_review_conflict", "Invalid persisted dispatch snapshot"
        ) from exc
    body = canonical_json_bytes(request)
    if len(body) > MAX_DISPATCH_BYTES:
        return None
    limits = request.technical_context.time_limits
    return {
        "request_id": request_id,
        "attempt": request.attempt,
        "reviewer_id": row["reviewer_id"],
        "source_snapshot": row["source_snapshot"],
        "target_snapshot": {
            **request.technical_context.model_dump(mode="json"),
            "max_attempts": max_attempts,
        },
        "request_body": body,
        "request_sha256": body_sha256(body),
        "queue_deadline_at": min(now + timedelta(seconds=limits.queue_timeout_seconds), deadline),
        "superseded_reason": evidence.retry_reason,
    }


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    status: Literal["accepted", "rate_limited", "conflict", "transient_error"]
    external_job_id: str = ""
    retry_after_seconds: int | None = None
    error_code: str = ""
    message: str = ""


@dataclass(frozen=True, slots=True)
class ReconcileOutcome:
    status: Literal["report", "not_found", "rate_limited", "transient_error"]
    headers: dict[str, str] = field(default_factory=dict)
    raw_body: bytes = b""
    retry_after_seconds: int | None = None
    error_code: str = ""
    message: str = ""


class ExternalReviewClient:
    """Signed HTTP client for dispatching reviews and reconciling request status."""

    def __init__(
        self,
        settings: ExternalReviewSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._key_ring = ExternalReviewKeyRing.from_settings(settings)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._client = httpx.AsyncClient(
            base_url=settings.endpoint,
            follow_redirects=False,
            timeout=settings.http_timeout_seconds,
            transport=transport,
            trust_env=False,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def dispatch_review(self, request_row: Mapping[str, Any]) -> DispatchOutcome:
        request_id = str(request_row["request_id"])
        attempt = int(request_row["attempt"])
        raw_body = bytes(request_row["request_body"])
        headers = self._signed_headers(method="POST", path=DISPATCH_PATH, body=raw_body)
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json"
        headers[HEADER_IDEMPOTENCY_KEY] = dispatch_idempotency_key(request_id, attempt)

        try:
            response = await self._client.post(DISPATCH_PATH, content=raw_body, headers=headers)
        except (httpx.HTTPError, TimeoutError) as exc:
            return DispatchOutcome(
                status="transient_error",
                error_code="external_review_http_error",
                message=str(exc)[:500],
            )

        if response.status_code == 202:
            try:
                accepted = ReviewRequestAccepted.model_validate_json(response.content)
            except ValidationError as exc:
                return DispatchOutcome(
                    status="transient_error",
                    error_code="external_review_response_invalid",
                    message=str(exc)[:500],
                )
            if accepted.request_id != request_id or accepted.attempt != attempt:
                return DispatchOutcome(
                    status="conflict",
                    error_code="external_review_conflict",
                    message="Accepted request identity does not match dispatched request",
                )
            return DispatchOutcome(
                status="accepted",
                external_job_id=accepted.external_job_id,
            )

        proto = _parse_protocol_error(response)
        if response.status_code == 429:
            retry_after = _parse_retry_after(response, proto)
            return DispatchOutcome(
                status="rate_limited",
                retry_after_seconds=retry_after,
                error_code=proto.error_code if proto else "rate_limited",
                message=proto.message if proto else "Reviewer queue is full",
            )
        if response.status_code == 409:
            return DispatchOutcome(
                status="conflict",
                error_code=proto.error_code if proto else "external_review_conflict",
                message=proto.message if proto else "Dispatch conflicted with existing job",
            )
        return DispatchOutcome(
            status="transient_error",
            error_code=proto.error_code if proto else f"http_{response.status_code}",
            message=proto.message if proto else f"Unexpected status {response.status_code}",
        )

    async def reconcile_review(self, request_id: str) -> ReconcileOutcome:
        path = request_status_path(request_id)
        headers = self._signed_headers(method="GET", path=path, body=b"")
        headers["Accept"] = "application/json"

        try:
            response = await self._client.get(path, headers=headers)
        except (httpx.HTTPError, TimeoutError) as exc:
            return ReconcileOutcome(
                status="transient_error",
                error_code="external_review_http_error",
                message=str(exc)[:500],
            )

        if response.status_code == 200:
            max_bytes = min(self._settings.callback_max_bytes, MAX_REPORT_BYTES)
            if len(response.content) > max_bytes:
                return ReconcileOutcome(
                    status="transient_error",
                    error_code="external_review_payload_too_large",
                    message="Reconciled report exceeds maximum allowed size",
                )
            return ReconcileOutcome(
                status="report",
                headers={k.lower(): v for k, v in response.headers.items()},
                raw_body=response.content,
            )

        proto = _parse_protocol_error(response)
        if response.status_code == 404:
            return ReconcileOutcome(
                status="not_found",
                error_code=proto.error_code if proto else "external_review_not_found",
                message=proto.message if proto else "Request not found on reviewer",
            )
        if response.status_code == 429:
            retry_after = _parse_retry_after(response, proto)
            return ReconcileOutcome(
                status="rate_limited",
                retry_after_seconds=retry_after,
                error_code=proto.error_code if proto else "rate_limited",
                message=proto.message if proto else "Reviewer rate limited reconcile request",
            )
        return ReconcileOutcome(
            status="transient_error",
            error_code=proto.error_code if proto else f"http_{response.status_code}",
            message=proto.message if proto else f"Unexpected status {response.status_code}",
        )

    def _signed_headers(self, *, method: str, path: str, body: bytes) -> dict[str, str]:
        if self._key_ring.private_key is None or not self._key_ring.key_id:
            raise ValueError("external_review_signing_private_key_missing")
        return build_headers(
            key_id=self._key_ring.key_id,
            sender=MARKET_SENDER,
            private_key=self._key_ring.private_key,
            method=method,
            path=path,
            body=body,
            timestamp=unix_timestamp(self._clock()),
            nonce=generate_nonce(),
        )


async def handle_archive_download(
    request: Request,
    *,
    request_id: str,
    archive_sha256: str,
    runtime: Any,
    redis_client: Any,
    now: datetime | None = None,
) -> StreamingResponse:
    """Authenticate and stream a bound quarantine ZIP for an active external review request."""
    if request.query_params:
        raise ExternalReviewProtocolError(
            400,
            "unexpected_query",
            "Query parameters are not allowed on archive download",
        )
    normalized_id = str(request_id or "").strip()
    normalized_sha = str(archive_sha256 or "").strip().lower()
    if not _IDENTIFIER_RE.fullmatch(normalized_id) or not _SHA256_RE.fullmatch(normalized_sha):
        raise ExternalReviewProtocolError(
            400,
            "external_review_path_invalid",
            "Invalid request_id or archive_sha256",
        )

    settings = _require_settings(runtime)
    headers = await verify_signed_http_request(
        request,
        b"",
        settings=settings,
        redis_client=redis_client,
        now=now,
    )
    repository, storage = _require_runtime_storage(runtime)

    request_row = await repository.get_external_review_request(normalized_id)
    if request_row is None:
        raise ExternalReviewProtocolError(
            404,
            "external_review_not_found",
            "External review request not found",
        )
    if headers.sender != str(request_row.get("reviewer_id") or ""):
        raise ExternalReviewProtocolError(
            403,
            "external_review_forbidden",
            "Reviewer is not authorized to download archives for this request",
        )

    moment = _utc_dt(now) or datetime.now(UTC)
    if str(request_row.get("request_state") or "") != "active":
        raise ExternalReviewProtocolError(
            410,
            "external_review_expired",
            "External review request is no longer active",
        )
    deadline_at = _utc_dt(request_row.get("deadline_at"))
    if deadline_at is not None and moment >= deadline_at:
        raise ExternalReviewProtocolError(
            410,
            "external_review_expired",
            "External review request has expired",
        )

    artifact = await repository.get_artifact(str(request_row["artifact_id"]))
    if artifact is None:
        raise ExternalReviewProtocolError(
            404,
            "external_review_not_found",
            "Artifact not found",
        )
    if str(artifact.get("review_status") or "") in _TERMINAL_REVIEW_STATUS_VALUES:
        raise ExternalReviewProtocolError(
            410,
            "external_review_expired",
            "Artifact review is already terminal",
        )

    bound = _resolve_bound_archive(request_row.get("source_snapshot"), normalized_sha)
    if bound is None:
        raise ExternalReviewProtocolError(
            404,
            "external_review_not_found",
            "Archive digest is not bound to this request",
        )
    quarantine_key, expected_size = bound
    if not quarantine_key:
        raise ExternalReviewProtocolError(
            404,
            "external_review_not_found",
            "Quarantine object key is missing",
        )

    try:
        stored, stream = await storage.stream_quarantine(
            quarantine_key,
            expected_size_bytes=expected_size,
            expected_sha256=normalized_sha,
        )
    except ArtifactStorageError as exc:
        if exc.code == "quarantine_object_missing":
            raise ExternalReviewProtocolError(
                404,
                "external_review_not_found",
                "Quarantine archive object does not exist",
            ) from exc
        raise ExternalReviewProtocolError(
            503,
            "external_review_unavailable",
            str(exc),
        ) from exc

    response_headers = {
        **PRIVATE_NO_STORE_HEADERS,
        "Content-Length": str(stored.size_bytes),
        "X-Archive-Sha256": stored.sha256 or normalized_sha,
        "X-Content-Type-Options": "nosniff",
    }
    return StreamingResponse(
        stream,
        status_code=200,
        media_type="application/zip",
        headers=response_headers,
    )


async def _apply_category_suggestion_from_review(
    repository: Any,
    *,
    artifact_id: str,
    evidence: MaterializedReviewEvidence | None,
    policy: Any,
) -> None:
    if evidence is None or not evidence.suggested_category or evidence.category_confidence is None:
        return
    await repository.apply_category_suggestion(
        artifact_id,
        suggested_category=evidence.suggested_category,
        confidence=evidence.category_confidence,
        reason=evidence.category_reason,
        minimum_confidence=policy.category.minimum_confidence,
    )


def _review_report_was_applied(result: Any) -> bool:
    if isinstance(result, CallbackResult):
        return result.applied
    return isinstance(result, Mapping) and bool(result.get("applied"))


async def handle_review_callback(
    request: Request,
    *,
    runtime: Any,
    redis_client: Any,
    now: datetime | None = None,
) -> JSONResponse:
    """Verify, materialize, and atomically apply an external review callback report."""
    settings = _require_settings(runtime)
    max_bytes = min(settings.callback_max_bytes, MAX_REPORT_BYTES)
    raw_body = await _read_bounded_body(request, max_bytes=max_bytes)

    headers = await verify_signed_http_request(
        request,
        raw_body,
        settings=settings,
        redis_client=redis_client,
        now=now,
    )
    repository, _ = _require_runtime_storage(runtime)

    report = _parse_report_payload(raw_body)
    idem_key = request.headers.get(HEADER_IDEMPOTENCY_KEY, "").strip()
    expected_idem_key = callback_idempotency_key(report.request_id, report.attempt, report.sequence)
    if not idem_key or idem_key != expected_idem_key:
        raise ExternalReviewProtocolError(
            400,
            "external_review_payload_invalid",
            "Missing or mismatched X-Review-Idempotency-Key",
        )

    request_row = await repository.get_external_review_request(report.request_id)
    if request_row is None:
        raise ExternalReviewProtocolError(
            404,
            "external_review_not_found",
            "External review request not found",
        )
    if headers.sender != str(request_row.get("reviewer_id") or ""):
        raise ExternalReviewProtocolError(
            403,
            "external_review_forbidden",
            "Reviewer is not authorized for this request",
        )

    source_snapshot = (
        request_row.get("source_snapshot")
        if isinstance(request_row.get("source_snapshot"), Mapping)
        else {}
    )
    expected_archive_sha = str(source_snapshot.get("archive_sha256") or "").lower()
    if (
        report.attempt != int(request_row.get("attempt") or 0)
        or report.artifact_id != str(request_row.get("artifact_id") or "")
        or report.policy_version_id != str(request_row.get("policy_version_id") or "")
        or (expected_archive_sha and report.archive_sha256 != expected_archive_sha)
    ):
        raise ExternalReviewProtocolError(
            409,
            "external_review_conflict",
            "Report identity conflicts with dispatched request",
        )

    evidence: MaterializedReviewEvidence | None = None
    next_attempt_payload: dict[str, Any] | None = None
    moment = _utc_dt(now) or datetime.now(UTC)

    if (
        report.status in TERMINAL_REPORT_STATUSES
        and str(request_row.get("request_state") or "") == "active"
    ):
        artifact = await repository.get_artifact(report.artifact_id)
        if artifact is None:
            raise ExternalReviewProtocolError(
                404,
                "external_review_not_found",
                "Artifact not found",
            )
        if str(artifact.get("review_status") or "") not in _TERMINAL_REVIEW_STATUS_VALUES:
            policy_row = await repository.get_review_policy(report.policy_version_id)
            if policy_row is None:
                raise ExternalReviewProtocolError(
                    409,
                    "external_review_conflict",
                    "Bound review policy could not be loaded",
                )
            policy = parse_review_policy(policy_row.get("policy") or {})
            artifact_files = await repository.list_artifact_files(report.artifact_id)
            runs = await repository.list_review_runs(report.artifact_id, include_shadow=True)
            precheck_selection_data = precheck_selection(runs, report.policy_version_id)

            try:
                evidence = materialize_review_report(
                    report=report,
                    request_row=request_row,
                    artifact=artifact,
                    policy=policy,
                    artifact_files=artifact_files,
                    precheck_selection_data=precheck_selection_data,
                )
            except ValueError as exc:
                raise ExternalReviewProtocolError(
                    409,
                    "external_review_conflict",
                    str(exc),
                ) from exc

            next_attempt_payload = build_retry_request(request_row, evidence, moment)

    try:
        applied = await repository.apply_external_review_report(
            request_id=report.request_id,
            attempt=report.attempt,
            sequence=report.sequence,
            status=report.status.value,
            raw_body=raw_body,
            body_sha256=body_sha256(raw_body),
            report=report.model_dump(mode="json"),
            evidence=evidence,
            next_attempt_payload=next_attempt_payload,
            now=moment,
        )
    except ValueError as exc:
        code = str(exc)
        if code in {"idempotency_key_conflict", "external_review_conflict"}:
            raise ExternalReviewProtocolError(409, code, "External review report conflict") from exc
        if code == "external_review_not_found":
            raise ExternalReviewProtocolError(
                404, code, "External review request not found"
            ) from exc
        raise
    if evidence is not None and _review_report_was_applied(applied):
        await _apply_category_suggestion_from_review(
            repository,
            artifact_id=report.artifact_id,
            evidence=evidence,
            policy=policy,
        )

    if isinstance(applied, CallbackResult):
        result = applied
    else:
        raw_last_seq = applied.get("last_applied_sequence")
        last_applied_sequence = (
            int(raw_last_seq) if raw_last_seq is not None and int(raw_last_seq) >= 1 else None
        )
        raw_retry = applied.get("retry_after_seconds")
        retry_after_seconds = (
            int(raw_retry) if raw_retry is not None and int(raw_retry) >= 1 else None
        )
        result = CallbackResult(
            applied=bool(applied.get("applied")),
            reason=str(applied.get("reason") or ""),  # type: ignore[arg-type]
            last_applied_sequence=last_applied_sequence,
            retry_after_seconds=retry_after_seconds,
        )
    return JSONResponse(
        status_code=200,
        content=result.model_dump(mode="json", exclude_none=True),
        headers=dict(PRIVATE_NO_STORE_HEADERS),
    )


async def handle_reviewer_heartbeat(
    request: Request,
    *,
    runtime: Any,
    redis_client: Any,
    now: datetime | None = None,
) -> JSONResponse:
    """Verify and persist an external reviewer service heartbeat."""
    settings = _require_settings(runtime)
    max_bytes = min(settings.heartbeat_max_bytes, MAX_HEARTBEAT_BYTES)
    raw_body = await _read_bounded_body(request, max_bytes=max_bytes)

    headers = await verify_signed_http_request(
        request,
        raw_body,
        settings=settings,
        redis_client=redis_client,
        now=now,
    )
    repository, _ = _require_runtime_storage(runtime)

    heartbeat = _parse_heartbeat_payload(raw_body)
    if headers.sender != heartbeat.reviewer_id:
        raise ExternalReviewProtocolError(
            403,
            "external_review_forbidden",
            "Signer identity does not match heartbeat reviewer_id",
        )

    idem_key = request.headers.get(HEADER_IDEMPOTENCY_KEY, "").strip()
    expected_idem_key = heartbeat_idempotency_key(heartbeat.reviewer_id, heartbeat.heartbeat_id)
    if not idem_key or idem_key != expected_idem_key:
        raise ExternalReviewProtocolError(
            400,
            "external_review_payload_invalid",
            "Missing or mismatched X-Review-Idempotency-Key",
        )

    payload = heartbeat_to_worker_payload(
        heartbeat,
        ttl_seconds=settings.heartbeat_stale_seconds,
    )
    stored = await repository.upsert_review_worker_heartbeat(**payload)
    if stored.get("applied") is True:
        result = ReviewerHeartbeatResult(applied=True, reason="")
    else:
        reason = str(stored.get("reason") or "")
        if reason not in {"replayed", "stale_sample"}:
            reason = await _infer_heartbeat_rejection_reason(
                repository,
                reviewer_id=heartbeat.reviewer_id,
                heartbeat_id=heartbeat.heartbeat_id,
            )
        result = ReviewerHeartbeatResult(applied=False, reason=reason)  # type: ignore[arg-type]

    return JSONResponse(
        status_code=200,
        content=result.model_dump(mode="json"),
        headers=dict(PRIVATE_NO_STORE_HEADERS),
    )


def _require_settings(runtime: Any) -> ExternalReviewSettings:
    if runtime is None:
        raise ExternalReviewProtocolError(
            503,
            "external_review_unavailable",
            "External review runtime is unavailable",
        )
    config = getattr(runtime, "config", None)
    ext = getattr(config, "external_review", None)
    if ext is None:
        settings = getattr(runtime, "settings", None)
        artifacts = getattr(settings, "artifacts", None)
        ext = getattr(artifacts, "external_review", None)
    if not isinstance(ext, ExternalReviewSettings):
        raise ExternalReviewProtocolError(
            503,
            "external_review_unavailable",
            "External review settings are unavailable",
        )
    return ext


def _require_runtime_storage(runtime: Any) -> tuple[Any, Any]:
    repository = getattr(runtime, "repository", None)
    storage = getattr(runtime, "storage", None)
    if repository is None:
        raise ExternalReviewProtocolError(
            503,
            "external_review_unavailable",
            "Artifact repository is unavailable",
        )
    return repository, storage


async def _read_bounded_body(request: Request, *, max_bytes: int) -> bytes:
    if request.query_params:
        raise ExternalReviewProtocolError(
            400,
            "unexpected_query",
            "Query parameters are not allowed on external review endpoints",
        )
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise ExternalReviewProtocolError(
                400,
                "external_review_payload_invalid",
                "Invalid Content-Length header",
            ) from exc
        if declared > max_bytes:
            raise ExternalReviewProtocolError(
                413,
                "external_review_payload_too_large",
                "Request body exceeds maximum allowed size",
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ExternalReviewProtocolError(
                413,
                "external_review_payload_too_large",
                "Request body exceeds maximum allowed size",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_report_payload(raw_body: bytes) -> ReviewReport:
    try:
        text = raw_body.decode("utf-8")
        json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExternalReviewProtocolError(
            400,
            "external_review_payload_invalid",
            "Request body is not valid UTF-8 JSON",
        ) from exc
    try:
        return ReviewReport.model_validate_json(text)
    except ValidationError as exc:
        raise ExternalReviewProtocolError(
            422,
            "external_review_payload_invalid",
            "Review report failed contract validation",
        ) from exc


def _parse_heartbeat_payload(raw_body: bytes) -> ReviewerHeartbeat:
    try:
        text = raw_body.decode("utf-8")
        json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExternalReviewProtocolError(
            400,
            "external_review_payload_invalid",
            "Request body is not valid UTF-8 JSON",
        ) from exc
    try:
        return ReviewerHeartbeat.model_validate_json(text)
    except ValidationError as exc:
        raise ExternalReviewProtocolError(
            422,
            "external_review_payload_invalid",
            "Reviewer heartbeat failed contract validation",
        ) from exc


async def _infer_heartbeat_rejection_reason(
    repository: Any,
    *,
    reviewer_id: str,
    heartbeat_id: str,
) -> Literal["replayed", "stale_sample"]:
    list_fn = getattr(repository, "list_review_worker_heartbeats", None)
    if callable(list_fn):
        rows = await list_fn(100)
        for row in rows:
            if (
                str(row.get("worker_kind") or "") == "external_reviewer"
                and str(row.get("worker_id") or "") == reviewer_id
                and str(row.get("heartbeat_id") or "") == heartbeat_id
            ):
                return "replayed"
    return "stale_sample"


def _resolve_bound_archive(
    source_snapshot: Any,
    archive_sha256: str,
) -> tuple[str, int | None] | None:
    if not isinstance(source_snapshot, Mapping):
        return None
    if str(source_snapshot.get("archive_sha256") or "").lower() == archive_sha256:
        size = source_snapshot.get("size_bytes")
        return str(source_snapshot.get("quarantine_key") or ""), (
            int(size) if isinstance(size, int) and not isinstance(size, bool) else None
        )
    base = source_snapshot.get("base")
    if (
        isinstance(base, Mapping)
        and str(base.get("archive_sha256") or "").lower() == archive_sha256
    ):
        size = base.get("size_bytes")
        return str(base.get("quarantine_key") or ""), (
            int(size) if isinstance(size, int) and not isinstance(size, bool) else None
        )
    return None


def _resolve_base_source(
    *,
    request_id: str,
    current_archive_sha256: str,
    current_artifact_id: str,
    current_plugin_id: str,
    base_artifact: Mapping[str, Any] | None,
) -> tuple[BaseArchiveSource | None, dict[str, Any] | None]:
    if not base_artifact:
        return None, None
    base_id = str(base_artifact.get("id") or "")
    base_sha = str(base_artifact.get("archive_sha256") or "").lower()
    base_tree = str(base_artifact.get("tree_sha256") or "").lower()
    base_size = base_artifact.get("size_bytes")
    base_version = str(
        base_artifact.get("version") or base_artifact.get("normalized_version") or ""
    )
    if (
        not base_id
        or base_id == current_artifact_id
        or not current_plugin_id
        or base_artifact.get("plugin_id") != current_plugin_id
        or not str(base_artifact.get("quarantine_key") or "")
        or not _SHA256_RE.fullmatch(base_sha)
        or base_sha == current_archive_sha256
        or not _SHA256_RE.fullmatch(base_tree)
        or not isinstance(base_size, int)
        or isinstance(base_size, bool)
        or not 0 < base_size <= MAX_ARCHIVE_BYTES
        or not base_version
    ):
        return None, None
    model = BaseArchiveSource(
        type="market_archive",
        download_path=archive_download_path(request_id, base_sha),
        archive_sha256=base_sha,
        tree_sha256=base_tree,
        archive_size_bytes=base_size,
        artifact_id=base_id,
        version=base_version,
    )
    snapshot = {
        "artifact_id": base_id,
        "quarantine_key": str(base_artifact.get("quarantine_key") or ""),
        "archive_sha256": base_sha,
        "tree_sha256": base_tree,
        "size_bytes": base_size,
        "version": base_version,
    }
    return model, snapshot


def _build_runtime_context(
    policy: ReviewPolicyV1,
    selection_raw: Mapping[str, Any] | None,
) -> tuple[tuple[RuntimeTargetRef, ...], RuntimeSelection | None]:
    targets: list[RuntimeTargetRef] = []
    config = policy.metadata_runtime
    if not config or config.mode == "shadow":
        for item in policy.runtime_targets:
            targets.append(
                RuntimeTargetRef(
                    name=f"runtime:{item.astrbot}:python-{item.python}",
                    role="fixed",
                    astrbot=item.astrbot,
                    python=item.python,
                    image_digest="",
                    astrbot_commit=(ASTRBOT_4266_SOURCE_COMMIT if item.astrbot == "4.26.6" else ""),
                )
            )

    runtime_selection: RuntimeSelection | None = None
    if config is not None:
        sel = selection_raw or {}
        constraint = sel.get("constraint")
        constraint_str = (
            constraint[:256]
            if isinstance(constraint, str)
            else ("" if constraint is None else str(constraint)[:256])
        )
        astrbot_val = str(sel.get("astrbot") or "")
        python_val = str(sel.get("python") or config.python)
        digest_val = str(sel.get("image_digest") or "")
        error_val = str(sel.get("error") or "")
        runtime_selection = RuntimeSelection(
            mode=config.mode,
            constraint=constraint_str,
            baseline=str(sel.get("baseline") or config.astrbot)[:32],
            astrbot=astrbot_val[:32],
            python=python_val[:16],
            image_digest=digest_val[:71],
            reason=str(sel.get("reason") or "")[:64],
            error=error_val[:96],
        )
        if not error_val and astrbot_val and (config.mode != "minimum" or digest_val):
            role: Literal["minimum", "shadow"] = "shadow" if config.mode == "shadow" else "minimum"
            name = SHADOW_STAGE if role == "shadow" else MINIMUM_STAGE
            targets.append(
                RuntimeTargetRef(
                    name=name,
                    role=role,
                    astrbot=astrbot_val,
                    python=python_val,
                    image_digest=digest_val,
                    astrbot_commit=(ASTRBOT_4266_SOURCE_COMMIT if astrbot_val == "4.26.6" else ""),
                )
            )

    return tuple(targets), runtime_selection


def _build_required_checks(
    policy: ReviewPolicyV1,
    runtime_targets: tuple[RuntimeTargetRef, ...],
) -> tuple[CheckId, ...]:
    required = set(policy.external_stages)
    checks: list[CheckId] = []

    def _add(item: CheckId) -> None:
        if item not in checks:
            checks.append(item)

    if ReviewPolicyStage.ARCHIVE_VERIFY in required:
        _add(CheckId.ARCHIVE_VERIFY)
    if ReviewPolicyStage.STATIC in required or ReviewPolicyStage.IMPORT_GRAPH in required:
        _add(CheckId.STATIC_AST_GRAPH)
    if ReviewPolicyStage.YARA in required or policy.malware.yara_ruleset:
        _add(CheckId.YARA_OFFLINE)

    has_official_targets = any(target.role != "shadow" for target in runtime_targets)
    if has_official_targets and ReviewPolicyStage.RUNTIME in required:
        _add(CheckId.RUNTIME)
        _add(CheckId.OSV_DEPENDENCY)

    if ReviewPolicyStage.EGRESS_OBSERVATION in required or (
        policy.egress_observation is not None and policy.egress_observation.enabled
    ):
        _add(CheckId.EGRESS_OBSERVATION)
    if ReviewPolicyStage.TRIAGE_SMALL_LLM in required:
        _add(CheckId.TRIAGE_SMALL_LLM)
    if (policy.ocr is not None and policy.ocr.mode == "required") or (
        ReviewPolicyStage.OCR_DEEP_REVIEW in required
        and (policy.ocr is None or policy.ocr.mode != "optional")
    ):
        _add(CheckId.OCR_DEEP_REVIEW)

    if not checks:
        _add(CheckId.STATIC_AST_GRAPH)
    return tuple(checks)


def _extract_declared_domains(raw_meta: Mapping[str, Any]) -> tuple[str, ...]:
    raw_domains = raw_meta.get("declared_egress_domains")
    if not isinstance(raw_domains, (list, tuple)):
        return ()
    domains: set[str] = set()
    for item in raw_domains:
        host = str(item or "").strip().lower().rstrip(".")
        if host and _HOSTNAME_RE.fullmatch(host):
            domains.add(host)
    return tuple(sorted(domains)[:50])


def _normalize_tags(raw_tags: Any) -> tuple[str, ...]:
    if not isinstance(raw_tags, (list, tuple)):
        return ()
    result: list[str] = []
    for item in raw_tags:
        tag = str(item or "").strip()[:40]
        if tag and tag not in result:
            result.append(tag)
        if len(result) >= 20:
            break
    return tuple(result)


def _origin_kind(artifact: Mapping[str, Any]) -> Literal["git_release", "git_commit", "upload"]:
    source_type = str(artifact.get("source_type") or "")
    if source_type == "upload":
        return "upload"
    snapshot = artifact.get("submitted_by_snapshot")
    if isinstance(snapshot, Mapping) and snapshot.get("github_release"):
        return "git_release"
    return "git_commit"


def _parse_protocol_error(response: httpx.Response) -> ProtocolError | None:
    try:
        return ProtocolError.model_validate_json(response.content)
    except Exception:
        return None


def _parse_retry_after(response: httpx.Response, proto: ProtocolError | None) -> int | None:
    fallback = proto.retry_after_seconds if proto is not None else None
    try:
        seconds = int(response.headers.get("retry-after", "0"))
    except ValueError:
        return fallback
    return seconds if 1 <= seconds <= 3600 else fallback


def _utc_dt(value: Any) -> datetime | None:
    if value in {None, ""}:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


__all__ = [
    "DispatchOutcome",
    "ExternalReviewClient",
    "ExternalReviewKeyRing",
    "ExternalReviewProtocolError",
    "MaterializedReviewEvidence",
    "PRIVATE_NO_STORE_HEADERS",
    "ReconcileOutcome",
    "build_external_review_request_record",
    "build_retry_request",
    "build_redis_nonce_store",
    "handle_archive_download",
    "handle_review_callback",
    "handle_reviewer_heartbeat",
    "heartbeat_to_worker_payload",
    "materialize_review_report",
    "project_external_review_status",
    "verify_reconcile_report_response",
    "verify_signed_http_request",
]
