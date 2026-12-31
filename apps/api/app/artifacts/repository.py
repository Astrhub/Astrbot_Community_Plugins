from __future__ import annotations

import asyncio
from bisect import bisect_left, bisect_right
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from ..auth import is_admin
from ..cdn import (
    CdnPublicationError,
    CdnSubscriptions,
    cdn_enabled,
    cdn_generation,
    cdn_whitelist,
    check_publication_cdn,
    publication_payload,
)
from ..github_app_recheck import store_call
from .archive import PrecheckError, PrecheckResult, normalize_supported_git_repo
from .review_source import check_review_reuse
from .whitelist import (
    approval_metadata,
    check_whitelist_approval,
    check_verified_repository,
    initial_job,
    precheck_job,
    should_approve_whitelist,
    whitelist_identity,
)
from .manual_review import (
    CDN_WITHDRAWAL_MESSAGE,
    InMemoryManualReviewMixin,
    PgManualReviewMixin,
    REVIEW_JOB_TYPES,
    _pg_has_collaborator_grant,
)
from .metadata_runtime import is_shadow_collect
from .policy import is_declaration_free_policy_doc
from .publication import (
    approved_publish_payload,
    check_package_generation,
    check_submission_owner,
    check_publish_payload,
    check_version_slot,
    artifact_has_cdn_binding,
    cdn_binding_is_stale,
    failed_publish_job,
    retry_publish_job,
    matches_latest_version,
    reviewed_package_version,
)
from .advanced_repository import (
    InMemoryAdvancedReviewRepositoryMixin,
    PgAdvancedReviewRepositoryMixin,
)
from .models import (
    ArtifactErrorCode,
    ArtifactStateError,
    JobStatus,
    ReviewRunStatus,
    JobType,
    PublicationStatus,
    RuntimeDispatchStatus,
    ReviewStatus,
    TERMINAL_REVIEW_STATUSES,
    new_domain_id,
    review_target_for_decision,
    validate_publication_transition,
    validate_review_transition,
)
from .schemas import ArtifactGroup, ArtifactGroupQuery, ArtifactQueuePage, ArtifactQueueQuery

ConnectionLike = asyncpg.Connection | PoolConnectionProxy
_CAN_RETRY_PUBLISH_SQL = """(a.review_status = 'approved'
    AND a.publication_status IN ('unpublished', 'publish_failed') AND EXISTS (
        SELECT 1 FROM artifact_jobs j WHERE j.artifact_id=a.id AND j.type='publish'
            AND j.superseded_at IS NULL GROUP BY j.artifact_id
        HAVING bool_or(j.status='failed') AND NOT bool_or(j.status IN ('queued','running'))
    ))"""
_UNLISTABLE_REVIEW_STATUSES = (
    ReviewStatus.QUARANTINED.value,
    ReviewStatus.PRECHECKING.value,
    ReviewStatus.SCANNING.value,
    ReviewStatus.PENDING_REVIEW.value,
    ReviewStatus.PROCESSING_FAILED.value,
)
_WITHDRAWAL_ERROR_CODES = ("plugin_unlisted", CdnPublicationError.code)

_UNLIST_MAX_ATTEMPTS = 3


class _UnlistRetryRequired(Exception):
    def __init__(self, plugin_id: str, artifact_ids: Sequence[str]) -> None:
        self.artifact_ids = tuple(artifact_ids)
        super().__init__(
            f"late artifacts require an unlist retry plugin_id={plugin_id} "
            f"artifact_ids={','.join(self.artifact_ids)}"
        )


_QUEUE_FILTER_SQL = f"""
    ($1::text = 'all' OR a.review_status = $1 OR (
        $1 = 'exceptions' AND (
            a.review_status = 'processing_failed'
            OR a.publication_status IN ('publish_failed', 'revoke_failed')
            OR {_CAN_RETRY_PUBLISH_SQL}
        )
    )) AND EXISTS (
        SELECT 1 FROM market_plugins queue_plugin
         WHERE queue_plugin.id = a.plugin_id
           AND queue_plugin.status <> 'unlisted'
    ) AND ($2::text IS NULL OR a.risk_level = $2)
"""


class ArtifactRepository(Protocol):
    store: Any

    async def cleanup_zip_quarantine(
        self, key: str, storage: Any, *, grace_until: Any = None
    ) -> bool:
        """Delete an expired upload only when no artifact references it."""
        raise NotImplementedError

    async def cleanup_published_logo(self, key: str, storage: Any) -> bool:
        """Delete an unreferenced published logo after releasing database locks."""
        raise NotImplementedError

    def zip_submission(self, artifact_id: str, *args: Any) -> Any:
        """Create the plugin and its review records in one transaction."""
        raise NotImplementedError

    async def create_artifact_in_transaction(
        self, connection: Any, payload: Mapping[str, Any], *, submission_generation: int
    ) -> dict[str, Any]:
        """Insert the first artifact using the open submission transaction."""
        raise NotImplementedError

    async def create_artifact(
        self,
        payload: Mapping[str, Any],
        *,
        submission_generation: int | None = None,
        review_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Reuse a plugin artifact by hash or create it, queuing a job if given a generation."""
        raise NotImplementedError

    async def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        """Return an artifact and its plugin details, or None if the artifact is missing."""
        raise NotImplementedError

    async def get_registered_plugin_metadata(self, plugin_id: str) -> dict[str, Any] | None:
        """Return the market description, author and repository for the review detail."""
        raise NotImplementedError

    async def get_publication_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        """Return the artifact with any whitelist identity and approval evidence for publication."""
        raise NotImplementedError

    async def cleanup_orphan(
        self, artifact_id: str | None, key: str, remove: Callable[[str], Awaitable[None]]
    ) -> bool:
        """Remove an unreferenced object or defer while a publish attempt is in flight."""
        raise NotImplementedError

    async def get_artifact_by_published_key(self, published_key: str) -> dict[str, Any] | None:
        """Return an artifact using its unique published key."""
        raise NotImplementedError

    async def get_artifact_by_sha(
        self, plugin_id: str, archive_sha256: str
    ) -> dict[str, Any] | None:
        """Return the original immutable package, not a later review of the same bytes."""
        raise NotImplementedError

    async def list_user_artifacts(
        self, user_id: str, limit: int, offset: int
    ) -> list[dict[str, Any]]:
        """List artifacts submitted by the user or belonging to plugins they own, newest first."""
        raise NotImplementedError

    async def unlist_plugin(
        self, plugin_id: str, by_user_id: str, reason: str
    ) -> dict[str, Any] | None:
        """Unlist a plugin and close its active artifact review work in one transaction."""
        raise NotImplementedError

    async def list_review_queue(
        self,
        *,
        review_status: str,
        risk_level: str,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        """List artifacts oldest first, optionally filtered by review status and risk level."""
        raise NotImplementedError

    async def list_artifact_groups(
        self, query: ArtifactGroupQuery
    ) -> ArtifactQueuePage[ArtifactGroup]:
        """Return a page of matching plugin groups in forward queue order."""
        raise NotImplementedError

    async def list_artifact_group_versions(
        self, plugin_id: str, query: ArtifactQueueQuery
    ) -> list[dict[str, Any]]:
        """List one plugin's matching versions in queue order, including one lookahead version."""
        raise NotImplementedError

    async def replace_artifact_files(
        self, artifact_id: str, files: Sequence[Mapping[str, Any]], tree_sha256: str
    ) -> list[dict[str, Any]]:
        """Replace the artifact's file records and store the corresponding tree SHA-256."""
        raise NotImplementedError

    async def update_artifact_manifest(
        self,
        artifact_id: str,
        *,
        version: str,
        normalized_version: str,
        tree_sha256: str,
    ) -> dict[str, Any] | None:
        """Save the manifest versions and tree SHA-256 while the artifact is in precheck."""
        raise NotImplementedError

    async def list_artifact_files(self, artifact_id: str) -> list[dict[str, Any]]:
        """List the artifact's recorded files in path order."""
        raise NotImplementedError

    async def get_artifact_file(self, artifact_id: str, file_id: str) -> dict[str, Any] | None:
        """Return a file record only if it belongs to the specified artifact."""
        raise NotImplementedError

    async def get_artifact_category_state(self, artifact_id: str) -> dict[str, Any] | None:
        """Return the category, its source, and the latest suggestion for the artifact's plugin."""
        raise NotImplementedError

    async def apply_category_suggestion(
        self,
        artifact_id: str,
        *,
        suggested_category: str,
        confidence: float,
        reason: str,
        minimum_confidence: float,
    ) -> dict[str, Any] | None:
        """Save the suggestion; change an eligible category only if confidence meets the cutoff."""
        raise NotImplementedError

    async def create_review_policy(
        self,
        payload: Mapping[str, Any],
        event: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create or reuse a matching policy version and record the optional event."""
        raise NotImplementedError

    async def get_review_policy(self, policy_id: str) -> dict[str, Any] | None:
        """Return the review policy with the given ID, or None if it is missing."""
        raise NotImplementedError

    async def get_active_review_policy(self) -> dict[str, Any] | None:
        """Return the active default review policy, or None if no default is active."""
        raise NotImplementedError

    async def list_review_policies(self, limit: int, offset: int) -> list[dict[str, Any]]:
        """Return a page of review policies, newest first."""
        raise NotImplementedError

    async def upsert_review_worker_heartbeat(
        self,
        *,
        worker_kind: str,
        worker_id: str,
        components: Mapping[str, Any],
        ttl_seconds: int,
        capacity: int,
        active_count: int,
        queue_length: int = 0,
        sampled_at: Any = None,
        heartbeat_id: str = "",
        instance_id: str = "",
        tool_versions: Mapping[str, Any] | None = None,
        ruleset_updated_at: Any = None,
    ) -> dict[str, Any]:
        """Refresh worker health; duplicate or stale reviewer samples return applied=False."""
        raise NotImplementedError

    async def list_review_worker_heartbeats(self, limit: int = 100) -> list[dict[str, Any]]:
        """List worker heartbeats with a flag indicating whether each is still live."""
        raise NotImplementedError

    async def create_external_review_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Register one active request per artifact or return the original on exact replay."""
        raise NotImplementedError

    async def get_external_review_request(self, request_id: str) -> dict[str, Any] | None:
        """Return the external review request with the given ID, or None if it is missing."""
        raise NotImplementedError

    async def get_active_external_review_request(self, artifact_id: str) -> dict[str, Any] | None:
        """Return the artifact's active external review request, or None."""
        raise NotImplementedError

    async def list_external_review_requests(self, artifact_id: str) -> list[dict[str, Any]]:
        """List every external review attempt for the artifact, newest attempt first."""
        raise NotImplementedError

    async def update_external_review_request(
        self,
        request_id: str,
        *,
        expected_state: str | None,
        fields: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Update mutable lifecycle fields in the expected state without extending deadlines."""
        raise NotImplementedError

    async def store_external_review_report(
        self, payload: Mapping[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Persist one report round verbatim; return the stored row and whether it was new."""
        raise NotImplementedError

    async def list_external_review_reports(self, request_id: str) -> list[dict[str, Any]]:
        """List the stored report rounds for the request in sequence order."""
        raise NotImplementedError

    async def reserve_review_dispatch(
        self, request_id: str, job_id: str, worker_id: str, max_inflight: int
    ) -> bool:
        """Reserve capacity or defer the leased dispatch without consuming a retry."""
        raise NotImplementedError

    async def prune_review_progress(self, before: datetime) -> None:
        """Remove expired progress reports for inactive requests."""
        raise NotImplementedError

    async def register_external_review_dispatch(
        self,
        *,
        artifact_id: str,
        request_payload: Mapping[str, Any],
        job_payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Atomically register an active external review request and its dispatch job."""
        raise NotImplementedError

    async def apply_external_review_report(
        self,
        *,
        request_id: str,
        attempt: int,
        sequence: int,
        status: str,
        raw_body: bytes,
        body_sha256: str,
        report: Mapping[str, Any],
        evidence: Any = None,
        category_minimum_confidence: float = 0.8,
        next_attempt_payload: Mapping[str, Any] | None = None,
        next_reconcile_at: datetime | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Apply a progress or terminal external review report within one locked transaction."""
        raise NotImplementedError

    async def close_external_review_timeout(
        self,
        *,
        request_id: str,
        phase: str,
        terminal_status: str,
        terminal_reason: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Close an active timed-out external review request and enqueue routing once."""
        raise NotImplementedError

    async def list_due_external_review_requests(
        self,
        *,
        now: datetime | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List active external review requests due for reconciliation or timeout handling."""
        raise NotImplementedError

    async def list_latest_review_tool_runs(self) -> list[dict[str, Any]]:
        """Return the latest run of each monitored review type."""
        raise NotImplementedError

    async def get_review_observability_snapshot(self, since: datetime) -> dict[str, Any]:
        """Return current queue and tool status and review metrics since the given time."""
        raise NotImplementedError

    async def append_review_policy_event(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Record a policy event once for its idempotency key."""
        raise NotImplementedError

    async def list_review_policy_events(self, policy_id: str) -> list[dict[str, Any]]:
        """List events for the review policy in chronological order."""
        raise NotImplementedError

    async def transition_review_policy(
        self,
        policy_id: str,
        *,
        action: str,
        expected_policy_sha256: str,
        expected_active_policy_id: str | None,
        validation_summary: Mapping[str, Any] | None,
        event: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Apply a policy lifecycle action against the expected state and record its event."""
        raise NotImplementedError

    async def bind_artifact_policy(
        self,
        artifact_id: str,
        policy_id: str,
        *,
        review_mode: str | None = None,
    ) -> dict[str, Any] | None:
        """Bind a policy to the artifact without replacing a different policy snapshot."""
        raise NotImplementedError

    async def snapshot_active_review_policy(
        self,
        artifact_id: str,
    ) -> dict[str, Any] | None:
        """Bind the validated active default policy if the artifact has no policy snapshot."""
        raise NotImplementedError

    async def migrate_artifact_policy(
        self,
        artifact_id: str,
        target_policy_id: str,
        *,
        actor: Mapping[str, Any],
        reason: str,
        request_id: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        """Switch a nonterminal artifact's policy and clear its automated review completion time."""
        raise NotImplementedError

    async def update_artifact_review_coverage(
        self,
        artifact_id: str,
        coverage: Mapping[str, Any],
        *,
        automated_review_completed: bool = False,
    ) -> dict[str, Any] | None:
        """Save review coverage and optional completion time without overwriting manual approval."""
        raise NotImplementedError

    async def replace_artifact_diffs(
        self,
        artifact_id: str,
        base_artifact_id: str | None,
        *,
        current_tree_sha256: str,
        base_tree_sha256: str | None,
        diffs: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Replace file diffs after verifying the current and optional base tree digests."""
        raise NotImplementedError

    async def list_artifact_diffs(self, artifact_id: str) -> list[dict[str, Any]]:
        """List the artifact's file diffs in path order with their resolved paths."""
        raise NotImplementedError

    async def get_artifact_diff(self, artifact_id: str, diff_id: str) -> dict[str, Any] | None:
        """Return a file diff for the artifact with its base and current paths."""
        raise NotImplementedError

    async def replace_dependency_edges(
        self,
        artifact_id: str,
        *,
        tree_sha256: str,
        edges: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Replace the artifact's dependency edges if its tree matches the supplied digest."""
        raise NotImplementedError

    async def list_dependency_edges(self, artifact_id: str) -> list[dict[str, Any]]:
        """List the artifact's dependency edges with their source and target paths."""
        raise NotImplementedError

    async def replace_artifact_graph(
        self,
        artifact_id: str,
        *,
        tree_sha256: str,
        files: Sequence[Mapping[str, Any]],
        edges: Sequence[Mapping[str, Any]],
        coverage: Mapping[str, Any],
        base_artifact_id: str | None = None,
        base_tree_sha256: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Save file graph annotations, dependency edges, and coverage for the expected tree."""
        raise NotImplementedError

    async def create_runtime_dispatch(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Create a dispatch for a runtime review run, reusing a matching dispatch on retry."""
        raise NotImplementedError

    async def get_runtime_dispatch(self, dispatch_id: str) -> dict[str, Any] | None:
        """Return the runtime dispatch with the given ID, or None if it is missing."""
        raise NotImplementedError

    async def claim_runtime_dispatches(
        self, runner_id: str, limit: int, lease_seconds: int
    ) -> list[dict[str, Any]]:
        """Lease queued dispatches or reclaim expired leases while attempts remain."""
        raise NotImplementedError

    async def renew_runtime_dispatch_lease(
        self, dispatch_id: str, runner_id: str, lease_seconds: int
    ) -> bool:
        """Extend the lease only if the runner still owns the running dispatch."""
        raise NotImplementedError

    async def complete_runtime_dispatch(
        self, dispatch_id: str, runner_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Record a terminal result only for a running dispatch leased to the runner."""
        raise NotImplementedError

    async def cancel_runtime_dispatch(
        self,
        dispatch_id: str,
        *,
        error_code: str,
        error_message: str,
    ) -> dict[str, Any] | None:
        """Cancel a queued or running dispatch, recording its error and releasing its lease."""
        raise NotImplementedError

    async def expire_runtime_dispatches(self, limit: int) -> list[dict[str, Any]]:
        """Mark dispatches timed out when their last allowed lease expires."""
        raise NotImplementedError

    async def collect_runtime_dispatch(
        self,
        dispatch_id: str,
        run_payload: Mapping[str, Any] | None = None,
        findings: Sequence[Mapping[str, Any]] = (),
        sbom_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Collect a terminal dispatch once, storing any supplied run result, findings, and SBOM."""
        raise NotImplementedError

    async def create_review_comment(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Create a review comment thread and record its initial event."""
        raise NotImplementedError

    async def append_review_comment_event(
        self, thread_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Apply a versioned comment event to the thread and return the updated thread."""
        raise NotImplementedError

    async def get_review_comment(
        self,
        artifact_id: str,
        thread_id: str,
        *,
        event_limit: int = 20,
    ) -> dict[str, Any] | None:
        """Return an artifact's comment thread with its most recent events."""
        raise NotImplementedError

    async def list_review_comments(
        self,
        artifact_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        event_limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return a page of comment threads with recent events for each thread."""
        raise NotImplementedError

    async def count_review_comments(self, artifact_id: str) -> int:
        """Count the comment threads on the artifact."""
        raise NotImplementedError

    async def lock_review_comments(self, artifact_id: str) -> int:
        """Lock the artifact's comment threads and return how many were newly locked."""
        raise NotImplementedError

    async def update_finding_state(
        self, finding_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Apply the versioned finding update and record its state transition."""
        raise NotImplementedError

    async def list_finding_events(self, artifact_id: str) -> list[dict[str, Any]]:
        """List the artifact's finding events in chronological order."""
        raise NotImplementedError

    async def get_review_finding(self, artifact_id: str, finding_id: str) -> dict[str, Any] | None:
        """Return the finding only if it belongs to the specified artifact."""
        raise NotImplementedError

    async def list_review_history_records(
        self,
        artifact_id: str,
        *,
        limit: int,
        after: tuple[datetime, str, str] | None,
    ) -> list[dict[str, Any]]:
        """Return a chronological page of artifact review history after the supplied cursor."""
        raise NotImplementedError

    async def create_artifact_sbom(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Record the SBOM digest and object key for a review run belonging to the artifact."""
        raise NotImplementedError

    async def list_artifact_sboms(self, artifact_id: str) -> list[dict[str, Any]]:
        """List the artifact's SBOM records in chronological order."""
        raise NotImplementedError

    async def get_review_history_sources(self, artifact_id: str) -> dict[str, Any]:
        """Return the artifact, runs, decisions, and events that make up its review history."""
        raise NotImplementedError

    async def create_review_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Create a review run, reusing a matching run when an idempotency key is supplied."""
        raise NotImplementedError

    async def complete_review_run(
        self, run_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Record results unless manual review, author rereview, or withdrawal closed the run."""
        raise NotImplementedError

    async def review_action(
        self,
        artifact_id: str,
        *,
        action: str,
        actor: Mapping[str, Any],
        reason: str,
        archive_sha256: str,
        confirmed: bool,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        """Apply a manual comment, approval, or review retry to the specified archive."""
        raise NotImplementedError

    async def list_review_runs(
        self, artifact_id: str, *, include_shadow: bool = False
    ) -> list[dict[str, Any]]:
        """List the artifact's review runs in creation order, excluding superseded runs."""
        raise NotImplementedError

    async def fail_open_review_runs(
        self,
        artifact_id: str,
        run_type: str,
        *,
        error_code: str,
        summary: str,
        run_id: str = "",
    ) -> int:
        """Fail matching queued or running reviews and return the number changed."""
        raise NotImplementedError

    async def replace_findings(
        self, artifact_id: str, run_id: str, findings: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """Replace the run's findings, matching them by artifact and fingerprint."""
        raise NotImplementedError

    async def list_findings(self, artifact_id: str) -> list[dict[str, Any]]:
        """List findings in severity order, excluding those from superseded review runs."""
        raise NotImplementedError

    async def transition_review_status(
        self,
        artifact_id: str,
        target: str,
        *,
        risk_level: str | None = None,
        rejection_code: str | None = None,
    ) -> dict[str, Any] | None:
        """Apply an allowed review transition and any supplied risk level or rejection code."""
        raise NotImplementedError

    async def transition_publication_status(
        self, artifact_id: str, target: str, *, expected_status: str | None = None
    ) -> dict[str, Any] | None:
        """Apply an allowed publication status transition to the artifact."""
        raise NotImplementedError

    async def enqueue_job(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Queue a job or return the matching job for its idempotency key."""
        raise NotImplementedError

    async def retry_publication(
        self, artifact_id: str, *, reviewer: Mapping[str, Any], suppress_email: bool
    ) -> tuple[dict[str, Any], str] | None:
        """Audit and enqueue one retry for a terminally failed publish job."""
        raise NotImplementedError

    async def list_artifact_jobs(self, artifact_id: str) -> list[dict[str, Any]]:
        """List the artifact's jobs in creation order, excluding superseded jobs."""
        raise NotImplementedError

    async def supersede_jobs(self, artifact_id: str, job_ids: Sequence[str]) -> int:
        """Mark terminal jobs as superseded and release their idempotency keys."""
        raise NotImplementedError

    async def has_runnable_jobs(self, now: datetime | None = None) -> bool:
        """Return whether any job currently satisfies the claim predicate."""
        raise NotImplementedError

    async def claim_jobs(
        self, worker_id: str, limit: int, lease_seconds: int
    ) -> list[dict[str, Any]]:
        """Lease eligible queued jobs or reclaim jobs whose leases have expired."""
        raise NotImplementedError

    async def renew_job_lease(self, job_id: str, worker_id: str, lease_seconds: int) -> bool:
        """Extend the lease only if the worker still owns the running job."""
        raise NotImplementedError

    async def complete_job(self, job_id: str, worker_id: str) -> bool:
        """Mark the worker's running job as succeeded and release its lease."""
        raise NotImplementedError

    async def fail_job(
        self,
        job_id: str,
        worker_id: str,
        *,
        error_code: str,
        error_message: str,
        retry: bool,
        retry_delay_seconds: int = 0,
    ) -> bool:
        """Record a leased job's failure and requeue it if a retry is requested and allowed."""
        raise NotImplementedError

    async def decide_artifact(
        self,
        artifact_id: str,
        *,
        action: str,
        target_status: str,
        reason: str,
        reviewer: Mapping[str, Any] | None,
        idempotency_key: str,
        policy_version: str = "p1",
        policy_version_id: str | None = None,
        source: str | None = None,
        input_run_ids: Sequence[str] = (),
        input_fingerprints: Sequence[str] = (),
        coverage_sha256: str = "",
        metadata: Mapping[str, Any] | None = None,
        risk_level: str | None = None,
        rejection_code: str | None = None,
        notification: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Record the decision, apply its review transition, and lock the artifact's comments."""
        raise NotImplementedError

    async def approve_artifact(
        self,
        artifact_id: str,
        *,
        reviewer: Mapping[str, Any],
        reason: str,
        expected_version: str,
        expected_archive_sha256: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        """Approve a pending review and queue publication after checking versions and runs."""
        raise NotImplementedError

    async def auto_approve_artifact(
        self,
        artifact_id: str,
        *,
        reason: str,
        expected_archive_sha256: str,
        expected_version: str,
        idempotency_key: str,
        policy_version_id: str,
        input_run_ids: Sequence[str],
        input_fingerprints: Sequence[str],
        coverage_sha256: str,
        metadata: Mapping[str, Any],
        risk_level: str,
    ) -> dict[str, Any] | None:
        """Approve a scanning artifact and queue publication when versions and policy runs match."""
        raise NotImplementedError

    async def prepare_whitelist_publication(
        self,
        artifact: Mapping[str, Any],
        inspection: PrecheckResult | None,
        *,
        expected_repo_version: str,
        expected_cdn_generation: int,
    ) -> bool:
        """Approve a quarantined release if whitelist checks pass, or queue its regular precheck."""
        raise NotImplementedError

    async def request_revoke_artifact(
        self,
        artifact_id: str,
        *,
        reason: str,
        reviewer: Mapping[str, Any],
        idempotency_key: str,
        historical: bool = False,
        source: str = "admin",
        input_fingerprints: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        finding_link: Mapping[str, Any] | None = None,
        notification: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Queue revocation after checking the selected artifact and its expected pointer role."""
        raise NotImplementedError

    async def publish_artifact(
        self,
        artifact_id: str,
        *,
        expected_artifact: Mapping[str, Any],
        published_key: str,
        download_url: str,
        expected_repo: str | None = None,
        expected_owner_user_id: str | None = None,
        expected_cdn_generation: int = 0,
        verified_archive_sha256: str | None = None,
        verified_repository: Mapping[str, str] | None = None,
        published_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Publish the reviewed bytes, advancing the listing only for its live repository version."""
        raise NotImplementedError

    async def revoke_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        """Mark the release revoked and unlist the plugin if this was its current artifact."""
        raise NotImplementedError

    async def list_current_publications(
        self, plugin_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """Map the requested plugin IDs to their current publication records."""
        raise NotImplementedError

    async def list_published_artifacts(
        self, plugin_id: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        """List published artifacts for a single plugin, newest published first."""
        raise NotImplementedError

    async def list_review_decisions(self, artifact_id: str) -> list[dict[str, Any]]:
        """List the artifact's review decisions in chronological order."""
        raise NotImplementedError

    async def record_decision(
        self,
        artifact_id: str,
        *,
        action: str,
        from_status: str,
        to_status: str,
        reason: str,
        reviewer: Mapping[str, Any] | None,
        idempotency_key: str,
        policy_version: str = "p1",
        policy_version_id: str | None = None,
        source: str | None = None,
        input_run_ids: Sequence[str] = (),
        input_fingerprints: Sequence[str] = (),
        coverage_sha256: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a review decision by idempotency key without changing the artifact's status."""
        raise NotImplementedError

    async def enqueue_outbox(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Queue an outbox event or return the existing event with the same deduplication key."""
        raise NotImplementedError

    async def list_pending_outbox(self, limit: int) -> list[dict[str, Any]]:
        """List queued or failed outbox events in creation order."""
        raise NotImplementedError

    async def has_pending_outbox(self, now: datetime | None = None) -> bool:
        """Return whether any outbox event currently satisfies the claim predicate."""
        raise NotImplementedError

    async def claim_outbox(
        self, worker_id: str, limit: int, lease_seconds: int
    ) -> list[dict[str, Any]]:
        """Lease eligible outbox events to the worker, including events with expired leases."""
        raise NotImplementedError

    async def complete_outbox(self, event_id: str, worker_id: str) -> bool:
        """Mark the worker's leased event delivered and release its lease."""
        raise NotImplementedError

    async def fail_outbox(
        self,
        event_id: str,
        worker_id: str,
        *,
        error_message: str,
        retry: bool,
        retry_delay_seconds: int = 0,
    ) -> bool:
        """Record a failed delivery for retry, or cancel the event when no retry is allowed."""
        raise NotImplementedError

    async def mark_outbox_delivered(self, event_id: str) -> bool:
        """Mark an undelivered event as delivered and report whether its status changed."""
        raise NotImplementedError


class PgArtifactRepository(PgManualReviewMixin, PgAdvancedReviewRepositoryMixin):
    def __init__(self, store: Any) -> None:
        self.store = store

    async def _withdraw_artifact_in_connection(
        self,
        connection: ConnectionLike,
        artifact_id: str,
        *,
        reason: str,
        cancel_code: str = "plugin_unlisted",
        cancel_message: str = "插件已下架",
        reviewer: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        audit_action: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        current = await self._load_artifact(connection, artifact_id, lock=True)
        if current is None:
            return None
        if (
            str(current.get("review_status") or "") not in _UNLISTABLE_REVIEW_STATUSES
            or str(current.get("publication_status") or "") == PublicationStatus.PUBLISHED.value
        ):
            return current

        if audit_action is not None:
            if not idempotency_key:
                raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_REQUIRED.value)
            policy_version = await connection.fetchval(
                "SELECT version FROM review_policies WHERE id=$1",
                current.get("policy_version_id"),
            )
            await connection.execute(
                """INSERT INTO review_decisions (
                    id, artifact_id, action, from_status, to_status, reason,
                    reviewer_user_id, reviewer_nickname, policy_version, idempotency_key,
                    source, policy_version_id, metadata
                ) VALUES ($1,$2,$3,$4,'withdrawn',$5,$6,$7,$8,$9,'admin',$10,$11::jsonb)""",
                new_domain_id("decision"),
                artifact_id,
                audit_action,
                current["review_status"],
                reason,
                (reviewer or {}).get("id"),
                _reviewer_name(reviewer),
                str(policy_version or "p1"),
                idempotency_key,
                current.get("policy_version_id"),
                {**(metadata or {}), "withdrawn_reason": cancel_code},
            )

        withdrawal_snapshot = (
            _plugin_unlisted_withdrawal_snapshot(current)
            if cancel_code == "plugin_unlisted"
            else None
        )
        updated = await connection.fetchrow(
            """UPDATE plugin_artifacts
                  SET review_status='withdrawn',
                      download_url=NULL,
                      published_key=NULL,
                      submitted_by_snapshot=COALESCE($2::jsonb, submitted_by_snapshot),
                      reviewed_at=now(),
                      updated_at=now()
                WHERE id=$1
            RETURNING *""",
            artifact_id,
            withdrawal_snapshot,
        )
        await connection.execute(
            """UPDATE artifact_jobs
                  SET status='cancelled',
                      lease_owner=NULL,
                      lease_expires_at=NULL,
                      last_error_code=$2,
                      last_error=$3,
                      completed_at=now(),
                      updated_at=now()
                WHERE artifact_id=$1 AND status IN ('queued','running')""",
            artifact_id,
            cancel_code,
            cancel_message,
        )
        await connection.execute(
            """UPDATE review_runs
                  SET status='cancelled',
                      error_code=$2,
                      summary=$3,
                      completed_at=now()
                WHERE artifact_id=$1 AND status IN ('queued','running')""",
            artifact_id,
            cancel_code,
            cancel_message,
        )
        await connection.execute(
            """UPDATE runtime_dispatches
                  SET status='cancelled',
                      error_code=$2,
                      error_message=$3,
                      lease_owner=NULL,
                      lease_expires_at=NULL,
                      completed_at=now(),
                      updated_at=now()
                WHERE artifact_id=$1 AND status IN ('queued','running')""",
            artifact_id,
            cancel_code,
            cancel_message,
        )
        await connection.execute(
            """UPDATE external_review_requests
                  SET request_state='cancelled',
                      phase='cancelled',
                      terminal_status='cancelled',
                      terminal_reason=$2,
                      finished_at=now(),
                      next_reconcile_at=NULL,
                      updated_at=now()
                WHERE artifact_id=$1 AND request_state='active'""",
            artifact_id,
            cancel_code,
        )
        if updated is None:
            return None
        return await self._load_artifact(connection, artifact_id) or _record(updated)

    async def _unlist_plugin_once(
        self, plugin_id: str, by_user_id: str, reason: str
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                artifact_rows = await connection.fetch(
                    """SELECT id
                           FROM plugin_artifacts
                          WHERE plugin_id=$1
                            AND review_status = ANY($2::text[])
                            AND publication_status <> 'published'
                          ORDER BY id
                          FOR UPDATE""",
                    plugin_id,
                    list(_UNLISTABLE_REVIEW_STATUSES),
                )
                plugin = await connection.fetchrow(
                    "SELECT * FROM market_plugins WHERE id=$1 FOR UPDATE", plugin_id
                )
                if plugin is None:
                    return None
                plugin_metadata = plugin["metadata"] or {}
                if str(plugin["status"]) != "unlisted" or not (
                    isinstance(plugin_metadata, Mapping) and plugin_metadata.get("unlisted_at")
                ):
                    plugin = await connection.fetchrow(
                        """UPDATE market_plugins
                              SET status='unlisted',
                                  moderated_by=$2,
                                  metadata=metadata || $3::jsonb,
                                  updated_at=now()
                            WHERE id=$1
                        RETURNING *""",
                        plugin_id,
                        by_user_id,
                        {
                            "unlist_reason": reason,
                            "unlisted_at": _utc_now(),
                            "unlisted_by": by_user_id,
                        },
                    )
                await connection.execute(
                    """UPDATE market_submissions
                          SET status='unlisted'
                        WHERE plugin_id=$1 AND status='pending'""",
                    plugin_id,
                )
                late_artifact_rows = await connection.fetch(
                    """SELECT id
                           FROM plugin_artifacts
                          WHERE plugin_id=$1
                            AND review_status = ANY($2::text[])
                            AND publication_status <> 'published'
                          ORDER BY id""",
                    plugin_id,
                    list(_UNLISTABLE_REVIEW_STATUSES),
                )
                artifact_ids = [str(row["id"]) for row in artifact_rows]
                late_artifact_ids = [str(row["id"]) for row in late_artifact_rows]
                unexpected_artifact_ids = [
                    artifact_id
                    for artifact_id in late_artifact_ids
                    if artifact_id not in artifact_ids
                ]
                if unexpected_artifact_ids:
                    raise _UnlistRetryRequired(plugin_id, unexpected_artifact_ids)
                for artifact_id in artifact_ids:
                    await self._withdraw_artifact_in_connection(
                        connection,
                        artifact_id,
                        reason="plugin_unlisted",
                    )
                await connection.execute(
                    """UPDATE plugin_cdn_subscriptions
                          SET state='blocked',
                              last_error_code='plugin_unlisted',
                              lease_id='',
                              lease_until=NULL,
                              updated_at=now()
                        WHERE plugin_id=$1 AND state IN ('queued','running','error')""",
                    plugin_id,
                )
                await connection.execute(
                    """UPDATE plugin_cdn_review_requests
                          SET state='blocked',
                              last_error_code='plugin_unlisted',
                              lease_id='',
                              lease_until=NULL
                        WHERE plugin_id=$1
                          AND state IN ('awaiting_observation','queued','running','error')""",
                    plugin_id,
                )
        return self.store._plugin_from_record(plugin)

    async def unlist_plugin(
        self, plugin_id: str, by_user_id: str, reason: str
    ) -> dict[str, Any] | None:
        for attempt in range(1, _UNLIST_MAX_ATTEMPTS + 1):
            try:
                return await self._unlist_plugin_once(plugin_id, by_user_id, reason)
            except _UnlistRetryRequired as exc:
                if attempt == _UNLIST_MAX_ATTEMPTS:
                    late_artifact_ids = ",".join(exc.artifact_ids)
                    raise RuntimeError(
                        "unlist_plugin retry exhausted "
                        f"plugin_id={plugin_id} attempts={_UNLIST_MAX_ATTEMPTS} "
                        f"late_artifact_ids={late_artifact_ids}"
                    ) from exc
        raise RuntimeError(
            f"unlist_plugin retry loop ended plugin_id={plugin_id} attempts={_UNLIST_MAX_ATTEMPTS}"
        )

    def rebind_store(self, store: Any) -> None:
        self.store = store

    async def cleanup_zip_quarantine(
        self, key: str, storage: Any, *, grace_until: Any = None
    ) -> bool:
        from .quarantine_cleanup import cleanup_failed_quarantine_object

        return await cleanup_failed_quarantine_object(
            repository=self,
            storage=storage,
            quarantine_key=key,
            grace_until=grace_until,
        )

    async def cleanup_published_logo(self, key: str, storage: Any) -> bool:
        async with self._pool().acquire() as connection, connection.transaction():
            if await connection.fetchval(
                "SELECT 1 FROM market_plugins WHERE metadata->>'logo_object_key' = $1 LIMIT 1",
                key,
            ):
                return False
            if await connection.fetchval(
                """SELECT 1 FROM plugin_artifacts a
                   JOIN market_plugins p ON p.id=a.plugin_id
                   WHERE a.publication_status='publishing'
                     AND p.metadata->>'logo_object_key' <> $1 LIMIT 1""",
                key,
            ):
                return False
        await storage.revoke_published(key)
        return True

    def zip_submission(self, artifact_id: str, *args: Any):
        return self.store.zip_submission(*args)

    async def create_artifact(
        self,
        payload: Mapping[str, Any],
        *,
        submission_generation: int | None = None,
        review_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with self._pool().acquire() as db, db.transaction():
            return await self.create_artifact_in_transaction(
                db, payload, submission_generation=submission_generation, review_claim=review_claim
            )

    async def create_artifact_in_transaction(
        self,
        connection: ConnectionLike,
        payload: Mapping[str, Any],
        *,
        submission_generation: int | None = None,
        review_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        artifact_id = str(payload.get("id") or new_domain_id("artifact"))
        supersedes_id = payload.get("supersedes_artifact_id")
        superseded_status = None
        if submission_generation is not None and supersedes_id:
            superseded_status = await connection.fetchval(
                "SELECT review_status FROM plugin_artifacts WHERE id=$1 AND plugin_id=$2 FOR UPDATE",
                supersedes_id,
                payload["plugin_id"],
            )
        plugin = await connection.fetchrow(
            "SELECT status, metadata FROM market_plugins WHERE id=$1 FOR UPDATE",
            payload["plugin_id"],
        )
        plugin_metadata = plugin["metadata"] if plugin is not None else None
        if (
            plugin is not None
            and str(plugin["status"]) == "unlisted"
            and isinstance(plugin_metadata, Mapping)
            and plugin_metadata.get("unlisted_at")
        ):
            raise PrecheckError("plugin_unlisted", "插件已下架，不能提交新版本")
        if review_claim:
            await self._lock_review_claim(connection, review_claim, payload)
        if submission_generation is not None and supersedes_id:
            if superseded_status != ReviewStatus.CHANGES_REQUESTED.value:
                raise ArtifactStateError(
                    ArtifactErrorCode.SUPERSEDED_ARTIFACT_INVALID,
                    str(superseded_status),
                    "resubmit",
                )
        row = await self._insert_artifact(connection, artifact_id, payload)
        created = row is not None
        if row is None:
            row = await self._submission_duplicate(connection, payload, submission_generation)
            plugin_status = str(plugin["status"]) if plugin is not None else None
            if (
                str(row["id"]) != artifact_id
                and submission_generation is not None
                and row["review_status"] == ReviewStatus.WITHDRAWN.value
                and plugin_status == "listed"
                and _same_relist_source(row, payload)
            ):
                shared_payload = dict(payload)
                shared_payload.update(
                    archive_root_id=row["archive_root_id"] or row["id"],
                    archive_sha256=row["archive_sha256"],
                    quarantine_key=row["quarantine_key"],
                    size_bytes=row["size_bytes"],
                )
                row = await self._insert_artifact(connection, artifact_id, shared_payload)
                created = row is not None
                if row is None:
                    row = await self._submission_duplicate(
                        connection, payload, submission_generation
                    )
                    if row[
                        "review_status"
                    ] != ReviewStatus.WITHDRAWN.value or not _same_relist_source(row, payload):
                        check_review_reuse(row, payload)
            else:
                check_review_reuse(row, payload)
        if created and submission_generation is not None:
            artifact = await self._load_artifact(connection, artifact_id, lock=True)
            assert artifact is not None
            job = initial_job(artifact, submission_generation)
            await self._insert_initial_job(connection, job, artifact["policy_version_id"])
            if job["type"] == JobType.PRECHECK.value:
                await self._insert_outbox(connection, _submitted_event(artifact))
        if review_claim:
            await connection.execute(
                """UPDATE plugin_cdn_review_requests SET artifact_id=$4
                   WHERE plugin_id=$1 AND generation=$2 AND requested_version=$3""",
                *CdnSubscriptions.key(review_claim),
                row["id"],
            )
        return _record(row)

    @staticmethod
    async def _lock_review_claim(connection, claim, payload) -> None:
        plugin = await connection.fetchrow(
            "SELECT owner_user_id,repo,metadata FROM market_plugins WHERE id=$1 FOR NO KEY UPDATE",
            payload["plugin_id"],
        )
        if (
            not plugin
            or plugin["owner_user_id"] != claim["authorization"]["plugin_owner_user_id"]
            or normalize_supported_git_repo(plugin["repo"]) != payload["source_repo"]
            or payload["plugin_id"] != claim["plugin_id"]
        ):
            raise CdnPublicationError()
        check_publication_cdn(plugin["metadata"], claim["generation"])
        row = await connection.fetchrow(
            """SELECT r.artifact_id FROM plugin_cdn_subscriptions s JOIN plugin_cdn_review_requests r
                 USING (plugin_id,generation) WHERE r.plugin_id=$1 AND r.generation=$2
                 AND r.requested_version=$3 AND r.lease_id=$4 AND r.lease_until>now() AND r.state='running'
                 AND s.state<>'disabled' AND s.\"authorization\"=$5 AND r.source_target=$6
                 FOR SHARE OF s FOR UPDATE OF r""",
            *CdnSubscriptions.key(claim),
            claim["lease_id"],
            claim["authorization"],
            claim["source_target"],
        )
        if not row or row["artifact_id"] is not None:
            raise CdnPublicationError()
        repo = payload["source_repo"]
        await CdnSubscriptions.lock_binding(
            connection, claim["authorization"], repo, plugin_id=str(claim["plugin_id"])
        )
        conflict = await connection.fetchval(
            """SELECT EXISTS(SELECT 1 FROM plugin_artifacts WHERE plugin_id=$1 AND source_repo=$2
               AND archive_sha256<>$3 AND (normalized_version=$4 OR
               submitted_by_snapshot->'review_snapshot'->>'normalized_package_version'=$4))""",
            claim["plugin_id"],
            repo,
            payload["archive_sha256"],
            claim["requested_version"],
        )
        if conflict:
            raise PrecheckError("review_source_conflict", "此版本已送审其他 ZIP，不能自动替换")

    @staticmethod
    async def _submission_duplicate(
        db: ConnectionLike, payload: Mapping[str, Any], generation: int | None
    ) -> dict[str, Any]:
        snapshot = payload.get("submitted_by_snapshot") or {}
        proof = snapshot.get("repository_authorization") or {}
        identity = {
            "source_type": payload["source_type"],
            "source_repo": payload["source_repo"],
            "source_ref": payload.get("source_ref", ""),
            "source_commit_sha": payload.get("source_commit_sha", ""),
            "size_bytes": payload["size_bytes"],
            "submitted_by": payload.get("submitted_by"),
        }
        row = await db.fetchrow(
            """SELECT a.*,
                      (
                          COALESCE(
                              a.submitted_by_snapshot #>> '{withdrawal,reason}' = 'plugin_unlisted',
                              false
                          )
                          OR EXISTS (
                              SELECT 1 FROM artifact_jobs j
                               WHERE j.artifact_id = a.id
                                 AND j.status = 'cancelled'
                                 AND j.last_error_code = 'plugin_unlisted'
                          )
                          OR EXISTS (
                              SELECT 1 FROM review_runs r
                               WHERE r.artifact_id = a.id
                                 AND r.status = 'cancelled'
                                 AND r.error_code = 'plugin_unlisted'
                          )
                      ) AS _plugin_unlisted_closeout
                 FROM plugin_artifacts a
                WHERE plugin_id=$1 AND archive_sha256=$2 AND (
                   (a.review_status <> 'withdrawn'
                    AND archive_root_id IS NULL AND NOT quiet_review_email AND NOT EXISTS (
                       SELECT 1 FROM plugin_artifacts b WHERE b.archive_root_id=a.id))
                   OR (a.review_status <> 'withdrawn'
                       AND to_jsonb(a) @> $3::jsonb
                       AND COALESCE(a.submitted_by_snapshot->'github_release','{}'::jsonb)=$4::jsonb
                       AND NOT EXISTS (SELECT 1 FROM unnest($6::text[]) k WHERE
                           a.submitted_by_snapshot->'repository_authorization'->>k
                           IS DISTINCT FROM $5::jsonb->>k)
                       AND (a.submitted_by_snapshot #>> '{review_snapshot,cdn_generation}')::int
                           IS NOT DISTINCT FROM $7)
                   OR (
                       a.review_status = 'withdrawn'
                       AND $8::boolean
                       AND $9::boolean
                   ))
               ORDER BY a.created_at DESC, a.id DESC LIMIT 1""",
            payload["plugin_id"],
            payload["archive_sha256"],
            identity,
            snapshot.get("github_release") or {},
            proof,
            [
                "id",
                "owner_id",
                "user_id",
                "plugin_owner_user_id",
                "binding_generation",
                "installation_id",
                "github_user_id",
                "provider_user_id",
            ],
            generation,
            generation is not None,
            _has_review_package_version(payload),
        )
        if row is None:
            raise PrecheckError(
                "review_source_conflict", "相同 ZIP 没有与本次提交及授权一致的审查批次"
            )
        return _record(row)

    @staticmethod
    async def _check_version_slot(connection: ConnectionLike, artifact: Mapping[str, Any]) -> None:
        plugin_id, version = artifact["plugin_id"], artifact["normalized_version"]
        generation = cdn_generation(artifact) if artifact_has_cdn_binding(artifact) else None
        request = None
        owner_selection = None
        if generation is not None:
            request = await connection.fetchrow(
                """SELECT artifact_id, source_target FROM plugin_cdn_review_requests
                     WHERE plugin_id=$1 AND generation=$2 AND requested_version=$3 FOR SHARE""",
                plugin_id,
                generation,
                version,
            )
            owner_selection = await connection.fetchval(
                """SELECT d.metadata FROM review_decisions d JOIN plugin_artifacts a ON a.id=d.artifact_id
                    WHERE a.plugin_id=$1 AND a.normalized_version=$2 AND a.review_status<>'withdrawn'
                      AND d.action='author_rereview' AND d.metadata->>'artifact_id'=a.id
                      AND a.submitted_by_snapshot #>> '{review_snapshot,cdn_generation}'=$3
                    ORDER BY d.created_at DESC, d.id DESC LIMIT 1""",
                plugin_id,
                version,
                str(generation),
            )
        occupied = await connection.fetchrow(
            """SELECT bool_or(published_at IS NOT NULL OR published_key IS NOT NULL OR
                              publication_status IN ('published','revoking','revoked','revoke_failed')) AS published,
                      bool_or(review_status='approved') AS approved FROM plugin_artifacts
                WHERE plugin_id=$1 AND normalized_version=$2 AND id<>$3""",
            plugin_id,
            version,
            artifact["id"],
        )
        if occupied is None:
            raise RuntimeError("version occupancy query returned no row")
        check_version_slot(
            artifact,
            request,
            owner_selection,
            already_published=bool(occupied["published"]),
            other_approved=bool(occupied["approved"]),
        )

    @staticmethod
    async def _insert_initial_job(
        connection: ConnectionLike, job: Mapping[str, Any], policy_version_id: str | None
    ) -> str:
        job_id = new_domain_id("job")
        await connection.execute(
            """INSERT INTO artifact_jobs (
                   id, artifact_id, type, payload, max_attempts, idempotency_key, policy_version_id
               ) VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7)""",
            job_id,
            job["artifact_id"],
            job["type"],
            job["payload"],
            job["max_attempts"],
            job["idempotency_key"],
            policy_version_id,
        )
        return job_id

    @staticmethod
    async def _insert_artifact(
        connection: ConnectionLike, artifact_id: str, payload: Mapping[str, Any]
    ) -> asyncpg.Record | None:
        path_suffix = str(payload.get("path_suffix") or secrets.token_hex(5))
        return await connection.fetchrow(
            """
            INSERT INTO plugin_artifacts (
                id, plugin_id, version, normalized_version, source_type, source_repo,
                source_ref, source_commit_sha, archive_sha256, tree_sha256, size_bytes,
                quarantine_key, path_suffix, submitted_by, submitted_by_snapshot,
                base_artifact_id, supersedes_artifact_id, policy_version_id,
                review_coverage, suggested_category, category_confidence,
                category_reason, archive_root_id
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13,
                $14, $15::jsonb, $16, $17, $18, $19::jsonb, $20, $21, $22, $23
            )
            ON CONFLICT (plugin_id, archive_sha256) WHERE archive_root_id IS NULL DO NOTHING
            RETURNING *
            """,
            artifact_id,
            payload["plugin_id"],
            payload.get("version", ""),
            payload.get("normalized_version", ""),
            payload["source_type"],
            payload["source_repo"],
            payload.get("source_ref", ""),
            payload.get("source_commit_sha", ""),
            payload["archive_sha256"],
            payload.get("tree_sha256", ""),
            int(payload.get("size_bytes") or 0),
            payload["quarantine_key"],
            path_suffix,
            payload.get("submitted_by"),
            dict(payload.get("submitted_by_snapshot") or {}),
            payload.get("base_artifact_id"),
            payload.get("supersedes_artifact_id"),
            payload.get("policy_version_id"),
            dict(payload.get("review_coverage") or {}),
            payload.get("suggested_category", ""),
            payload.get("category_confidence"),
            payload.get("category_reason", ""),
            payload.get("archive_root_id"),
        )

    async def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        return await self._load_artifact(self._pool(), artifact_id)

    async def get_registered_plugin_metadata(self, plugin_id: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            'SELECT desc_text AS "desc", author, repo FROM market_plugins WHERE id = $1',
            plugin_id,
        )
        return _record(row) if row else None

    async def get_publication_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        return await self._load_artifact(self._pool(), artifact_id, publication_context=True)

    @staticmethod
    async def _load_artifact(
        connection: asyncpg.Pool | ConnectionLike,
        artifact_id: str,
        *,
        publication_context: bool = False,
        lock: bool = False,
    ) -> dict[str, Any] | None:
        row = await connection.fetchrow(
            """
            SELECT a.*, """
            + _CAN_RETRY_PUBLISH_SQL
            + """ AS can_retry_publish,
                   p.name AS plugin_name,
                   p.author AS plugin_author,
                   p.repo AS plugin_repo,
                   p.hosting_mode,
                   p.repo_version,
                   p.repo_external_id,
                   COALESCE(p.metadata->'cdn_enabled', 'true'::jsonb) = 'true'::jsonb AS cdn_enabled,
                   COALESCE((p.metadata->>'cdn_generation')::integer, 0) AS cdn_generation,
                   p.metadata @> '{"cdn_whitelist": true}'::jsonb AS cdn_whitelist,
                   p.current_artifact_id,
                   p.metadata->>'logo_object_key' AS plugin_logo_object_key,
                   p.owner_user_id,
                   p.owner_github_login,
                   owner_user.role AS owner_role,
                   owner_user.github_id AS owner_github_id,
                   submitter_user.role AS submitter_role,
                   current.version AS published_version
              FROM plugin_artifacts a
              JOIN market_plugins p ON p.id = a.plugin_id
         LEFT JOIN market_users owner_user ON owner_user.id = p.owner_user_id
         LEFT JOIN market_users submitter_user ON submitter_user.id = a.submitted_by
         LEFT JOIN plugin_artifacts current ON current.id = p.current_artifact_id
             WHERE a.id = $1
            """
            + (" FOR NO KEY UPDATE OF a, p" if lock else ""),
            artifact_id,
        )
        if not row:
            return None
        artifact = _record(row)
        if not (lock or publication_context):
            return artifact
        proof = (artifact["submitted_by_snapshot"] or {}).get("repository_authorization") or {}
        whitelist = (
            artifact["cdn_whitelist"] and artifact["owner_user_id"] == artifact["submitted_by"]
        )
        if whitelist or (artifact["review_status"] == "approved" and _needs_binding_check(proof)):
            if lock and whitelist:
                owner = await connection.fetchrow(
                    "SELECT role, github_id FROM market_users WHERE id=$1 FOR SHARE",
                    artifact["owner_user_id"],
                )
                artifact["owner_role"] = artifact["submitter_role"] = (
                    owner["role"] if owner else None
                )
                artifact["owner_github_id"] = owner["github_id"] if owner else None
            share_lock = " FOR SHARE" if lock else ""
            subscription = await connection.fetchrow(
                """SELECT plugin_id, generation, state, "authorization"
                   FROM plugin_cdn_subscriptions WHERE plugin_id=$1"""
                + share_lock,
                artifact["plugin_id"],
            )
            repo_key = artifact["source_repo"]
            if lock:
                # Serialize a first binding with publication of a legacy unbound GitHub package.
                await connection.execute(
                    "SELECT pg_advisory_xact_lock_shared(hashtextextended($1, 0))",
                    f"git_binding:{repo_key.lower()}",
                )
            binding = await connection.fetchrow(
                """SELECT user_id, normalized_repo, repo_url, provider, repo_external_id, owner_id,
                          binding_generation, revoked_at FROM market_git_repository_bindings
                    WHERE lower(normalized_repo)=lower($1) ORDER BY binding_generation DESC LIMIT 1"""
                + share_lock,
                repo_key,
            )
            artifact["binding_valid"] = _publication_binding_valid(
                artifact, proof, subscription, binding
            )
            if whitelist:
                artifact["whitelist_identity"] = whitelist_identity(artifact, subscription, binding)
        if artifact["review_status"] == ReviewStatus.APPROVED.value:
            decision = await connection.fetchrow(
                """SELECT d.metadata, j.payload AS original_publish_payload
                     FROM review_decisions d
                LEFT JOIN artifact_jobs j ON j.artifact_id = d.artifact_id
                      AND (j.idempotency_key = 'publish:' || d.id
                           OR j.idempotency_key = 'publish:' || d.artifact_id
                           OR (d.metadata @> '{"cdn_whitelist": true}'::jsonb
                               AND j.idempotency_key = 'cdn-whitelist-publish:' || d.artifact_id))
                    WHERE d.artifact_id = $1 AND d.to_status = 'approved'
                      AND d.action IN ('approve', 'manual_approve', 'auto_approve')
                 ORDER BY d.created_at DESC, j.created_at LIMIT 1""",
                artifact_id,
            )
            if decision:
                artifact["approval_payload"] = decision["original_publish_payload"]
                if decision["metadata"].get("cdn_whitelist") is True:
                    artifact["whitelist_approval"] = _whitelist_audit(
                        decision["metadata"], decision["original_publish_payload"]
                    )
        return artifact

    async def cleanup_orphan(
        self, artifact_id: str | None, key: str, remove: Callable[[str], Awaitable[None]]
    ) -> bool:
        should_remove = False
        async with self._pool().acquire() as connection, connection.transaction():
            status = await connection.fetchval(
                "SELECT publication_status FROM plugin_artifacts WHERE id=$1 FOR UPDATE",
                artifact_id,
            )
            if status == "publishing":
                return False
            if key.startswith("plugin-assets/"):
                plugin = await connection.fetchrow(
                    """SELECT p.id, p.metadata->>'logo_object_key' AS logo FROM market_plugins p
                       JOIN plugin_artifacts a ON p.id=a.plugin_id WHERE a.id=$1 FOR UPDATE OF p""",
                    artifact_id,
                )
                if not plugin or plugin["logo"] == key:
                    return True
                if await connection.fetchval(
                    "SELECT 1 FROM plugin_artifacts WHERE plugin_id=$1 AND publication_status='publishing'",
                    plugin["id"],
                ):
                    return False
                should_remove = True
            elif not await connection.fetchval(
                "SELECT id FROM plugin_artifacts WHERE published_key=$1", key
            ):
                should_remove = True
        if should_remove:
            await remove(key)
        return True

    async def get_artifact_by_published_key(self, published_key: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM plugin_artifacts WHERE published_key = $1",
            published_key,
        )
        return _record(row) if row else None

    async def get_artifact_by_sha(
        self, plugin_id: str, archive_sha256: str
    ) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            SELECT a.*,
                   p.name AS plugin_name,
                   p.repo AS plugin_repo,
                   p.repo_version,
                   p.current_artifact_id,
                   p.owner_user_id,
                   p.owner_github_login,
                   current.version AS published_version
              FROM plugin_artifacts a
              JOIN market_plugins p ON p.id = a.plugin_id
         LEFT JOIN plugin_artifacts current ON current.id = p.current_artifact_id
             WHERE a.plugin_id = $1
               AND a.archive_sha256 = $2
               AND a.archive_root_id IS NULL
            """,
            plugin_id,
            archive_sha256,
        )
        return _record(row) if row else None

    async def list_user_artifacts(
        self, user_id: str, limit: int, offset: int
    ) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            SELECT a.*,
                   p.name AS plugin_name,
                   p.repo AS plugin_repo,
                   p.repo_version,
                   current.version AS published_version
              FROM plugin_artifacts a
              JOIN market_plugins p ON p.id = a.plugin_id
         LEFT JOIN plugin_artifacts current ON current.id = p.current_artifact_id
             WHERE p.owner_user_id = $1
                OR (COALESCE(p.owner_user_id, '') = '' AND a.submitted_by = $1)
                OR EXISTS (
                    SELECT 1 FROM plugin_management_grants g
                     WHERE g.grantee_user_id = $1 AND g.status = 'active'
                       AND g.owner_user_id = p.owner_user_id
                       AND (g.scope = 'all_future' OR EXISTS (
                           SELECT 1 FROM plugin_management_grant_plugins gp
                            WHERE gp.grant_id = g.id AND gp.plugin_id = p.id
                       ))
                )
          ORDER BY a.created_at DESC
             LIMIT $2 OFFSET $3
            """,
            user_id,
            limit,
            offset,
        )
        return [_record(row) for row in rows]

    async def list_review_queue(
        self,
        *,
        review_status: str = "",
        risk_level: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            SELECT a.*,
                   p.name AS plugin_name,
                   p.repo AS plugin_repo,
                   p.repo_version,
                   p.owner_user_id,
                   p.owner_github_login,
                   current.version AS published_version
              FROM plugin_artifacts a
              JOIN market_plugins p ON p.id = a.plugin_id
         LEFT JOIN plugin_artifacts current ON current.id = p.current_artifact_id
             WHERE p.status <> 'unlisted' AND ($1 = '' OR a.review_status = $1)
               AND ($2 = '' OR a.risk_level = $2)
          ORDER BY a.created_at ASC
             LIMIT $3 OFFSET $4
            """,
            review_status,
            risk_level,
            limit,
            offset,
        )
        return [_record(row) for row in rows]

    async def list_artifact_groups(
        self, query: ArtifactGroupQuery
    ) -> ArtifactQueuePage[ArtifactGroup]:
        comparison, direction = ("<", "DESC") if query.before else (">", "ASC")
        rows = await self._pool().fetch(
            f"""
            WITH first_match AS (
                SELECT DISTINCT ON (a.plugin_id)
                       a.plugin_id, a.id, a.created_at,
                       count(*) OVER (PARTITION BY a.plugin_id) AS version_count
                  FROM plugin_artifacts a
                 WHERE {_QUEUE_FILTER_SQL}
              ORDER BY a.plugin_id, a.created_at, a.id COLLATE "C"
            ), ranked AS (
                SELECT f.*, row_number() OVER queue_order - 1 AS queue_offset,
                       lead(f.id) OVER queue_order IS NOT NULL AS has_next
                  FROM first_match f
                WINDOW queue_order AS (ORDER BY f.created_at, f.plugin_id COLLATE "C")
            )
            SELECT f.plugin_id, p.name AS plugin_name, p.repo AS plugin_repo,
                   f.version_count, f.id AS first_artifact_id, f.queue_offset, f.has_next
              FROM ranked f
              JOIN market_plugins p ON p.id = f.plugin_id
             WHERE $5::text IS NULL OR (f.created_at, f.plugin_id COLLATE "C") {comparison}
                   (SELECT created_at, plugin_id FROM plugin_artifacts WHERE id = $5)
          ORDER BY f.created_at {direction}, f.plugin_id COLLATE "C" {direction}
             LIMIT $3 OFFSET $4
            """,
            query.status,
            query.risk_level,
            query.limit,
            query.offset,
            query.after or query.before,
        )
        if query.before:
            rows.reverse()
        return ArtifactQueuePage[ArtifactGroup](
            items=[
                ArtifactGroup(**{key: row[key] for key in ArtifactGroup.model_fields})
                for row in rows
            ],
            limit=query.limit,
            offset=rows[0]["queue_offset"] if rows else query.offset,
            has_more=bool(rows and rows[-1]["has_next"]),
        )

    async def list_artifact_group_versions(
        self, plugin_id: str, query: ArtifactQueueQuery
    ) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            f"""
            SELECT a.*, p.name AS plugin_name, p.repo AS plugin_repo,
                   p.repo_version, p.owner_user_id, current.version AS published_version
              FROM plugin_artifacts a
              JOIN market_plugins p ON p.id = a.plugin_id
         LEFT JOIN plugin_artifacts current ON current.id = p.current_artifact_id
             WHERE {_QUEUE_FILTER_SQL} AND a.plugin_id = $3
          ORDER BY a.created_at, a.id COLLATE "C"
             LIMIT $4 OFFSET $5
            """,
            query.status,
            query.risk_level,
            plugin_id,
            query.limit + 1,
            query.offset,
        )
        return [_record(row) for row in rows]

    async def replace_artifact_files(
        self,
        artifact_id: str,
        files: Sequence[Mapping[str, Any]],
        tree_sha256: str,
    ) -> list[dict[str, Any]]:
        inserted: list[dict[str, Any]] = []
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    "DELETE FROM artifact_files WHERE artifact_id = $1", artifact_id
                )
                for item in files:
                    row = await connection.fetchrow(
                        """
                        INSERT INTO artifact_files (
                            id, artifact_id, path, language, mime_type, sha256,
                            size_bytes, line_count, is_text, content_key, flags,
                            is_entrypoint, is_reachable, graph_status, scan_summary
                        )
                        VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                            $11::jsonb, $12, $13, $14, $15::jsonb
                        )
                        RETURNING *
                        """,
                        item.get("id") or new_domain_id("file"),
                        artifact_id,
                        item["path"],
                        item.get("language", ""),
                        item.get("mime_type", "application/octet-stream"),
                        item["sha256"],
                        int(item.get("size_bytes") or 0),
                        item.get("line_count"),
                        bool(item.get("is_text")),
                        item.get("content_key"),
                        dict(item.get("flags") or {}),
                        bool(item.get("is_entrypoint")),
                        bool(item.get("is_reachable")),
                        item.get("graph_status", "not_analyzed"),
                        dict(item.get("scan_summary") or {}),
                    )
                    inserted.append(_record(row))
                await connection.execute(
                    """
                    UPDATE plugin_artifacts
                       SET tree_sha256 = $2,
                           updated_at = now()
                     WHERE id = $1
                    """,
                    artifact_id,
                    tree_sha256,
                )
        return inserted

    async def update_artifact_manifest(
        self,
        artifact_id: str,
        *,
        version: str,
        normalized_version: str,
        tree_sha256: str,
    ) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            UPDATE plugin_artifacts
               SET version = $2,
                   normalized_version = $3,
                   tree_sha256 = $4,
                   updated_at = now()
             WHERE id = $1
               AND review_status = 'prechecking'
         RETURNING *
            """,
            artifact_id,
            version,
            normalized_version,
            tree_sha256,
        )
        return _record(row) if row else None

    async def list_artifact_files(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            "SELECT * FROM artifact_files WHERE artifact_id = $1 ORDER BY path",
            artifact_id,
        )
        return [_record(row) for row in rows]

    async def get_artifact_file(self, artifact_id: str, file_id: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM artifact_files WHERE artifact_id = $1 AND id = $2",
            artifact_id,
            file_id,
        )
        return _record(row) if row else None

    async def get_artifact_category_state(self, artifact_id: str) -> dict[str, Any] | None:
        row = await self._pool().fetchrow(
            """
            SELECT p.category,
                   p.category_source,
                   CASE
                       WHEN p.metadata->>'category_explicit' = 'false' THEN false
                       ELSE true
                   END AS category_explicit,
                   p.suggested_category,
                   p.category_confidence,
                   p.category_reason
              FROM plugin_artifacts a
              JOIN market_plugins p ON p.id = a.plugin_id
             WHERE a.id = $1
            """,
            artifact_id,
        )
        return _record(row) if row else None

    async def apply_category_suggestion(
        self,
        artifact_id: str,
        *,
        suggested_category: str,
        confidence: float,
        reason: str,
        minimum_confidence: float,
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                artifact = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET suggested_category = $2,
                           category_confidence = $3,
                           category_reason = $4,
                           updated_at = now()
                     WHERE id = $1
                       AND review_status = 'scanning'
                 RETURNING *
                    """,
                    artifact_id,
                    suggested_category,
                    confidence,
                    reason,
                )
                if artifact is None:
                    return None
                plugin = await connection.fetchrow(
                    """
                    WITH target AS (
                        SELECT p.id,
                               (
                                   $2 <> 'other'
                                   AND $3::numeric >= $5::numeric
                                   AND (
                                       p.category_source = 'ai'
                                       OR (
                                           p.category = 'other'
                                           AND p.category_source = 'user'
                                           AND COALESCE(
                                               p.metadata->>'category_explicit', 'true'
                                           ) = 'false'
                                       )
                                   )
                               ) AS should_apply
                          FROM market_plugins p
                          JOIN plugin_artifacts a ON a.plugin_id = p.id
                         WHERE a.id = $1
                           FOR UPDATE OF p
                    )
                    UPDATE market_plugins p
                       SET suggested_category = $2,
                           category_confidence = $3::numeric,
                           category_reason = $4,
                           category = CASE
                               WHEN target.should_apply THEN $2
                               ELSE p.category
                           END,
                           category_source = CASE
                               WHEN target.should_apply THEN 'ai'
                               ELSE p.category_source
                           END,
                           updated_at = now()
                      FROM target
                     WHERE p.id = target.id
                 RETURNING p.category,
                           p.category_source,
                           p.suggested_category,
                           p.category_confidence,
                           p.category_reason,
                           target.should_apply AS category_applied
                    """,
                    artifact_id,
                    suggested_category,
                    confidence,
                    reason,
                    minimum_confidence,
                )
                if plugin is None:
                    raise RuntimeError("artifact_plugin_missing")
        return {"artifact": _record(artifact), **_record(plugin)}

    async def create_review_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                idempotency_key = payload.get("idempotency_key")
                if idempotency_key:
                    existing = await connection.fetchrow(
                        """
                        SELECT * FROM review_runs
                         WHERE idempotency_key = $1
                        """,
                        idempotency_key,
                    )
                    if existing and (
                        str(existing["artifact_id"]) != str(payload["artifact_id"])
                        or str(existing["type"]) != str(payload["type"])
                    ):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                artifact = await connection.fetchrow(
                    "SELECT policy_version_id, review_status FROM plugin_artifacts WHERE id=$1 FOR SHARE",
                    payload["artifact_id"],
                )
                if not artifact:
                    raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                if artifact["review_status"] == "withdrawn":
                    raise ValueError("artifact_not_reviewable")
                policy_version_id = _resolved_policy_snapshot(
                    artifact["policy_version_id"],
                    payload.get("policy_version_id"),
                )
                row = await connection.fetchrow(
                    """
                    INSERT INTO review_runs (
                        id, artifact_id, type, status, attempt, ruleset_version,
                        model, summary, raw_result, raw_result_key, error_code, started_at,
                        completed_at, tool_name, tool_version, policy_version_id, input_sha256,
                        output_sha256, coverage, prompt_version, result_schema_version,
                        container_image_digest, astrbot_version, python_version, platform,
                        dependency_snapshot_sha256, worker_id, idempotency_key
                    )
                    VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10, $11,
                        CASE WHEN $4 = 'running' THEN now() ELSE NULL END,
                        CASE
                            WHEN $4 IN ('succeeded', 'failed', 'timed_out', 'cancelled')
                            THEN now()
                            ELSE NULL
                        END,
                        $12, $13, $14, $15, $16, $17::jsonb, $18, $19, $20,
                        $21, $22, $23, $24, $25, $26
                    )
                    ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL
                    DO UPDATE SET idempotency_key = EXCLUDED.idempotency_key
                    RETURNING *
                    """,
                    payload.get("id") or new_domain_id("run"),
                    payload["artifact_id"],
                    payload["type"],
                    payload.get("status", "queued"),
                    int(payload.get("attempt") or 1),
                    payload.get("ruleset_version", ""),
                    payload.get("model", ""),
                    payload.get("summary", ""),
                    dict(payload.get("raw_result") or {}),
                    payload.get("raw_result_key"),
                    payload.get("error_code", ""),
                    payload.get("tool_name", ""),
                    payload.get("tool_version", ""),
                    policy_version_id,
                    payload.get("input_sha256", ""),
                    payload.get("output_sha256", ""),
                    dict(payload.get("coverage") or {}),
                    payload.get("prompt_version", ""),
                    payload.get("result_schema_version", ""),
                    payload.get("container_image_digest", ""),
                    payload.get("astrbot_version", ""),
                    payload.get("python_version", ""),
                    payload.get("platform", ""),
                    payload.get("dependency_snapshot_sha256", ""),
                    payload.get("worker_id", ""),
                    payload.get("idempotency_key"),
                )
        saved = _record(row)
        if (
            str(saved["artifact_id"]) != str(payload["artifact_id"])
            or str(saved["type"]) != str(payload["type"])
            or saved.get("policy_version_id") != policy_version_id
        ):
            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
        return saved

    async def complete_review_run(
        self, run_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        withdrawal_codes = list(_WITHDRAWAL_ERROR_CODES)
        row = await self._pool().fetchrow(
            """
            UPDATE review_runs
               SET status = $2,
                   summary = $3,
                   raw_result = $4::jsonb,
                   raw_result_key = $5,
                   error_code = $6,
                   output_sha256 = COALESCE(NULLIF($7, ''), output_sha256),
                   coverage = COALESCE($8::jsonb, coverage),
                   container_image_digest = COALESCE(NULLIF($9, ''), container_image_digest),
                   dependency_snapshot_sha256 = COALESCE(
                       NULLIF($10, ''), dependency_snapshot_sha256
                   ),
                   worker_id = COALESCE(NULLIF($11, ''), worker_id),
                   input_sha256 = COALESCE(NULLIF($12, ''), input_sha256),
                   ruleset_version = COALESCE(NULLIF($13, ''), ruleset_version),
                   completed_at = now()
             WHERE id = $1
               AND error_code NOT IN ('manual_review_completed', 'author_rereview')
               AND NOT (status = 'cancelled' AND error_code = ANY($14::text[]))
         RETURNING *
            """,
            run_id,
            payload["status"],
            payload.get("summary", ""),
            dict(payload.get("raw_result") or {}),
            payload.get("raw_result_key"),
            payload.get("error_code", ""),
            payload.get("output_sha256", ""),
            dict(payload["coverage"]) if "coverage" in payload else None,
            payload.get("container_image_digest", ""),
            payload.get("dependency_snapshot_sha256", ""),
            payload.get("worker_id", ""),
            payload.get("input_sha256", ""),
            payload.get("ruleset_version", ""),
            withdrawal_codes,
        )
        if row is None:
            row = await self._pool().fetchrow(
                """SELECT * FROM review_runs
                    WHERE id = $1 AND status = 'cancelled' AND error_code = ANY($2::text[])""",
                run_id,
                withdrawal_codes,
            )
        return _record(row) if row else None

    async def list_review_runs(
        self, artifact_id: str, *, include_shadow: bool = False
    ) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            "SELECT * FROM review_runs WHERE artifact_id = $1 AND superseded_at IS NULL "
            "AND ($2::boolean OR tool_name <> 'runtime-shadow') ORDER BY created_at",
            artifact_id,
            include_shadow,
        )
        return [_record(row) for row in rows]

    async def fail_open_review_runs(
        self,
        artifact_id: str,
        run_type: str,
        *,
        error_code: str,
        summary: str,
        run_id: str = "",
    ) -> int:
        result = await self._pool().execute(
            """
            UPDATE review_runs
               SET status = 'failed',
                   error_code = $3,
                   summary = $4,
                   completed_at = now()
             WHERE artifact_id = $1
               AND type = $2
               AND ($5 = '' OR id = $5)
               AND status IN ('queued', 'running')
            """,
            artifact_id,
            run_type,
            error_code,
            summary,
            run_id,
        )
        return int(result.rsplit(" ", 1)[-1])

    async def replace_findings(
        self,
        artifact_id: str,
        run_id: str,
        findings: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        saved: list[dict[str, Any]] = []
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                run = await connection.fetchrow(
                    "SELECT type FROM review_runs WHERE id = $1 AND artifact_id = $2",
                    run_id,
                    artifact_id,
                )
                if not run:
                    raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                default_source = _finding_source_for_run(str(run["type"]))
                for finding in findings:
                    row = await connection.fetchrow(
                        """
                        INSERT INTO review_findings (
                            id, artifact_id, run_id, fingerprint, rule_id, file_path,
                            line_start, line_end, severity, category, message, suggestion,
                            evidence_excerpt, confidence, status, metadata, source,
                            deterministic, file_id, file_sha256,
                            affects_current_release, correlation
                        )
                        VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                            $13, $14, $15, $16::jsonb, $17, $18, $19, $20,
                            $21, $22::jsonb
                        )
                        ON CONFLICT (artifact_id, fingerprint) DO UPDATE
                           SET run_id = EXCLUDED.run_id,
                               rule_id = EXCLUDED.rule_id,
                               file_path = EXCLUDED.file_path,
                               line_start = EXCLUDED.line_start,
                               line_end = EXCLUDED.line_end,
                               severity = EXCLUDED.severity,
                               category = EXCLUDED.category,
                               message = EXCLUDED.message,
                               suggestion = EXCLUDED.suggestion,
                               evidence_excerpt = EXCLUDED.evidence_excerpt,
                               confidence = EXCLUDED.confidence,
                               metadata = EXCLUDED.metadata,
                               source = EXCLUDED.source,
                               deterministic = EXCLUDED.deterministic,
                               file_id = EXCLUDED.file_id,
                               file_sha256 = EXCLUDED.file_sha256
                        RETURNING *
                        """,
                        finding.get("id") or new_domain_id("finding"),
                        artifact_id,
                        run_id,
                        finding["fingerprint"],
                        finding.get("rule_id", ""),
                        finding.get("file_path", ""),
                        finding.get("line_start"),
                        finding.get("line_end"),
                        finding["severity"],
                        finding.get("category", ""),
                        finding["message"],
                        finding.get("suggestion", ""),
                        finding.get("evidence_excerpt", ""),
                        finding.get("confidence"),
                        finding.get("status", "open"),
                        dict(finding.get("metadata") or {}),
                        finding.get("source", default_source),
                        bool(finding.get("deterministic", default_source != "llm")),
                        finding.get("file_id"),
                        finding.get("file_sha256"),
                        bool(finding.get("affects_current_release")),
                        dict(finding.get("correlation") or {}),
                    )
                    saved.append(_record(row))
                incoming_fingerprints = [str(item["fingerprint"]) for item in findings]
                if incoming_fingerprints:
                    await connection.execute(
                        """
                        DELETE FROM review_findings
                         WHERE run_id = $1
                           AND NOT (fingerprint = ANY($2::text[]))
                        """,
                        run_id,
                        incoming_fingerprints,
                    )
                else:
                    await connection.execute(
                        "DELETE FROM review_findings WHERE run_id = $1",
                        run_id,
                    )
        return saved

    async def list_findings(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            SELECT * FROM review_findings
             WHERE artifact_id = $1
               AND run_id IN (SELECT id FROM review_runs WHERE superseded_at IS NULL)
          ORDER BY CASE severity
                       WHEN 'critical' THEN 5
                       WHEN 'high' THEN 4
                       WHEN 'medium' THEN 3
                       WHEN 'low' THEN 2
                       ELSE 1
                   END DESC,
                   file_path,
                   line_start NULLS FIRST
            """,
            artifact_id,
        )
        return [_record(row) for row in rows]

    async def transition_review_status(
        self,
        artifact_id: str,
        target: str,
        *,
        risk_level: str | None = None,
        rejection_code: str | None = None,
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                current = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1 FOR UPDATE", artifact_id
                )
                if not current:
                    return None
                validate_review_transition(str(current["review_status"]), target)
                row = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET review_status = $2,
                           risk_level = COALESCE($3, risk_level),
                           rejection_code = COALESCE($4, rejection_code),
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    artifact_id,
                    target,
                    risk_level,
                    rejection_code,
                )
        return _record(row)

    async def transition_publication_status(
        self, artifact_id: str, target: str, *, expected_status: str | None = None
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                current = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1 FOR UPDATE", artifact_id
                )
                if not current:
                    return None
                if expected_status is not None and current["publication_status"] != expected_status:
                    return None
                validate_publication_transition(str(current["publication_status"]), target)
                row = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET publication_status = $2,
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    artifact_id,
                    target,
                )
        return _record(row)

    async def enqueue_job(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        pool = self._pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                artifact_id = payload.get("artifact_id")
                policy_version_id = payload.get("policy_version_id")
                artifact: asyncpg.Record | None = None
                if artifact_id:
                    artifact = await connection.fetchrow(
                        """SELECT a.policy_version_id, a.review_status, a.submitted_by_snapshot,
                               p.metadata AS cdn_settings, p.hosting_mode
                             FROM plugin_artifacts a JOIN market_plugins p ON p.id=a.plugin_id
                            WHERE a.id=$1 FOR SHARE OF a, p""",
                        artifact_id,
                    )
                    if not artifact:
                        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                    if (
                        payload["type"] in REVIEW_JOB_TYPES
                        and artifact["review_status"] == "approved"
                        and not is_shadow_collect(payload)
                    ):
                        raise ValueError("review_already_approved")
                    if (
                        artifact["review_status"] == "withdrawn"
                        and payload["type"] in REVIEW_JOB_TYPES
                    ):
                        raise ValueError("artifact_not_reviewable")
                    policy_version_id = _resolved_policy_snapshot(
                        artifact["policy_version_id"],
                        policy_version_id,
                    )
                row = await connection.fetchrow(
                    """
                    INSERT INTO artifact_jobs (
                        id, artifact_id, type, payload, max_attempts,
                        available_at, idempotency_key, policy_version_id, run_id, stage_name
                    )
                    VALUES (
                        $1, $2, $3, $4::jsonb, $5,
                        COALESCE($6::timestamptz, now()), $7, $8, $9, $10
                    )
                    ON CONFLICT (idempotency_key) DO UPDATE
                       SET idempotency_key = EXCLUDED.idempotency_key
                    RETURNING *
                    """,
                    payload.get("id") or new_domain_id("job"),
                    artifact_id,
                    payload["type"],
                    publication_payload(
                        artifact["cdn_settings"],
                        payload.get("payload") or {},
                        include_cdn_generation=artifact_has_cdn_binding(dict(artifact)),
                    )
                    if artifact is not None and payload["type"] == "publish"
                    else dict(payload.get("payload") or {}),
                    int(payload.get("max_attempts") or 3),
                    _as_datetime(payload.get("available_at")),
                    payload["idempotency_key"],
                    policy_version_id,
                    payload.get("run_id"),
                    payload.get("stage_name", ""),
                )
        saved = _record(row)
        if (
            str(saved.get("artifact_id") or "") != str(payload.get("artifact_id") or "")
            or str(saved["type"]) != str(payload["type"])
            or saved.get("policy_version_id") != policy_version_id
        ):
            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
        return saved

    async def retry_publication(
        self, artifact_id: str, *, reviewer: Mapping[str, Any], suppress_email: bool
    ) -> tuple[dict[str, Any], str] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                artifact = await self._load_artifact(connection, artifact_id, lock=True)
                if artifact is None:
                    return None
                jobs = await connection.fetch(
                    """SELECT * FROM artifact_jobs WHERE artifact_id=$1 AND type='publish'
                         AND superseded_at IS NULL ORDER BY created_at, id FOR UPDATE""",
                    artifact_id,
                )
                job = retry_publish_job(artifact, jobs, suppress_email=suppress_email)
                await self._check_version_slot(connection, artifact)
                job_id = await self._insert_initial_job(
                    connection, job, artifact["policy_version_id"]
                )
                await connection.execute(
                    """INSERT INTO review_decisions (
                        id,artifact_id,action,from_status,to_status,reason,reviewer_user_id,
                        reviewer_nickname,source,policy_version_id,policy_version,idempotency_key,metadata
                    ) VALUES ($1,$2,'retry_publish',$3,'publishing','管理员重试 CDN 发布',$4,$5,
                        'admin',$6,COALESCE((SELECT version FROM review_policies WHERE id=$6),'p1'),
                        $7,$8::jsonb)""",
                    new_domain_id("decision"),
                    artifact_id,
                    artifact["publication_status"],
                    reviewer["id"],
                    _reviewer_name(reviewer),
                    artifact["policy_version_id"],
                    job["idempotency_key"],
                    job["payload"],
                )
                return {**artifact, "can_retry_publish": False}, job_id

    async def list_artifact_jobs(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            "SELECT * FROM artifact_jobs WHERE artifact_id = $1 AND superseded_at IS NULL ORDER BY created_at",
            artifact_id,
        )
        return [_record(row) for row in rows]

    async def supersede_jobs(self, artifact_id: str, job_ids: Sequence[str]) -> int:
        ids = [str(job_id) for job_id in job_ids]
        if not ids:
            return 0
        rows = await self._pool().fetch(
            """UPDATE artifact_jobs
               SET superseded_at = now(), idempotency_key = idempotency_key || ':superseded:' || id,
                   updated_at = now()
               WHERE artifact_id = $1 AND id = ANY($2::text[]) AND superseded_at IS NULL
                 AND status NOT IN ('queued', 'running')
               RETURNING id""",
            artifact_id,
            ids,
        )
        return len(rows)

    async def has_runnable_jobs(self, now: datetime | None = None) -> bool:
        """Return whether any job currently satisfies the claim predicate."""
        time_sql = "now()" if now is None else "$1::timestamptz"
        args = () if now is None else (now,)
        row = await self._pool().fetchrow(
            f"""
            SELECT (
                EXISTS (
                    SELECT 1
                      FROM artifact_jobs
                     WHERE attempts < max_attempts
                       AND status = 'queued'
                       AND available_at <= {time_sql}
                )
                OR EXISTS (
                    SELECT 1
                      FROM artifact_jobs
                     WHERE attempts < max_attempts
                       AND status = 'running'
                       AND lease_expires_at IS NOT NULL
                       AND lease_expires_at <= {time_sql}
                )
            ) AS has_runnable
            """,
            *args,
        )
        return bool(row["has_runnable"])

    async def claim_jobs(
        self, worker_id: str, limit: int, lease_seconds: int
    ) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            WITH candidates AS (
                SELECT id
                  FROM artifact_jobs
                 WHERE attempts < max_attempts
                   AND (
                       (status = 'queued' AND available_at <= now())
                       OR (
                           status = 'running'
                           AND lease_expires_at IS NOT NULL
                           AND lease_expires_at <= now()
                       )
                   )
              ORDER BY available_at, created_at
                 FOR UPDATE SKIP LOCKED
                 LIMIT $2
            )
            UPDATE artifact_jobs jobs
               SET status = 'running',
                   attempts = jobs.attempts + 1,
                   lease_owner = $1,
                   lease_expires_at = now() + ($3 * interval '1 second'),
                   updated_at = now()
              FROM candidates
             WHERE jobs.id = candidates.id
         RETURNING jobs.*
            """,
            worker_id,
            limit,
            lease_seconds,
        )
        return [_record(row) for row in rows]

    async def renew_job_lease(self, job_id: str, worker_id: str, lease_seconds: int) -> bool:
        result = await self._pool().execute(
            """
            UPDATE artifact_jobs
               SET lease_expires_at = now() + ($3 * interval '1 second'),
                   updated_at = now()
             WHERE id = $1
               AND status = 'running'
               AND lease_owner = $2
            """,
            job_id,
            worker_id,
            lease_seconds,
        )
        return result.endswith(" 1")

    async def complete_job(self, job_id: str, worker_id: str) -> bool:
        result = await self._pool().execute(
            """
            UPDATE artifact_jobs
               SET status = 'succeeded',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   completed_at = now(),
                   updated_at = now()
             WHERE id = $1
               AND status = 'running'
               AND lease_owner = $2
            """,
            job_id,
            worker_id,
        )
        return result.endswith(" 1")

    async def fail_job(
        self,
        job_id: str,
        worker_id: str,
        *,
        error_code: str,
        error_message: str,
        retry: bool,
        retry_delay_seconds: int = 0,
    ) -> bool:
        result = await self._pool().execute(
            """
            UPDATE artifact_jobs
               SET status = CASE
                       WHEN $5 AND attempts < max_attempts THEN 'queued'
                       ELSE 'failed'
                   END,
                   available_at = CASE
                       WHEN $5 THEN now() + ($6 * interval '1 second')
                       ELSE available_at
                   END,
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   last_error_code = $3,
                   last_error = $4,
                   completed_at = CASE
                       WHEN $5 AND attempts < max_attempts THEN NULL
                       ELSE now()
                   END,
                   updated_at = now()
             WHERE id = $1
               AND status = 'running'
               AND lease_owner = $2
            """,
            job_id,
            worker_id,
            error_code,
            error_message,
            retry,
            retry_delay_seconds,
        )
        return result.endswith(" 1")

    async def decide_artifact(
        self,
        artifact_id: str,
        *,
        action: str,
        target_status: str,
        reason: str,
        reviewer: Mapping[str, Any] | None,
        idempotency_key: str,
        policy_version: str = "p1",
        policy_version_id: str | None = None,
        source: str | None = None,
        input_run_ids: Sequence[str] = (),
        input_fingerprints: Sequence[str] = (),
        coverage_sha256: str = "",
        metadata: Mapping[str, Any] | None = None,
        risk_level: str | None = None,
        rejection_code: str | None = None,
        notification: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        expected_target = review_target_for_decision(action)
        if expected_target is not None and expected_target.value != target_status:
            raise ValueError(ArtifactErrorCode.DECISION_TARGET_MISMATCH.value)
        decision_source = source or (
            "policy" if action in {"auto_reject", "auto_approve"} else "admin"
        )
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                existing = await connection.fetchrow(
                    "SELECT * FROM review_decisions WHERE idempotency_key = $1",
                    idempotency_key,
                )
                if existing:
                    if not _same_decision_request(
                        existing,
                        artifact_id=artifact_id,
                        action=action,
                        target_status=target_status,
                        reason=reason,
                        reviewer=reviewer,
                    ):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    row = await connection.fetchrow(
                        "SELECT * FROM plugin_artifacts WHERE id = $1", existing["artifact_id"]
                    )
                    return _record(row) if row else None
                current = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1 FOR UPDATE", artifact_id
                )
                if not current:
                    return None
                effective_policy_id = _resolved_policy_snapshot(
                    current["policy_version_id"],
                    policy_version_id,
                )
                effective_policy_version = policy_version
                if effective_policy_id:
                    policy_row = await connection.fetchrow(
                        "SELECT version FROM review_policies WHERE id = $1",
                        effective_policy_id,
                    )
                    if not policy_row:
                        raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                    effective_policy_version = str(policy_row["version"])
                if ReviewStatus(str(current["review_status"])) in TERMINAL_REVIEW_STATUSES:
                    raise ArtifactStateError(
                        ArtifactErrorCode.ARTIFACT_ALREADY_DECIDED,
                        str(current["review_status"]),
                        target_status,
                    )
                validate_review_transition(str(current["review_status"]), target_status)
                await connection.execute(
                    """
                    INSERT INTO review_decisions (
                        id, artifact_id, action, from_status, to_status, reason,
                        reviewer_user_id, reviewer_nickname, policy_version, idempotency_key,
                        source, policy_version_id, input_run_ids, input_fingerprints,
                        coverage_sha256, metadata
                    )
                    VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                        $11, $12, $13::text[], $14::text[], $15, $16::jsonb
                    )
                    """,
                    new_domain_id("decision"),
                    artifact_id,
                    action,
                    current["review_status"],
                    target_status,
                    reason,
                    (reviewer or {}).get("id"),
                    _reviewer_name(reviewer),
                    effective_policy_version,
                    idempotency_key,
                    decision_source,
                    effective_policy_id,
                    list(input_run_ids),
                    list(input_fingerprints),
                    coverage_sha256,
                    dict(metadata or {}),
                )
                row = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET review_status = $2,
                           risk_level = COALESCE($3, risk_level),
                           rejection_code = COALESCE($4, rejection_code),
                           download_url = CASE WHEN $2 = 'approved' THEN download_url ELSE NULL END,
                           published_key = CASE WHEN $2 = 'approved' THEN published_key ELSE NULL END,
                           reviewed_at = now(),
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    artifact_id,
                    target_status,
                    risk_level,
                    rejection_code,
                )
                if ReviewStatus(target_status) in TERMINAL_REVIEW_STATUSES:
                    is_manual = decision_source == "admin" or action in {
                        "approve",
                        "reject",
                        "request_changes",
                        "emergency_override",
                    }
                    await _pg_close_external_review_for_decision(
                        connection,
                        artifact_id=artifact_id,
                        terminal_status="manual_decided" if is_manual else "cancelled",
                        terminal_reason=action,
                        cancel_running_control_jobs=is_manual,
                    )
                await connection.execute(
                    """
                    UPDATE review_comments
                       SET locked_at = COALESCE(locked_at, now()),
                           updated_at = now()
                     WHERE artifact_id = $1
                       AND locked_at IS NULL
                    """,
                    artifact_id,
                )
                if notification is not None:
                    await self._insert_outbox(connection, notification)
        return _record(row)

    async def approve_artifact(
        self,
        artifact_id: str,
        *,
        reviewer: Mapping[str, Any],
        reason: str,
        expected_version: str,
        expected_archive_sha256: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        if not reason or not reason.strip():
            raise ValueError("review_reason_required")
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                existing = await connection.fetchrow(
                    "SELECT artifact_id FROM review_decisions WHERE idempotency_key = $1",
                    idempotency_key,
                )
                if existing:
                    if str(existing["artifact_id"]) != artifact_id:
                        raise ValueError("idempotency_key_conflict")
                    row = await connection.fetchrow(
                        "SELECT * FROM plugin_artifacts WHERE id = $1", existing["artifact_id"]
                    )
                    return _record(row) if row else None

                current = await self._load_artifact(connection, artifact_id, lock=True)
                if not current:
                    return None
                existing = await connection.fetchrow(
                    "SELECT artifact_id FROM review_decisions WHERE idempotency_key = $1",
                    idempotency_key,
                )
                if existing:
                    if str(existing["artifact_id"]) != artifact_id:
                        raise ValueError("idempotency_key_conflict")
                    return _record(current)
                if str(current["review_status"]) != ReviewStatus.PENDING_REVIEW.value:
                    raise ArtifactStateError(
                        "artifact_not_pending_review",
                        str(current["review_status"]),
                        ReviewStatus.APPROVED.value,
                    )
                if (
                    reviewer.get("role") != "core_admin"
                    and is_admin(reviewer)
                    and await _pg_has_collaborator_grant(connection, current, reviewer)
                ):
                    raise ArtifactStateError(
                        "self_approval_forbidden",
                        str(current["review_status"]),
                        ReviewStatus.APPROVED.value,
                    )
                if (current["version"], current["archive_sha256"]) != (
                    expected_version,
                    expected_archive_sha256,
                ):
                    raise ValueError("artifact_identity_changed")
                if cdn_binding_is_stale(current):
                    withdrawn = await self._withdraw_artifact_in_connection(
                        connection,
                        artifact_id,
                        reason=reason,
                        reviewer=reviewer,
                        idempotency_key=idempotency_key,
                        audit_action="manual_approve",
                        cancel_code=CdnPublicationError.code,
                        cancel_message=CDN_WITHDRAWAL_MESSAGE,
                    )
                    if withdrawn is None:
                        return None
                    return withdrawn
                payload = approved_publish_payload(current)
                await self._check_version_slot(connection, current)

                effective_policy_id = str(current["policy_version_id"] or "") or None
                effective_policy_version = "p1"
                if effective_policy_id:
                    policy_row = await connection.fetchrow(
                        "SELECT version FROM review_policies WHERE id = $1",
                        effective_policy_id,
                    )
                    if not policy_row:
                        raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                    effective_policy_version = str(policy_row["version"])

                run_rows = await connection.fetch(
                    """
                    SELECT type, bool_or(status = 'succeeded') AS succeeded
                      FROM review_runs
                     WHERE artifact_id = $1
                       AND type IN ('precheck', 'static')
                       AND policy_version_id IS NOT DISTINCT FROM $2
                  GROUP BY type
                    """,
                    artifact_id,
                    effective_policy_id,
                )
                succeeded = {str(run["type"]) for run in run_rows if bool(run["succeeded"])}
                manual_mode = (
                    str((current["review_coverage"] or {}).get("review_mode") or "") == "manual"
                )
                required_runs = {"precheck"} if manual_mode else {"precheck", "static"}
                if not required_runs.issubset(succeeded):
                    raise ValueError("required_review_runs_missing")

                await connection.execute(
                    """
                    INSERT INTO review_decisions (
                        id, artifact_id, action, from_status, to_status, reason,
                        reviewer_user_id, reviewer_nickname, policy_version, idempotency_key,
                        source, policy_version_id, metadata
                    )
                    VALUES (
                        $1, $2, 'approve', $3, 'approved', $4, $5, $6,
                        $7, $8, 'admin', $9, $10::jsonb
                    )
                    """,
                    new_domain_id("decision"),
                    artifact_id,
                    current["review_status"],
                    reason,
                    reviewer.get("id"),
                    _reviewer_name(reviewer),
                    effective_policy_version,
                    idempotency_key,
                    effective_policy_id,
                    payload,
                )
                approved = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET review_status = 'approved',
                           reviewed_at = now(),
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    artifact_id,
                )
                await _pg_close_external_review_for_decision(
                    connection,
                    artifact_id=artifact_id,
                    terminal_status="manual_decided",
                    terminal_reason="approve",
                    cancel_running_control_jobs=True,
                )
                await connection.execute(
                    """
                    UPDATE review_comments
                       SET locked_at = COALESCE(locked_at, now()),
                           updated_at = now()
                     WHERE artifact_id = $1
                       AND locked_at IS NULL
                    """,
                    artifact_id,
                )
                publish_job = await connection.fetchrow(
                    """
                    INSERT INTO artifact_jobs (
                        id, artifact_id, type, payload, max_attempts, idempotency_key,
                        policy_version_id
                    )
                    VALUES ($1, $2, 'publish', $3::jsonb, 5, $4, $5)
                    ON CONFLICT (idempotency_key) DO UPDATE
                       SET idempotency_key = EXCLUDED.idempotency_key
                    RETURNING artifact_id, type, policy_version_id
                    """,
                    new_domain_id("job"),
                    artifact_id,
                    payload,
                    f"publish:{artifact_id}",
                    effective_policy_id,
                )
                _check_publish_job(publish_job, artifact_id, effective_policy_id)
        return _record(approved)

    async def auto_approve_artifact(
        self,
        artifact_id: str,
        *,
        reason: str,
        expected_archive_sha256: str,
        expected_version: str,
        idempotency_key: str,
        policy_version_id: str,
        input_run_ids: Sequence[str],
        input_fingerprints: Sequence[str],
        coverage_sha256: str,
        metadata: Mapping[str, Any],
        risk_level: str,
    ) -> dict[str, Any] | None:
        if not input_run_ids:
            raise ValueError("required_review_runs_missing")
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                existing = await connection.fetchrow(
                    "SELECT artifact_id FROM review_decisions WHERE idempotency_key = $1",
                    idempotency_key,
                )
                if existing:
                    if str(existing["artifact_id"]) != artifact_id:
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    row = await connection.fetchrow(
                        "SELECT * FROM plugin_artifacts WHERE id = $1",
                        artifact_id,
                    )
                    return _record(row) if row else None

                current = await self._load_artifact(connection, artifact_id, lock=True)
                if not current:
                    return None
                existing = await connection.fetchrow(
                    "SELECT artifact_id FROM review_decisions WHERE idempotency_key = $1",
                    idempotency_key,
                )
                if existing:
                    if str(existing["artifact_id"]) != artifact_id:
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    return _record(current)
                if str(current["review_status"]) != ReviewStatus.SCANNING.value:
                    raise ArtifactStateError(
                        ArtifactErrorCode.ARTIFACT_ALREADY_DECIDED,
                        str(current["review_status"]),
                        ReviewStatus.APPROVED.value,
                    )
                effective_policy_id = _resolved_policy_snapshot(
                    current["policy_version_id"],
                    policy_version_id,
                )
                if not effective_policy_id:
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                policy_row = await connection.fetchrow(
                    "SELECT version, policy FROM review_policies WHERE id = $1",
                    effective_policy_id,
                )
                if not policy_row:
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                policy_doc = _mapping_or_empty(policy_row["policy"])
                ocr_cfg = _mapping_or_empty(policy_doc.get("ocr"))
                optional_ocr_allowed = str(ocr_cfg.get("mode") or "") == "optional" or (
                    is_declaration_free_policy_doc(policy_doc)
                )
                if (current["version"], current["archive_sha256"]) != (
                    expected_version,
                    expected_archive_sha256,
                ):
                    raise ValueError("artifact_identity_changed")
                payload = approved_publish_payload(current)
                await self._check_version_slot(connection, current)

                unique_run_ids = sorted(set(input_run_ids))
                run_rows = await connection.fetch(
                    """
                    SELECT id, type, status, coverage
                      FROM review_runs
                     WHERE id = ANY($1::text[])
                       AND artifact_id = $2
                       AND policy_version_id = $3
                    """,
                    unique_run_ids,
                    artifact_id,
                    effective_policy_id,
                )
                if {str(item["id"]) for item in run_rows} != set(unique_run_ids) or any(
                    not _is_valid_auto_approve_run(item, optional_ocr_allowed=optional_ocr_allowed)
                    for item in run_rows
                ):
                    raise ValueError("required_review_runs_invalid")

                await connection.execute(
                    """
                    INSERT INTO review_decisions (
                        id, artifact_id, action, from_status, to_status, reason,
                        reviewer_user_id, reviewer_nickname, policy_version,
                        idempotency_key, source, policy_version_id, input_run_ids,
                        input_fingerprints, coverage_sha256, metadata
                    )
                    VALUES (
                        $1, $2, 'auto_approve', $3, 'approved', $4,
                        NULL, '自动策略', $5, $6, 'policy', $7,
                        $8::text[], $9::text[], $10, $11::jsonb
                    )
                    """,
                    new_domain_id("decision"),
                    artifact_id,
                    current["review_status"],
                    reason,
                    str(policy_row["version"]),
                    idempotency_key,
                    effective_policy_id,
                    unique_run_ids,
                    sorted(set(input_fingerprints)),
                    coverage_sha256,
                    {**metadata, **payload},
                )
                approved = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET review_status = 'approved',
                           risk_level = $2,
                           reviewed_at = now(),
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    artifact_id,
                    risk_level,
                )
                await _pg_close_external_review_for_decision(
                    connection,
                    artifact_id=artifact_id,
                    terminal_status="cancelled",
                    terminal_reason="auto_approve",
                    cancel_running_control_jobs=False,
                )
                await connection.execute(
                    """
                    UPDATE review_comments
                       SET locked_at = COALESCE(locked_at, now()),
                           updated_at = now()
                     WHERE artifact_id = $1
                       AND locked_at IS NULL
                    """,
                    artifact_id,
                )
                publish_job = await connection.fetchrow(
                    """
                    INSERT INTO artifact_jobs (
                        id, artifact_id, type, payload, max_attempts,
                        idempotency_key, policy_version_id
                    )
                    VALUES ($1, $2, 'publish', $3::jsonb, 5, $4, $5)
                    ON CONFLICT (idempotency_key) DO UPDATE
                       SET idempotency_key = EXCLUDED.idempotency_key
                    RETURNING artifact_id, type, policy_version_id
                    """,
                    new_domain_id("job"),
                    artifact_id,
                    payload,
                    f"publish:{artifact_id}",
                    effective_policy_id,
                )
                _check_publish_job(publish_job, artifact_id, effective_policy_id)
        return _record(approved)

    async def prepare_whitelist_publication(
        self,
        artifact: Mapping[str, Any],
        inspection: PrecheckResult | None,
        *,
        expected_repo_version: str,
        expected_cdn_generation: int,
    ) -> bool:
        artifact_id = artifact["id"]
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                current = await self._load_artifact(connection, artifact_id, lock=True)
                if not current or current["review_status"] != ReviewStatus.QUARANTINED.value:
                    return bool(current and current.get("whitelist_approval"))
                if current["publication_status"] != PublicationStatus.UNPUBLISHED.value:
                    return False
                if not should_approve_whitelist(
                    current, artifact, inspection, expected_repo_version, expected_cdn_generation
                ):
                    await self._insert_initial_job(
                        connection, precheck_job(artifact_id), current["policy_version_id"]
                    )
                    await self._insert_outbox(connection, _submitted_event(current))
                    await connection.execute(
                        "UPDATE plugin_artifacts SET review_status='prechecking', updated_at=now() WHERE id=$1",
                        artifact_id,
                    )
                    return False
                assert inspection is not None
                await self._check_version_slot(
                    connection, {**current, "normalized_version": inspection.normalized_version}
                )
                await connection.execute(
                    """INSERT INTO review_decisions (
                           id, artifact_id, action, from_status, to_status, reason, reviewer_nickname,
                           source, policy_version, idempotency_key, metadata, policy_version_id
                       ) VALUES ($1, $2, 'auto_approve', 'quarantined', 'approved',
                           '发布作业验证隔离包并复核管理员白名单', '管理员白名单直发',
                           'system', COALESCE((SELECT version FROM review_policies WHERE id=$5), 'p1'),
                           $3, $4::jsonb, $5)""",
                    new_domain_id("decision"),
                    artifact_id,
                    f"cdn-whitelist-approve:{artifact_id}",
                    approval_metadata(current, inspection),
                    current["policy_version_id"],
                )
                await connection.execute(
                    """UPDATE plugin_artifacts SET review_status='approved', risk_level='low',
                              publication_status='publishing',
                              version=$2, normalized_version=$3, tree_sha256=$4,
                              reviewed_at=now(), updated_at=now() WHERE id=$1""",
                    artifact_id,
                    inspection.version,
                    inspection.normalized_version,
                    inspection.tree_sha256,
                )
                return True

    async def request_revoke_artifact(
        self,
        artifact_id: str,
        *,
        reason: str,
        reviewer: Mapping[str, Any],
        idempotency_key: str,
        historical: bool = False,
        source: str = "admin",
        input_fingerprints: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        finding_link: Mapping[str, Any] | None = None,
        notification: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        decision_metadata = dict(metadata or {})
        if historical:
            if finding_link:
                raise ValueError(ArtifactErrorCode.STABLE_RELEASE_CORRELATION_REQUIRED.value)
            decision_metadata["historical"] = True
        fingerprints = [str(item) for item in input_fingerprints if str(item)]
        link_payload = dict(finding_link or {})
        notification_payload = dict(notification or {})
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                current = await connection.fetchrow(
                    """
                    SELECT a.*, p.current_artifact_id
                      FROM plugin_artifacts a
                      JOIN market_plugins p ON p.id = a.plugin_id
                     WHERE a.id = $1
                     FOR UPDATE OF a, p
                    """,
                    artifact_id,
                )
                if not current:
                    return None
                existing = await connection.fetchrow(
                    "SELECT * FROM review_decisions WHERE idempotency_key = $1",
                    idempotency_key,
                )
                if existing:
                    if not _same_revoke_request(
                        existing,
                        artifact_id=artifact_id,
                        reason=reason,
                        reviewer=reviewer,
                        source=source,
                        input_fingerprints=fingerprints,
                        metadata=decision_metadata,
                    ):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    if link_payload:
                        link_event = await connection.fetchrow(
                            "SELECT * FROM review_finding_events WHERE idempotency_key = $1",
                            link_payload["idempotency_key"],
                        )
                        if not link_event or not _same_finding_link_request(
                            link_event, link_payload
                        ):
                            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    if notification_payload:
                        outbox_event = await connection.fetchrow(
                            "SELECT * FROM outbox_events WHERE dedupe_key = $1",
                            notification_payload["dedupe_key"],
                        )
                        if not outbox_event or not _same_outbox_request(
                            outbox_event, notification_payload
                        ):
                            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    return _record(current)
                is_current = current["current_artifact_id"] == artifact_id
                if historical and is_current:
                    raise ValueError("artifact_is_current_release")
                if not historical and not is_current:
                    raise ArtifactStateError(
                        "artifact_not_current_release",
                        str(current["publication_status"]),
                        PublicationStatus.REVOKING.value,
                    )
                validate_publication_transition(
                    str(current["publication_status"]), PublicationStatus.REVOKING.value
                )
                effective_policy_id = str(current["policy_version_id"] or "") or None
                effective_policy_version = "p1"
                if effective_policy_id:
                    policy_row = await connection.fetchrow(
                        "SELECT version FROM review_policies WHERE id = $1",
                        effective_policy_id,
                    )
                    if not policy_row:
                        raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                    effective_policy_version = str(policy_row["version"])
                if link_payload:
                    finding = await connection.fetchrow(
                        """
                        SELECT finding.*, candidate.plugin_id AS candidate_plugin_id
                          FROM review_findings finding
                          JOIN plugin_artifacts candidate ON candidate.id = finding.artifact_id
                         WHERE finding.id = $1
                           AND finding.artifact_id = $2
                         FOR UPDATE OF finding
                        """,
                        link_payload["finding_id"],
                        link_payload["candidate_artifact_id"],
                    )
                    if not finding:
                        raise ValueError("artifact_finding_not_found")
                    if str(finding["candidate_plugin_id"] or "") != str(current["plugin_id"]):
                        raise ValueError(
                            ArtifactErrorCode.STABLE_RELEASE_CORRELATION_REQUIRED.value
                        )
                    target_status = str(link_payload.get("status") or finding["status"])
                    target_correlation = dict(link_payload.get("correlation") or {})
                    if (
                        str(finding["severity"] or "") != "critical"
                        or target_status not in {"open", "accepted"}
                        or link_payload.get("affects_current_release") is not True
                        or str(target_correlation.get("stable_artifact_id") or "") != artifact_id
                    ):
                        raise ValueError(
                            ArtifactErrorCode.STABLE_RELEASE_CORRELATION_REQUIRED.value
                        )
                    link_event = await connection.fetchrow(
                        "SELECT * FROM review_finding_events WHERE idempotency_key = $1",
                        link_payload["idempotency_key"],
                    )
                    if link_event:
                        if not _same_finding_link_request(link_event, link_payload) or (
                            str(finding["status"] or "") != target_status
                            or dict(finding["correlation"] or {}) != target_correlation
                            or not bool(finding["affects_current_release"])
                        ):
                            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    else:
                        if int(finding["version"]) != int(link_payload["expected_version"]):
                            raise ValueError(ArtifactErrorCode.FINDING_VERSION_CONFLICT.value)
                        if not _same_finding_snapshot(
                            finding, link_payload.get("expected_finding")
                        ):
                            raise ValueError(ArtifactErrorCode.FINDING_VERSION_CONFLICT.value)
                        event_type = (
                            "status_changed"
                            if str(finding["status"] or "") != target_status
                            else (
                                "current_release_linked"
                                if not bool(finding["affects_current_release"])
                                else "correlation_changed"
                            )
                        )
                        await connection.execute(
                            """
                            UPDATE review_findings
                               SET status = $2,
                                   correlation = $3::jsonb,
                                   affects_current_release = true,
                                   status_actor_user_id = $4,
                                   status_actor_nickname = $5,
                                   status_updated_at = now(),
                                   version = version + 1
                             WHERE id = $1
                            """,
                            finding["id"],
                            target_status,
                            target_correlation,
                            link_payload.get("actor_user_id"),
                            link_payload.get("actor_nickname", ""),
                        )
                        await connection.execute(
                            """
                            INSERT INTO review_finding_events (
                                id, finding_id, artifact_id, type, from_status, to_status,
                                actor_user_id, actor_nickname, actor_source, reason,
                                metadata, idempotency_key
                            )
                            VALUES (
                                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                                $11::jsonb, $12
                            )
                            """,
                            link_payload.get("id") or new_domain_id("finding_event"),
                            finding["id"],
                            finding["artifact_id"],
                            event_type,
                            finding["status"],
                            target_status,
                            link_payload.get("actor_user_id"),
                            link_payload.get("actor_nickname", ""),
                            link_payload.get("actor_source", "user"),
                            link_payload.get("reason", ""),
                            dict(link_payload.get("metadata") or {}),
                            link_payload["idempotency_key"],
                        )
                await connection.execute(
                    """
                    INSERT INTO review_decisions (
                        id, artifact_id, action, from_status, to_status, reason,
                        reviewer_user_id, reviewer_nickname, policy_version, idempotency_key,
                        source, policy_version_id, input_fingerprints, metadata
                    )
                    VALUES (
                        $1, $2, 'revoke', $3, 'revoking', $4, $5, $6,
                        $7, $8, $9, $10, $11::text[], $12::jsonb
                    )
                    """,
                    new_domain_id("decision"),
                    artifact_id,
                    current["publication_status"],
                    reason,
                    reviewer.get("id"),
                    _reviewer_name(reviewer),
                    effective_policy_version,
                    idempotency_key,
                    source,
                    effective_policy_id,
                    fingerprints,
                    decision_metadata,
                )
                revoking = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET publication_status = 'revoking',
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    artifact_id,
                )
                await connection.execute(
                    """
                    UPDATE market_plugins
                       SET status = 'unlisted',
                           updated_at = now()
                     WHERE id = $1
                       AND current_artifact_id = $2
                    """,
                    current["plugin_id"],
                    artifact_id,
                )
                revoke_job = await connection.fetchrow(
                    """
                    INSERT INTO artifact_jobs (
                        id, artifact_id, type, payload, max_attempts, idempotency_key,
                        policy_version_id
                    )
                    VALUES ($1, $2, 'revoke', $3::jsonb, 5, $4, $5)
                    ON CONFLICT (idempotency_key) DO UPDATE
                       SET idempotency_key = EXCLUDED.idempotency_key
                    RETURNING artifact_id, type, payload, policy_version_id
                    """,
                    new_domain_id("job"),
                    artifact_id,
                    {"reason": reason, **decision_metadata},
                    idempotency_key,
                    effective_policy_id,
                )
                if (
                    str(revoke_job["artifact_id"] or "") != artifact_id
                    or str(revoke_job["type"] or "") != JobType.REVOKE.value
                    or dict(revoke_job["payload"] or {}) != {"reason": reason, **decision_metadata}
                    or (str(revoke_job["policy_version_id"] or "") or None) != effective_policy_id
                ):
                    raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                if notification_payload:
                    outbox_event = await connection.fetchrow(
                        """
                        INSERT INTO outbox_events (
                            id, event_type, aggregate_type, aggregate_id,
                            recipient_user_id, payload, dedupe_key
                        )
                        VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)
                        ON CONFLICT (dedupe_key) DO UPDATE
                           SET dedupe_key = EXCLUDED.dedupe_key
                        RETURNING *
                        """,
                        notification_payload.get("id") or new_domain_id("outbox"),
                        notification_payload["event_type"],
                        notification_payload["aggregate_type"],
                        notification_payload["aggregate_id"],
                        notification_payload.get("recipient_user_id"),
                        dict(notification_payload.get("payload") or {}),
                        notification_payload["dedupe_key"],
                    )
                    if not _same_outbox_request(outbox_event, notification_payload):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
        return _record(revoking)

    async def publish_artifact(
        self,
        artifact_id: str,
        *,
        expected_artifact: Mapping[str, Any],
        published_key: str,
        download_url: str,
        expected_repo: str | None = None,
        expected_owner_user_id: str | None = None,
        expected_cdn_generation: int = 0,
        verified_archive_sha256: str | None = None,
        verified_repository: Mapping[str, str] | None = None,
        published_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await self._load_artifact(connection, artifact_id, lock=True)
                if not row:
                    return None
                check_package_generation(row, expected_cdn_generation)
                _check_publication_review(
                    row,
                    expected_artifact,
                    expected_repo,
                    expected_owner_user_id,
                    verified_archive_sha256,
                    verified_repository,
                )
                if row["publication_status"] == "published":
                    if row["published_key"] != published_key:
                        raise ValueError("published_key_changed")
                    return row
                await self._check_version_slot(connection, row)
                validate_publication_transition(
                    str(row["publication_status"]), PublicationStatus.PUBLISHED.value
                )
                published = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET publication_status = 'published',
                           published_key = $2,
                           download_url = NULL,
                           published_at = now(),
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    artifact_id,
                    published_key,
                )
                if str(row.get("hosting_mode") or "git") == "zip":
                    plugin = await connection.fetchrow(
                        "SELECT * FROM market_plugins WHERE id=$1 FOR NO KEY UPDATE",
                        row["plugin_id"],
                    )
                    assert plugin is not None
                    if row["submitted_by"] != plugin["owner_user_id"]:
                        proof = row["submitted_by_snapshot"]["repository_authorization"]
                        active = await connection.fetchval(
                            """SELECT true FROM plugin_management_grants g
                               WHERE g.id=$1 AND g.grantee_user_id=$2 AND g.owner_user_id=$3
                                 AND g.status='active' AND (g.scope='all_future' OR EXISTS (
                                   SELECT 1 FROM plugin_management_grant_plugins gp
                                   WHERE gp.grant_id=g.id AND gp.plugin_id=$4)) FOR SHARE OF g""",
                            proof["management_grant_id"],
                            row["submitted_by"],
                            plugin["owner_user_id"],
                            plugin["id"],
                        )
                        if not active:
                            raise ValueError("plugin_management_grant_revoked")
                    plugin_patch = _published_plugin_patch(
                        dict(plugin), row, published_metadata, download_url
                    )
                    category = plugin_patch.pop("category", plugin["category"])
                    category_source = plugin_patch.pop("category_source", plugin["category_source"])
                    await connection.execute(
                        """
                        UPDATE market_plugins
                           SET current_artifact_id=$2,
                               repo_version=$3,
                               version_updated_at=now(),
                               metadata=(metadata - ARRAY['display_name','desc','tags','social_link','category','category_source','repo_version','author','name']) || $4::jsonb,
                               display_name=$5, desc_text=$6, tags=$7, social_link=$8,
                               category=$9, category_source=$10,
                               status=CASE WHEN status='pending' THEN 'listed' ELSE status END,
                               listed_at=CASE WHEN status='pending' THEN now() ELSE listed_at END,
                               updated_at=now()
                         WHERE id=$1
                        """,
                        row["plugin_id"],
                        artifact_id,
                        row["version"],
                        {
                            k: v
                            for k, v in plugin_patch.items()
                            if k
                            not in {"display_name", "desc", "tags", "social_link", "repo_version"}
                        },
                        plugin_patch["display_name"],
                        plugin_patch["desc"],
                        plugin_patch["tags"],
                        plugin_patch["social_link"],
                        category,
                        category_source,
                    )
                    if plugin["status"] == "pending":
                        await connection.execute(
                            """UPDATE market_submissions SET status='listed'
                               WHERE plugin_id=$1 AND status='pending'""",
                            plugin["id"],
                        )
                elif matches_latest_version(row):
                    await connection.execute(
                        """UPDATE market_plugins SET current_artifact_id=$2, status='listed',
                                  updated_at=now() WHERE id=$1""",
                        row["plugin_id"],
                        artifact_id,
                    )
        return _record(published)

    async def revoke_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                current = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1 FOR UPDATE", artifact_id
                )
                if not current:
                    return None
                validate_publication_transition(
                    str(current["publication_status"]), PublicationStatus.REVOKED.value
                )
                revoked = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET publication_status = 'revoked',
                           download_url = NULL,
                           revoked_at = now(),
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    artifact_id,
                )
                await connection.execute(
                    """
                    UPDATE market_plugins
                       SET current_artifact_id = NULL,
                           status = 'unlisted',
                           updated_at = now()
                     WHERE id = $1
                       AND current_artifact_id = $2
                    """,
                    current["plugin_id"],
                    artifact_id,
                )
        return _record(revoked)

    async def list_current_publications(
        self, plugin_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        if not plugin_ids:
            return {}
        rows = await self._pool().fetch(
            """
            SELECT p.id AS plugin_id,
                   p.repo_version,
                   a.*
              FROM market_plugins p
              JOIN plugin_artifacts a ON a.id = p.current_artifact_id
             WHERE p.id = ANY($1::text[])
            """,
            list(plugin_ids),
        )
        return {str(row["plugin_id"]): _record(row) for row in rows}

    async def list_published_artifacts(
        self, plugin_id: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), 100))
        rows = await self._pool().fetch(
            """
            SELECT *
              FROM plugin_artifacts
             WHERE plugin_id = $1
               AND publication_status = 'published'
             ORDER BY COALESCE(published_at, created_at) DESC, created_at DESC
             LIMIT $2
            """,
            plugin_id,
            clamped,
        )
        return [_record(row) for row in rows]

    async def list_review_decisions(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            "SELECT * FROM review_decisions WHERE artifact_id = $1 ORDER BY created_at",
            artifact_id,
        )
        return [_record(row) for row in rows]

    async def record_decision(
        self,
        artifact_id: str,
        *,
        action: str,
        from_status: str,
        to_status: str,
        reason: str,
        reviewer: Mapping[str, Any] | None,
        idempotency_key: str,
        policy_version: str = "p1",
        policy_version_id: str | None = None,
        source: str | None = None,
        input_run_ids: Sequence[str] = (),
        input_fingerprints: Sequence[str] = (),
        coverage_sha256: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        decision_source = source or (
            "policy" if action in {"auto_reject", "auto_approve"} else "admin"
        )
        pool = self._pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                existing = await connection.fetchrow(
                    "SELECT * FROM review_decisions WHERE idempotency_key = $1",
                    idempotency_key,
                )
                if existing:
                    if str(existing["artifact_id"]) != artifact_id:
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    return _record(existing)
                artifact = await connection.fetchrow(
                    "SELECT policy_version_id FROM plugin_artifacts WHERE id = $1 FOR SHARE",
                    artifact_id,
                )
                if not artifact:
                    raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                effective_policy_id = _resolved_policy_snapshot(
                    artifact["policy_version_id"],
                    policy_version_id,
                )
                effective_policy_version = policy_version
                if effective_policy_id:
                    policy_row = await connection.fetchrow(
                        "SELECT version FROM review_policies WHERE id = $1",
                        effective_policy_id,
                    )
                    if not policy_row:
                        raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                    effective_policy_version = str(policy_row["version"])
                row = await connection.fetchrow(
                    """
                    INSERT INTO review_decisions (
                        id, artifact_id, action, from_status, to_status, reason,
                        reviewer_user_id, reviewer_nickname, policy_version,
                        idempotency_key, source, policy_version_id, input_run_ids,
                        input_fingerprints, coverage_sha256, metadata
                    )
                    VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                        $11, $12, $13::text[], $14::text[], $15, $16::jsonb
                    )
                    RETURNING *
                    """,
                    new_domain_id("decision"),
                    artifact_id,
                    action,
                    from_status,
                    to_status,
                    reason,
                    (reviewer or {}).get("id"),
                    _reviewer_name(reviewer),
                    effective_policy_version,
                    idempotency_key,
                    decision_source,
                    effective_policy_id,
                    list(input_run_ids),
                    list(input_fingerprints),
                    coverage_sha256,
                    dict(metadata or {}),
                )
        return _record(row)

    async def enqueue_outbox(
        self, payload: Mapping[str, Any], *, connection: ConnectionLike | None = None
    ) -> dict[str, Any]:
        return await self._insert_outbox(connection or self._pool(), payload)

    @staticmethod
    async def _insert_outbox(
        connection: asyncpg.Pool | ConnectionLike, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        row = await connection.fetchrow(
            """
            INSERT INTO outbox_events (
                id, event_type, aggregate_type, aggregate_id,
                recipient_user_id, payload, dedupe_key
            )
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)
            ON CONFLICT (dedupe_key) DO UPDATE
               SET dedupe_key = EXCLUDED.dedupe_key
            RETURNING *
            """,
            payload.get("id") or new_domain_id("outbox"),
            payload["event_type"],
            payload["aggregate_type"],
            payload["aggregate_id"],
            payload.get("recipient_user_id"),
            dict(payload.get("payload") or {}),
            payload["dedupe_key"],
        )
        return _record(row)

    async def list_pending_outbox(self, limit: int) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            SELECT * FROM outbox_events
             WHERE status IN ('queued', 'failed')
               AND available_at <= now()
          ORDER BY created_at
             LIMIT $1
            """,
            limit,
        )
        return [_record(row) for row in rows]

    async def has_pending_outbox(self, now: datetime | None = None) -> bool:
        """Return whether any outbox event currently satisfies the claim predicate."""
        time_sql = "now()" if now is None else "$1::timestamptz"
        args = () if now is None else (now,)
        row = await self._pool().fetchrow(
            f"""
            SELECT (
                EXISTS (
                    SELECT 1
                      FROM outbox_events
                     WHERE attempts < 5
                       AND status IN ('queued', 'failed')
                       AND available_at <= {time_sql}
                )
                OR EXISTS (
                    SELECT 1
                      FROM outbox_events
                     WHERE attempts < 5
                       AND status = 'running'
                       AND lease_expires_at < {time_sql}
                )
            ) AS has_pending
            """,
            *args,
        )
        return bool(row["has_pending"])

    async def claim_outbox(
        self, worker_id: str, limit: int, lease_seconds: int
    ) -> list[dict[str, Any]]:
        rows = await self._pool().fetch(
            """
            WITH candidates AS (
                SELECT id
                  FROM outbox_events
                 WHERE attempts < 5
                   AND (
                       (status IN ('queued', 'failed') AND available_at <= now())
                       OR (status = 'running' AND lease_expires_at < now())
                   )
              ORDER BY available_at, created_at
                 FOR UPDATE SKIP LOCKED
                 LIMIT $2
            )
            UPDATE outbox_events events
               SET status = 'running',
                   attempts = events.attempts + 1,
                   lease_owner = $1,
                   lease_expires_at = now() + ($3 * interval '1 second'),
                   updated_at = now()
              FROM candidates
             WHERE events.id = candidates.id
         RETURNING events.*
            """,
            worker_id,
            limit,
            lease_seconds,
        )
        return [_record(row) for row in rows]

    async def complete_outbox(self, event_id: str, worker_id: str) -> bool:
        result = await self._pool().execute(
            """
            UPDATE outbox_events
               SET status = 'delivered',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   delivered_at = now(),
                   updated_at = now()
             WHERE id = $1
               AND status = 'running'
               AND lease_owner = $2
            """,
            event_id,
            worker_id,
        )
        return result.endswith(" 1")

    async def fail_outbox(
        self,
        event_id: str,
        worker_id: str,
        *,
        error_message: str,
        retry: bool,
        retry_delay_seconds: int = 0,
    ) -> bool:
        result = await self._pool().execute(
            """
            UPDATE outbox_events
               SET status = CASE WHEN $4 AND attempts < 5 THEN 'failed' ELSE 'cancelled' END,
                   available_at = CASE
                       WHEN $4 THEN now() + ($5 * interval '1 second')
                       ELSE available_at
                   END,
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   last_error = $3,
                   updated_at = now()
             WHERE id = $1
               AND status = 'running'
               AND lease_owner = $2
            """,
            event_id,
            worker_id,
            error_message,
            retry,
            retry_delay_seconds,
        )
        return result.endswith(" 1")

    async def mark_outbox_delivered(self, event_id: str) -> bool:
        result = await self._pool().execute(
            """
            UPDATE outbox_events
               SET status = 'delivered',
                   delivered_at = now(),
                   updated_at = now()
             WHERE id = $1
               AND status <> 'delivered'
            """,
            event_id,
        )
        return result.endswith(" 1")

    def _pool(self) -> asyncpg.Pool:
        return self.store._pool()


class InMemoryArtifactRepository(InMemoryManualReviewMixin, InMemoryAdvancedReviewRepositoryMixin):
    def __init__(self, store: Any | None = None) -> None:
        self.store = store
        self.artifacts: dict[str, dict[str, Any]] = {}
        self.files: dict[str, list[dict[str, Any]]] = {}
        self.runs: dict[str, dict[str, Any]] = {}
        self.findings: dict[str, list[dict[str, Any]]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.decisions: dict[str, dict[str, Any]] = {}
        self.outbox: dict[str, dict[str, Any]] = {}
        self.policies: dict[str, dict[str, Any]] = {}
        self.policy_events: dict[str, dict[str, Any]] = {}
        self.worker_heartbeats: dict[tuple[str, str], dict[str, Any]] = {}
        self.diffs: dict[str, list[dict[str, Any]]] = {}
        self.dependency_edges: dict[str, list[dict[str, Any]]] = {}
        self.dispatches: dict[str, dict[str, Any]] = {}
        self.review_comments: dict[str, dict[str, Any]] = {}
        self.comment_events: dict[str, dict[str, Any]] = {}
        self.finding_events: dict[str, dict[str, Any]] = {}
        self.sboms: dict[str, dict[str, Any]] = {}
        self.external_review_requests: dict[str, dict[str, Any]] = {}
        self.external_review_reports: dict[tuple[str, int], dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def _withdraw_artifact_in_lock(
        self,
        artifact_id: str,
        *,
        reason: str,
        cancel_code: str = "plugin_unlisted",
        cancel_message: str = "插件已下架",
        reviewer: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        audit_action: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        current = self.artifacts.get(artifact_id)
        if current is None:
            return None
        if (
            str(current.get("review_status") or "") not in _UNLISTABLE_REVIEW_STATUSES
            or str(current.get("publication_status") or "") == PublicationStatus.PUBLISHED.value
        ):
            return deepcopy(self._with_plugin(current))

        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        if audit_action is not None:
            if not idempotency_key:
                raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_REQUIRED.value)
            policy_id = current.get("policy_version_id")
            policy_version = (
                self.policies.get(str(policy_id), {}).get("version", "p1") if policy_id else "p1"
            )
            decision_id = new_domain_id("decision")
            self.decisions[decision_id] = {
                "id": decision_id,
                "artifact_id": artifact_id,
                "action": audit_action,
                "from_status": current["review_status"],
                "to_status": ReviewStatus.WITHDRAWN.value,
                "reason": reason,
                "reviewer_user_id": (reviewer or {}).get("id"),
                "reviewer_nickname": _reviewer_name(reviewer),
                "policy_version": policy_version,
                "policy_version_id": policy_id,
                "source": "admin",
                "input_run_ids": [],
                "input_fingerprints": [],
                "coverage_sha256": "",
                "metadata": {**(metadata or {}), "withdrawn_reason": cancel_code},
                "idempotency_key": idempotency_key,
                "created_at": now,
            }

        if cancel_code == "plugin_unlisted":
            current["submitted_by_snapshot"] = _plugin_unlisted_withdrawal_snapshot(current)
        current.update(
            review_status=ReviewStatus.WITHDRAWN.value,
            download_url=None,
            published_key=None,
            reviewed_at=now,
            updated_at=now,
        )
        for job in self.jobs.values():
            if job.get("artifact_id") == artifact_id and job.get("status") in {
                JobStatus.QUEUED.value,
                JobStatus.RUNNING.value,
            }:
                job.update(
                    status=JobStatus.CANCELLED.value,
                    lease_owner=None,
                    lease_expires_at=None,
                    last_error_code=cancel_code,
                    last_error=cancel_message,
                    completed_at=now,
                    updated_at=now,
                )
        for run in self.runs.values():
            if run.get("artifact_id") == artifact_id and run.get("status") in {
                ReviewRunStatus.QUEUED.value,
                ReviewRunStatus.RUNNING.value,
            }:
                run.update(
                    status=ReviewRunStatus.CANCELLED.value,
                    error_code=cancel_code,
                    summary=cancel_message,
                    completed_at=now,
                )
        for dispatch in self.dispatches.values():
            if dispatch.get("artifact_id") == artifact_id and dispatch.get("status") in {
                RuntimeDispatchStatus.QUEUED.value,
                RuntimeDispatchStatus.RUNNING.value,
            }:
                dispatch.update(
                    status=RuntimeDispatchStatus.CANCELLED.value,
                    error_code=cancel_code,
                    error_message=cancel_message,
                    lease_owner=None,
                    lease_expires_at=None,
                    completed_at=now,
                    updated_at=now,
                )
        for request in self.external_review_requests.values():
            if (
                request.get("artifact_id") == artifact_id
                and request.get("request_state") == "active"
            ):
                request.update(
                    request_state="cancelled",
                    phase="cancelled",
                    terminal_status="cancelled",
                    terminal_reason=cancel_code,
                    finished_at=now_dt,
                    next_reconcile_at=None,
                    updated_at=now_dt,
                )
        return deepcopy(self._with_plugin(current))

    async def unlist_plugin(
        self, plugin_id: str, by_user_id: str, reason: str
    ) -> dict[str, Any] | None:
        async with self._lock:
            plugin = self.store.get_plugin(plugin_id)
            if plugin is None:
                return None
            if plugin.get("status") != "unlisted" or not plugin.get("unlisted_at"):
                self.store.unlist_plugin(plugin_id, by_user_id, reason)
            else:
                self.store._complete_pending_submissions(plugin_id, "unlisted")
            artifact_ids = [
                artifact["id"]
                for artifact in self.artifacts.values()
                if artifact.get("plugin_id") == plugin_id
                and artifact.get("review_status") in _UNLISTABLE_REVIEW_STATUSES
                and artifact.get("publication_status") != PublicationStatus.PUBLISHED.value
            ]
            for artifact_id in artifact_ids:
                await self._withdraw_artifact_in_lock(
                    artifact_id,
                    reason="plugin_unlisted",
                )
            subscriptions = CdnSubscriptions(self.store)
            for request in subscriptions.requests.values():
                if request.get("plugin_id") == plugin_id and request.get("state") in {
                    "awaiting_observation",
                    "queued",
                    "running",
                    "error",
                }:
                    request.update(
                        state="blocked",
                        last_error_code="plugin_unlisted",
                        lease_id="",
                        lease_until=None,
                    )
            subscription = subscriptions.rows.get(plugin_id)
            if subscription and subscription.get("state") in {"queued", "running", "error"}:
                subscription.update(
                    state="blocked",
                    last_error_code="plugin_unlisted",
                    lease_id="",
                    lease_until=None,
                )
            return self.store.get_plugin(plugin_id)

    def rebind_store(self, store: Any) -> None:
        self.store = store

    async def cleanup_zip_quarantine(
        self, key: str, storage: Any, *, grace_until: Any = None
    ) -> bool:
        async with self._lock:
            if any(row.get("quarantine_key") == key for row in self.artifacts.values()):
                return False
            if any(
                row["payload"].get("quarantine_key") == key
                for row in self.store.state["submissions"]
            ):
                return False
        await storage.delete_quarantine(key)
        return True

    async def cleanup_published_logo(self, key: str, storage: Any) -> bool:
        async with self._lock:
            if any(plugin.get("logo_object_key") == key for plugin in self.store.state["plugins"]):
                return False
            if any(
                artifact["publication_status"] == "publishing"
                for artifact in self.artifacts.values()
            ):
                return False
        await storage.revoke_published(key)
        return True

    @asynccontextmanager
    async def zip_submission(
        self, artifact_id: str, *args: Any
    ) -> AsyncIterator[tuple[dict[str, Any], None]]:
        async with self._lock:
            try:
                async with self.store.zip_submission(*args) as transaction:
                    yield transaction
            except BaseException:
                self.artifacts.pop(artifact_id, None)
                for rows, field in ((self.jobs, "artifact_id"), (self.outbox, "aggregate_id")):
                    for row_id in [k for k, row in rows.items() if row[field] == artifact_id]:
                        del rows[row_id]
                raise

    async def create_artifact(
        self,
        payload: Mapping[str, Any],
        *,
        submission_generation: int | None = None,
        review_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            return await self.create_artifact_in_transaction(
                None,
                payload,
                submission_generation=submission_generation,
                review_claim=review_claim,
            )

    async def create_artifact_in_transaction(
        self,
        connection: None,
        payload: Mapping[str, Any],
        *,
        submission_generation: int | None = None,
        review_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        plugin = self._plugin(str(payload["plugin_id"])) or {}
        if plugin.get("status") == "unlisted" and plugin.get("unlisted_at"):
            raise PrecheckError("plugin_unlisted", "插件已下架，不能提交新版本")
        request = None
        if review_claim:
            subscriptions = CdnSubscriptions(self.store)
            request = subscriptions.active_request(review_claim)
            plugin = self._plugin(str(payload["plugin_id"])) or {}
            check_publication_cdn(plugin, review_claim["generation"])
            if (
                request["artifact_id"]
                or request["source_target"] != review_claim["source_target"]
                or subscriptions.rows[review_claim["plugin_id"]]["authorization"]
                != review_claim["authorization"]
                or plugin.get("id") != review_claim["plugin_id"]
                or plugin.get("normalized_repo") != payload["source_repo"]
                or plugin.get("owner_user_id")
                != review_claim["authorization"]["plugin_owner_user_id"]
            ):
                raise CdnPublicationError()
            subscriptions.check_memory_binding(
                review_claim["authorization"],
                payload["source_repo"],
                plugin_id=str(review_claim["plugin_id"]),
            )
            for previous in self.artifacts.values():
                evidence = (previous.get("submitted_by_snapshot") or {}).get(
                    "review_snapshot"
                ) or {}
                if (
                    previous["plugin_id"] == payload["plugin_id"]
                    and previous["source_repo"] == payload["source_repo"]
                    and previous["archive_sha256"] != payload["archive_sha256"]
                    and review_claim["requested_version"]
                    in (
                        previous.get("normalized_version"),
                        evidence.get("normalized_package_version"),
                    )
                ):
                    raise PrecheckError(
                        "review_source_conflict", "此版本已送审其他 ZIP，不能自动替换"
                    )
        shared_payload = dict(payload)
        matching = [
            artifact
            for artifact in self.artifacts.values()
            if (
                artifact["plugin_id"] == payload["plugin_id"]
                and artifact["archive_sha256"] == payload["archive_sha256"]
            )
        ]
        for artifact in reversed(matching):
            if artifact["review_status"] == ReviewStatus.WITHDRAWN.value and (
                submission_generation is None or not _has_review_package_version(payload)
            ):
                raise PrecheckError(
                    "review_source_conflict", "相同 ZIP 没有与本次提交及授权一致的审查批次"
                )
            relist_candidate = (
                {**artifact, "_plugin_unlisted_closeout": True}
                if _has_inmemory_plugin_unlisted_closeout(self, artifact)
                else artifact
            )
            if (
                str(artifact["id"]) != str(payload.get("id") or "")
                and submission_generation is not None
                and artifact["review_status"] == ReviewStatus.WITHDRAWN.value
                and (self._plugin(str(payload["plugin_id"])) or {}).get("status") == "listed"
                and _same_relist_source(relist_candidate, payload)
            ):
                shared_payload.update(
                    archive_root_id=artifact.get("archive_root_id") or artifact["id"],
                    archive_sha256=artifact["archive_sha256"],
                    quarantine_key=artifact["quarantine_key"],
                    size_bytes=artifact["size_bytes"],
                )
                break
            check_review_reuse(artifact, payload)
            if request is not None:
                request["artifact_id"] = artifact["id"]
            return deepcopy(artifact)
        payload = shared_payload
        now = _utc_now()
        artifact = {
            "id": str(payload.get("id") or new_domain_id("artifact")),
            "plugin_id": str(payload["plugin_id"]),
            "version": str(payload.get("version") or ""),
            "normalized_version": str(payload.get("normalized_version") or ""),
            "source_type": str(payload["source_type"]),
            "source_repo": str(payload["source_repo"]),
            "source_ref": str(payload.get("source_ref") or ""),
            "source_commit_sha": str(payload.get("source_commit_sha") or ""),
            "archive_sha256": str(payload["archive_sha256"]),
            "tree_sha256": str(payload.get("tree_sha256") or ""),
            "size_bytes": int(payload.get("size_bytes") or 0),
            "quarantine_key": str(payload["quarantine_key"]),
            "published_key": None,
            "path_suffix": str(payload.get("path_suffix") or secrets.token_hex(5)),
            "download_url": None,
            "review_status": ReviewStatus.QUARANTINED.value,
            "publication_status": PublicationStatus.UNPUBLISHED.value,
            "risk_level": "none",
            "base_artifact_id": payload.get("base_artifact_id"),
            "supersedes_artifact_id": payload.get("supersedes_artifact_id"),
            "policy_version_id": payload.get("policy_version_id"),
            "review_coverage": dict(payload.get("review_coverage") or {}),
            "automated_review_completed_at": None,
            "submitted_by": payload.get("submitted_by"),
            "submitted_by_snapshot": dict(payload.get("submitted_by_snapshot") or {}),
            "suggested_category": str(payload.get("suggested_category") or ""),
            "category_confidence": payload.get("category_confidence"),
            "category_reason": str(payload.get("category_reason") or ""),
            "rejection_code": "",
            "created_at": now,
            "updated_at": now,
            "reviewed_at": None,
            "published_at": None,
            "revoked_at": None,
        }
        if payload.get("archive_root_id"):
            artifact["archive_root_id"] = payload["archive_root_id"]
        job = (
            initial_job(
                self._with_plugin(artifact, publication_context=True), submission_generation
            )
            if submission_generation is not None
            else None
        )
        self.artifacts[artifact["id"]] = artifact
        if job is not None:
            await self.enqueue_job(job)
            if job["type"] == JobType.PRECHECK.value:
                await self.enqueue_outbox(_submitted_event(artifact))
        if request is not None:
            request["artifact_id"] = artifact["id"]
        return deepcopy(artifact)

    async def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        artifact = self.artifacts.get(artifact_id)
        return deepcopy(self._with_plugin(artifact)) if artifact else None

    async def get_registered_plugin_metadata(self, plugin_id: str) -> dict[str, Any] | None:
        plugin = self._plugin(plugin_id)
        return {key: plugin.get(key) for key in ("desc", "author", "repo")} if plugin else None

    async def get_publication_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        artifact = self.artifacts.get(artifact_id)
        return deepcopy(self._with_plugin(artifact, publication_context=True)) if artifact else None

    async def cleanup_orphan(
        self, artifact_id: str | None, key: str, remove: Callable[[str], Awaitable[None]]
    ) -> bool:
        should_remove = False
        async with self._lock:
            artifact = self.artifacts.get(artifact_id or "")
            if artifact and artifact["publication_status"] == "publishing":
                return False
            if key.startswith("plugin-assets/"):
                plugin = self._plugin(artifact["plugin_id"]) if artifact else None
                if not plugin or plugin.get("logo_object_key") == key:
                    return True
                if any(
                    a["plugin_id"] == plugin["id"] and a["publication_status"] == "publishing"
                    for a in self.artifacts.values()
                ):
                    return False
                should_remove = True
            elif not await self.get_artifact_by_published_key(key):
                should_remove = True
        if should_remove:
            await remove(key)
        return True

    async def get_artifact_by_published_key(self, published_key: str) -> dict[str, Any] | None:
        artifact = next(
            (
                item
                for item in self.artifacts.values()
                if str(item.get("published_key") or "") == published_key
            ),
            None,
        )
        return deepcopy(self._with_plugin(artifact)) if artifact else None

    async def get_artifact_by_sha(
        self, plugin_id: str, archive_sha256: str
    ) -> dict[str, Any] | None:
        artifact = next(
            (
                item
                for item in self.artifacts.values()
                if item["plugin_id"] == plugin_id and item["archive_sha256"] == archive_sha256
            ),
            None,
        )
        return deepcopy(self._with_plugin(artifact)) if artifact else None

    async def list_user_artifacts(
        self, user_id: str, limit: int, offset: int
    ) -> list[dict[str, Any]]:
        delegated_ids = (
            {str(plugin["id"]) for plugin in self.store.list_delegated_plugins_for_user(user_id)}
            if self.store is not None and hasattr(self.store, "list_delegated_plugins_for_user")
            else set()
        )
        items = []
        for artifact in self.artifacts.values():
            owner_id = self._plugin_owner(artifact["plugin_id"])
            if (
                owner_id == user_id
                or (not owner_id and artifact.get("submitted_by") == user_id)
                or artifact["plugin_id"] in delegated_ids
            ):
                items.append(self._with_plugin(artifact))
        items.sort(key=lambda item: item["created_at"], reverse=True)
        return deepcopy(items[offset : offset + limit])

    async def list_review_queue(
        self,
        *,
        review_status: str = "",
        risk_level: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        items = [
            self._with_plugin(artifact)
            for artifact in self.artifacts.values()
            if (self._plugin(str(artifact["plugin_id"])) or {}).get("status") != "unlisted"
            and (not review_status or artifact["review_status"] == review_status)
            and (not risk_level or artifact["risk_level"] == risk_level)
        ]
        items.sort(key=lambda item: item["created_at"])
        return deepcopy(items[offset : offset + limit])

    def _ordered_queue_artifacts(
        self, query: ArtifactQueueQuery, plugin_id: str | None = None
    ) -> list[dict[str, Any]]:
        items = []
        for artifact in self.artifacts.values():
            if (self._plugin(str(artifact["plugin_id"])) or {}).get("status") == "unlisted":
                continue
            if plugin_id is not None and artifact["plugin_id"] != plugin_id:
                continue
            if query.risk_level is not None and artifact["risk_level"] != query.risk_level:
                continue
            review_status = artifact["review_status"]
            if query.status == "exceptions":
                if (
                    review_status != "processing_failed"
                    and artifact["publication_status"]
                    not in {
                        "publish_failed",
                        "revoke_failed",
                    }
                    and not self._can_retry_publish(artifact)
                ):
                    continue
            elif query.status != "all" and review_status != query.status:
                continue
            items.append(artifact)
        return sorted(items, key=lambda a: (_parse_time(a["created_at"]), a["plugin_id"], a["id"]))

    async def list_artifact_groups(
        self, query: ArtifactGroupQuery
    ) -> ArtifactQueuePage[ArtifactGroup]:
        groups: dict[str, ArtifactGroup] = {}
        for artifact in self._ordered_queue_artifacts(query):
            plugin_id = artifact["plugin_id"]
            if plugin_id in groups:
                groups[plugin_id].version_count += 1
                continue
            first = self._with_plugin(artifact)
            groups[plugin_id] = ArtifactGroup(
                plugin_id=plugin_id,
                plugin_name=first["plugin_name"],
                plugin_repo=first["plugin_repo"],
                version_count=1,
                first_artifact_id=first["id"],
            )

        ordered = list(groups.values())
        start, end = query.offset, query.offset + query.limit
        if cursor := query.after or query.before:
            anchor = self.artifacts.get(cursor)
            if anchor is None:
                start = end = 0
            else:
                boundary = (_parse_time(anchor["created_at"]), anchor["plugin_id"])
                keys = [
                    (_parse_time(self.artifacts[g.first_artifact_id]["created_at"]), g.plugin_id)
                    for g in ordered
                ]
                if query.before:
                    end = bisect_left(keys, boundary)
                    start = max(0, end - query.limit)
                else:
                    start = bisect_right(keys, boundary)
                    end = start + query.limit
        items = ordered[start:end]
        return ArtifactQueuePage[ArtifactGroup](
            items=items,
            limit=query.limit,
            offset=start if items else query.offset,
            has_more=bool(items and start + len(items) < len(ordered)),
        )

    async def list_artifact_group_versions(
        self, plugin_id: str, query: ArtifactQueueQuery
    ) -> list[dict[str, Any]]:
        items = self._ordered_queue_artifacts(query, plugin_id)
        page = items[query.offset : query.offset + query.limit + 1]
        return [deepcopy(self._with_plugin(item)) for item in page]

    async def replace_artifact_files(
        self,
        artifact_id: str,
        files: Sequence[Mapping[str, Any]],
        tree_sha256: str,
    ) -> list[dict[str, Any]]:
        saved = [
            {
                **dict(item),
                "id": str(item.get("id") or new_domain_id("file")),
                "artifact_id": artifact_id,
                "is_entrypoint": bool(item.get("is_entrypoint")),
                "is_reachable": bool(item.get("is_reachable")),
                "graph_status": str(item.get("graph_status") or "not_analyzed"),
                "scan_summary": dict(item.get("scan_summary") or {}),
                "created_at": _utc_now(),
            }
            for item in files
        ]
        self.files[artifact_id] = saved
        artifact = self.artifacts[artifact_id]
        artifact["tree_sha256"] = tree_sha256
        artifact["updated_at"] = _utc_now()
        return deepcopy(saved)

    async def update_artifact_manifest(
        self,
        artifact_id: str,
        *,
        version: str,
        normalized_version: str,
        tree_sha256: str,
    ) -> dict[str, Any] | None:
        artifact = self.artifacts.get(artifact_id)
        if not artifact or artifact["review_status"] != ReviewStatus.PRECHECKING.value:
            return None
        artifact.update(
            {
                "version": version,
                "normalized_version": normalized_version,
                "tree_sha256": tree_sha256,
                "updated_at": _utc_now(),
            }
        )
        return deepcopy(artifact)

    async def list_artifact_files(self, artifact_id: str) -> list[dict[str, Any]]:
        return deepcopy(sorted(self.files.get(artifact_id, []), key=lambda item: item["path"]))

    async def get_artifact_file(self, artifact_id: str, file_id: str) -> dict[str, Any] | None:
        item = next(
            (row for row in self.files.get(artifact_id, []) if str(row.get("id") or "") == file_id),
            None,
        )
        return deepcopy(item) if item else None

    async def get_artifact_category_state(self, artifact_id: str) -> dict[str, Any] | None:
        artifact = self.artifacts.get(artifact_id)
        plugin = self._plugin(str(artifact.get("plugin_id") or "")) if artifact else None
        if artifact is None or plugin is None:
            return None
        return deepcopy(
            {
                "category": plugin.get("category", "other"),
                "category_source": plugin.get("category_source", "user"),
                "category_explicit": bool(plugin.get("category_explicit", True)),
                "suggested_category": plugin.get("suggested_category", ""),
                "category_confidence": plugin.get("category_confidence"),
                "category_reason": plugin.get("category_reason", ""),
            }
        )

    async def apply_category_suggestion(
        self,
        artifact_id: str,
        *,
        suggested_category: str,
        confidence: float,
        reason: str,
        minimum_confidence: float,
    ) -> dict[str, Any] | None:
        async with self._lock:
            artifact = self.artifacts.get(artifact_id)
            if artifact is None or artifact["review_status"] != ReviewStatus.SCANNING.value:
                return None
            plugin = self._plugin(str(artifact["plugin_id"]))
            if plugin is None:
                raise RuntimeError("artifact_plugin_missing")
            should_apply = (
                suggested_category != "other"
                and confidence >= minimum_confidence
                and (
                    plugin.get("category_source") == "ai"
                    or (
                        plugin.get("category", "other") == "other"
                        and plugin.get("category_source", "user") == "user"
                        and plugin.get("category_explicit") is False
                    )
                )
            )
            plugin_patch: dict[str, Any] = {
                "suggested_category": suggested_category,
                "category_confidence": confidence,
                "category_reason": reason,
            }
            if should_apply:
                plugin_patch.update(
                    {
                        "category": suggested_category,
                        "category_source": "ai",
                    }
                )
            updater = getattr(self.store, "update_plugin_metadata", None)
            if updater is None:
                raise RuntimeError("artifact_plugin_store_unavailable")
            updated_plugin = updater(str(artifact["plugin_id"]), plugin_patch)
            if updated_plugin is None:
                raise RuntimeError("artifact_plugin_missing")
            artifact.update(
                {
                    "suggested_category": suggested_category,
                    "category_confidence": confidence,
                    "category_reason": reason,
                    "updated_at": _utc_now(),
                }
            )
            return deepcopy(
                {
                    "artifact": artifact,
                    "category": updated_plugin.get("category", "other"),
                    "category_source": updated_plugin.get("category_source", "user"),
                    "suggested_category": suggested_category,
                    "category_confidence": confidence,
                    "category_reason": reason,
                    "category_applied": should_apply,
                }
            )

    async def create_review_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        idempotency_key = payload.get("idempotency_key")
        if idempotency_key:
            for existing in self.runs.values():
                if existing.get("idempotency_key") == idempotency_key:
                    if existing["artifact_id"] != str(payload["artifact_id"]) or existing[
                        "type"
                    ] != str(payload["type"]):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    break
        artifact = self.artifacts.get(str(payload["artifact_id"]))
        if not artifact:
            raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
        if artifact["review_status"] == ReviewStatus.WITHDRAWN.value:
            raise ValueError("artifact_not_reviewable")
        policy_version_id = _resolved_policy_snapshot(
            artifact.get("policy_version_id"),
            payload.get("policy_version_id"),
        )
        if idempotency_key:
            existing = next(
                (
                    item
                    for item in self.runs.values()
                    if item.get("idempotency_key") == idempotency_key
                ),
                None,
            )
            if existing:
                if existing.get("policy_version_id") != policy_version_id:
                    raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                return deepcopy(existing)
        now = _utc_now()
        run = {
            "id": str(payload.get("id") or new_domain_id("run")),
            "artifact_id": str(payload["artifact_id"]),
            "type": str(payload["type"]),
            "status": str(payload.get("status") or "queued"),
            "attempt": int(payload.get("attempt") or 1),
            "ruleset_version": str(payload.get("ruleset_version") or ""),
            "model": str(payload.get("model") or ""),
            "summary": str(payload.get("summary") or ""),
            "raw_result": dict(payload.get("raw_result") or {}),
            "raw_result_key": payload.get("raw_result_key"),
            "error_code": str(payload.get("error_code") or ""),
            "tool_name": str(payload.get("tool_name") or ""),
            "tool_version": str(payload.get("tool_version") or ""),
            "policy_version_id": policy_version_id,
            "input_sha256": str(payload.get("input_sha256") or ""),
            "output_sha256": str(payload.get("output_sha256") or ""),
            "coverage": dict(payload.get("coverage") or {}),
            "prompt_version": str(payload.get("prompt_version") or ""),
            "result_schema_version": str(payload.get("result_schema_version") or ""),
            "container_image_digest": str(payload.get("container_image_digest") or ""),
            "astrbot_version": str(payload.get("astrbot_version") or ""),
            "python_version": str(payload.get("python_version") or ""),
            "platform": str(payload.get("platform") or ""),
            "dependency_snapshot_sha256": str(payload.get("dependency_snapshot_sha256") or ""),
            "worker_id": str(payload.get("worker_id") or ""),
            "idempotency_key": idempotency_key,
            "queued_at": now,
            "started_at": now if payload.get("status") == "running" else None,
            "completed_at": (
                now
                if str(payload.get("status") or "queued")
                in {"succeeded", "failed", "timed_out", "cancelled"}
                else None
            ),
            "created_at": now,
        }
        self.runs[run["id"]] = run
        return deepcopy(run)

    async def complete_review_run(
        self, run_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        run = self.runs.get(run_id)
        if not run:
            return None
        error_code = run.get("error_code")
        if error_code == "author_rereview":
            return None
        if error_code == "manual_review_completed" or (
            run["status"] == ReviewRunStatus.CANCELLED.value
            and error_code in _WITHDRAWAL_ERROR_CODES
        ):
            return deepcopy(run)
        run.update(
            {
                "status": str(payload["status"]),
                "summary": str(payload.get("summary") or ""),
                "raw_result": dict(payload.get("raw_result") or {}),
                "raw_result_key": payload.get("raw_result_key"),
                "error_code": str(payload.get("error_code") or ""),
                "output_sha256": str(
                    payload.get("output_sha256") or run.get("output_sha256") or ""
                ),
                "coverage": (
                    dict(payload["coverage"])
                    if "coverage" in payload
                    else dict(run.get("coverage") or {})
                ),
                "container_image_digest": str(
                    payload.get("container_image_digest") or run.get("container_image_digest") or ""
                ),
                "dependency_snapshot_sha256": str(
                    payload.get("dependency_snapshot_sha256")
                    or run.get("dependency_snapshot_sha256")
                    or ""
                ),
                "worker_id": str(payload.get("worker_id") or run.get("worker_id") or ""),
                "input_sha256": str(payload.get("input_sha256") or run.get("input_sha256") or ""),
                "ruleset_version": str(
                    payload.get("ruleset_version") or run.get("ruleset_version") or ""
                ),
                "completed_at": _utc_now(),
            }
        )
        return deepcopy(run)

    async def list_review_runs(
        self, artifact_id: str, *, include_shadow: bool = False
    ) -> list[dict[str, Any]]:
        values = [
            run
            for run in self.runs.values()
            if run["artifact_id"] == artifact_id
            and not run.get("superseded_at")
            and (include_shadow or run.get("tool_name") != "runtime-shadow")
        ]
        return deepcopy(sorted(values, key=lambda item: item["created_at"]))

    async def fail_open_review_runs(
        self,
        artifact_id: str,
        run_type: str,
        *,
        error_code: str,
        summary: str,
        run_id: str = "",
    ) -> int:
        changed = 0
        for run in self.runs.values():
            if (
                run["artifact_id"] == artifact_id
                and run["type"] == run_type
                and (not run_id or run["id"] == run_id)
                and run["status"] in {"queued", "running"}
            ):
                run.update(
                    {
                        "status": "failed",
                        "error_code": error_code,
                        "summary": summary,
                        "completed_at": _utc_now(),
                    }
                )
                changed += 1
        return changed

    async def replace_findings(
        self,
        artifact_id: str,
        run_id: str,
        findings: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        run = self.runs.get(run_id)
        if not run or run["artifact_id"] != artifact_id:
            raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
        default_source = _finding_source_for_run(str(run["type"]))
        incoming_fingerprints = {str(item["fingerprint"]) for item in findings}
        for existing_run_id, values in list(self.findings.items()):
            if existing_run_id == run_id:
                continue
            self.findings[existing_run_id] = [
                item
                for item in values
                if not (
                    item["artifact_id"] == artifact_id
                    and item["fingerprint"] in incoming_fingerprints
                )
            ]
        existing = {
            item["fingerprint"]: item
            for values in self.findings.values()
            for item in values
            if item["artifact_id"] == artifact_id
        }
        saved: list[dict[str, Any]] = []
        for item in findings:
            finding = {
                **existing.get(str(item["fingerprint"]), {}),
                **dict(item),
                "id": existing.get(str(item["fingerprint"]), {}).get("id")
                or item.get("id")
                or new_domain_id("finding"),
                "artifact_id": artifact_id,
                "run_id": run_id,
                "source": str(item.get("source") or default_source),
                "deterministic": bool(item.get("deterministic", default_source != "llm")),
                "file_id": item.get("file_id"),
                "file_sha256": item.get("file_sha256"),
                "affects_current_release": bool(
                    existing.get(str(item["fingerprint"]), {}).get(
                        "affects_current_release",
                        item.get("affects_current_release", False),
                    )
                ),
                "correlation": dict(
                    existing.get(str(item["fingerprint"]), {}).get("correlation")
                    or item.get("correlation")
                    or {}
                ),
                "status": str(
                    existing.get(str(item["fingerprint"]), {}).get("status")
                    or item.get("status")
                    or "open"
                ),
                "status_actor_user_id": existing.get(str(item["fingerprint"]), {}).get(
                    "status_actor_user_id"
                ),
                "status_actor_nickname": str(
                    existing.get(str(item["fingerprint"]), {}).get("status_actor_nickname") or ""
                ),
                "status_updated_at": existing.get(str(item["fingerprint"]), {}).get(
                    "status_updated_at"
                ),
                "version": int(existing.get(str(item["fingerprint"]), {}).get("version") or 1),
                "created_at": _utc_now(),
            }
            saved.append(finding)
        self.findings[run_id] = saved
        return deepcopy(saved)

    async def list_findings(self, artifact_id: str) -> list[dict[str, Any]]:
        values = [
            item
            for findings in self.findings.values()
            for item in findings
            if item["artifact_id"] == artifact_id
            and not self.runs.get(item["run_id"], {}).get("superseded_at")
        ]
        order = {"critical": 5, "high": 4, "medium": 3, "low": 2, "info": 1}
        values.sort(
            key=lambda item: (
                -order.get(str(item.get("severity")), 0),
                str(item.get("file_path") or ""),
                int(item.get("line_start") or 0),
            )
        )
        return deepcopy(values)

    async def transition_review_status(
        self,
        artifact_id: str,
        target: str,
        *,
        risk_level: str | None = None,
        rejection_code: str | None = None,
    ) -> dict[str, Any] | None:
        artifact = self.artifacts.get(artifact_id)
        if not artifact:
            return None
        validate_review_transition(artifact["review_status"], target)
        artifact["review_status"] = target
        if risk_level is not None:
            artifact["risk_level"] = risk_level
        if rejection_code is not None:
            artifact["rejection_code"] = rejection_code
        artifact["updated_at"] = _utc_now()
        return deepcopy(artifact)

    async def transition_publication_status(
        self, artifact_id: str, target: str, *, expected_status: str | None = None
    ) -> dict[str, Any] | None:
        async with self._lock:
            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return None
            if expected_status is not None and artifact["publication_status"] != expected_status:
                return None
            validate_publication_transition(artifact["publication_status"], target)
            artifact["publication_status"] = target
            artifact["updated_at"] = _utc_now()
            return deepcopy(artifact)

    async def enqueue_job(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        artifact_id = payload.get("artifact_id")
        policy_version_id = payload.get("policy_version_id")
        artifact: Mapping[str, object] | None = None
        if artifact_id:
            artifact = self.artifacts.get(str(artifact_id))
            if not artifact:
                raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
            if (
                payload["type"] in REVIEW_JOB_TYPES
                and artifact["review_status"] == "approved"
                and not is_shadow_collect(payload)
            ):
                raise ValueError("review_already_approved")
            if artifact["review_status"] == "withdrawn" and payload["type"] in REVIEW_JOB_TYPES:
                raise ValueError("artifact_not_reviewable")
            policy_version_id = _resolved_policy_snapshot(
                artifact.get("policy_version_id"),
                policy_version_id,
            )
        for job in self.jobs.values():
            if job["idempotency_key"] == payload["idempotency_key"]:
                if (
                    str(job.get("artifact_id") or "") != str(artifact_id or "")
                    or job["type"] != str(payload["type"])
                    or job.get("policy_version_id") != policy_version_id
                ):
                    raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                return deepcopy(job)
        publication_artifact = self._with_plugin(artifact) if artifact is not None else None
        now = _utc_now()
        job = {
            "id": str(payload.get("id") or new_domain_id("job")),
            "artifact_id": artifact_id,
            "type": str(payload["type"]),
            "status": JobStatus.QUEUED.value,
            "payload": publication_payload(
                publication_artifact or {},
                payload.get("payload") or {},
                include_cdn_generation=bool(
                    publication_artifact and artifact_has_cdn_binding(publication_artifact)
                ),
            )
            if artifact is not None and payload["type"] == "publish"
            else dict(payload.get("payload") or {}),
            "attempts": 0,
            "max_attempts": int(payload.get("max_attempts") or 3),
            "available_at": payload.get("available_at") or now,
            "lease_owner": None,
            "lease_expires_at": None,
            "idempotency_key": str(payload["idempotency_key"]),
            "policy_version_id": policy_version_id,
            "run_id": payload.get("run_id"),
            "stage_name": str(payload.get("stage_name") or ""),
            "last_error_code": "",
            "last_error": "",
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
        }
        self.jobs[job["id"]] = job
        return deepcopy(job)

    async def retry_publication(
        self, artifact_id: str, *, reviewer: Mapping[str, Any], suppress_email: bool
    ) -> tuple[dict[str, Any], str] | None:
        async with self._lock:
            artifact = await self.get_publication_artifact(artifact_id)
            if artifact is None:
                return None
            jobs = await self.list_artifact_jobs(artifact_id)
            job = retry_publish_job(artifact, jobs, suppress_email=suppress_email)
            self._check_version_slot(artifact)
            saved = await self.enqueue_job(job)
            await self.record_decision(
                artifact_id,
                action="retry_publish",
                from_status=artifact["publication_status"],
                to_status="publishing",
                reason="管理员重试 CDN 发布",
                reviewer=reviewer,
                idempotency_key=job["idempotency_key"],
                metadata=job["payload"],
            )
            return {**artifact, "can_retry_publish": False}, saved["id"]

    async def list_artifact_jobs(self, artifact_id: str) -> list[dict[str, Any]]:
        values = [
            job
            for job in self.jobs.values()
            if job.get("artifact_id") == artifact_id and not job.get("superseded_at")
        ]
        return deepcopy(sorted(values, key=lambda item: item["created_at"]))

    async def supersede_jobs(self, artifact_id: str, job_ids: Sequence[str]) -> int:
        wanted = {str(job_id) for job_id in job_ids}
        now = _utc_now()
        changed = 0
        for job in self.jobs.values():
            if (
                job.get("artifact_id") == artifact_id
                and job["id"] in wanted
                and not job.get("superseded_at")
                and job.get("status") not in {JobStatus.QUEUED.value, JobStatus.RUNNING.value}
            ):
                job["superseded_at"] = now
                job["idempotency_key"] = f"{job['idempotency_key']}:superseded:{job['id']}"
                job["updated_at"] = now
                changed += 1
        return changed

    async def has_runnable_jobs(self, now: datetime | None = None) -> bool:
        """Return whether any job currently satisfies the claim predicate."""
        current_time = now or datetime.now(UTC)
        for job in self.jobs.values():
            if job["attempts"] >= job["max_attempts"]:
                continue
            if (
                job["status"] == JobStatus.QUEUED.value
                and _parse_time(job["available_at"]) <= current_time
            ):
                return True
            if (
                job["status"] == JobStatus.RUNNING.value
                and job.get("lease_expires_at")
                and _parse_time(job["lease_expires_at"]) <= current_time
            ):
                return True
        return False

    async def claim_jobs(
        self, worker_id: str, limit: int, lease_seconds: int
    ) -> list[dict[str, Any]]:
        async with self._lock:
            now = datetime.now(UTC)
            candidates = []
            for job in self.jobs.values():
                available = _parse_time(job["available_at"]) <= now
                expired = job["status"] == "running" and (
                    job["lease_expires_at"] and _parse_time(job["lease_expires_at"]) <= now
                )
                if job["attempts"] < job["max_attempts"] and (
                    (job["status"] == "queued" and available) or expired
                ):
                    candidates.append(job)
            candidates.sort(key=lambda item: (item["available_at"], item["created_at"]))
            claimed = candidates[:limit]
            for job in claimed:
                job["status"] = JobStatus.RUNNING.value
                job["attempts"] += 1
                job["lease_owner"] = worker_id
                job["lease_expires_at"] = (now + timedelta(seconds=lease_seconds)).isoformat()
                job["updated_at"] = _utc_now()
            return deepcopy(claimed)

    async def renew_job_lease(self, job_id: str, worker_id: str, lease_seconds: int) -> bool:
        job = self.jobs.get(job_id)
        if not job or job["status"] != "running" or job["lease_owner"] != worker_id:
            return False
        job["lease_expires_at"] = (datetime.now(UTC) + timedelta(seconds=lease_seconds)).isoformat()
        job["updated_at"] = _utc_now()
        return True

    async def complete_job(self, job_id: str, worker_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job["status"] != "running" or job["lease_owner"] != worker_id:
            return False
        job.update(
            {
                "status": JobStatus.SUCCEEDED.value,
                "lease_owner": None,
                "lease_expires_at": None,
                "completed_at": _utc_now(),
                "updated_at": _utc_now(),
            }
        )
        return True

    async def fail_job(
        self,
        job_id: str,
        worker_id: str,
        *,
        error_code: str,
        error_message: str,
        retry: bool,
        retry_delay_seconds: int = 0,
    ) -> bool:
        job = self.jobs.get(job_id)
        if not job or job["status"] != "running" or job["lease_owner"] != worker_id:
            return False
        should_retry = retry and job["attempts"] < job["max_attempts"]
        job.update(
            {
                "status": JobStatus.QUEUED.value if should_retry else JobStatus.FAILED.value,
                "available_at": (
                    datetime.now(UTC) + timedelta(seconds=retry_delay_seconds)
                ).isoformat(),
                "lease_owner": None,
                "lease_expires_at": None,
                "last_error_code": error_code,
                "last_error": error_message,
                "completed_at": None if should_retry else _utc_now(),
                "updated_at": _utc_now(),
            }
        )
        return True

    async def decide_artifact(
        self,
        artifact_id: str,
        *,
        action: str,
        target_status: str,
        reason: str,
        reviewer: Mapping[str, Any] | None,
        idempotency_key: str,
        policy_version: str = "p1",
        policy_version_id: str | None = None,
        source: str | None = None,
        input_run_ids: Sequence[str] = (),
        input_fingerprints: Sequence[str] = (),
        coverage_sha256: str = "",
        metadata: Mapping[str, Any] | None = None,
        risk_level: str | None = None,
        rejection_code: str | None = None,
        notification: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        expected_target = review_target_for_decision(action)
        if expected_target is not None and expected_target.value != target_status:
            raise ValueError(ArtifactErrorCode.DECISION_TARGET_MISMATCH.value)
        decision_source = source or (
            "policy" if action in {"auto_reject", "auto_approve"} else "admin"
        )
        async with self._lock:
            for decision in self.decisions.values():
                if decision["idempotency_key"] == idempotency_key:
                    if not _same_decision_request(
                        decision,
                        artifact_id=artifact_id,
                        action=action,
                        target_status=target_status,
                        reason=reason,
                        reviewer=reviewer,
                    ):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    artifact = self.artifacts.get(decision["artifact_id"])
                    return deepcopy(artifact) if artifact else None
            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return None
            effective_policy_id = _resolved_policy_snapshot(
                artifact.get("policy_version_id"),
                policy_version_id,
            )
            effective_policy_version = policy_version
            if effective_policy_id:
                policy = self.policies.get(effective_policy_id)
                if not policy:
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                effective_policy_version = str(policy["version"])
            if ReviewStatus(artifact["review_status"]) in TERMINAL_REVIEW_STATUSES:
                raise ArtifactStateError(
                    ArtifactErrorCode.ARTIFACT_ALREADY_DECIDED,
                    artifact["review_status"],
                    target_status,
                )
            validate_review_transition(artifact["review_status"], target_status)
            decision = {
                "id": new_domain_id("decision"),
                "artifact_id": artifact_id,
                "action": action,
                "from_status": artifact["review_status"],
                "to_status": target_status,
                "reason": reason,
                "reviewer_user_id": (reviewer or {}).get("id"),
                "reviewer_nickname": _reviewer_name(reviewer),
                "policy_version": effective_policy_version,
                "policy_version_id": effective_policy_id,
                "source": decision_source,
                "input_run_ids": list(input_run_ids),
                "input_fingerprints": list(input_fingerprints),
                "coverage_sha256": coverage_sha256,
                "metadata": dict(metadata or {}),
                "idempotency_key": idempotency_key,
                "created_at": _utc_now(),
            }
            self.decisions[decision["id"]] = decision
            artifact["review_status"] = target_status
            if target_status != ReviewStatus.APPROVED.value:
                artifact["download_url"] = None
                artifact["published_key"] = None
            if risk_level is not None:
                artifact["risk_level"] = risk_level
            if rejection_code is not None:
                artifact["rejection_code"] = rejection_code
            artifact["reviewed_at"] = _utc_now()
            artifact["updated_at"] = _utc_now()
            now_dt = datetime.now(UTC)
            now = now_dt.isoformat().replace("+00:00", "Z")
            if ReviewStatus(target_status) in TERMINAL_REVIEW_STATUSES:
                is_manual = decision_source == "admin" or action in {
                    "approve",
                    "reject",
                    "request_changes",
                    "emergency_override",
                }
                self._memory_close_external_review_for_decision(
                    artifact_id=artifact_id,
                    terminal_status="manual_decided" if is_manual else "cancelled",
                    terminal_reason=action,
                    cancel_running_control_jobs=is_manual,
                    now_dt=now_dt,
                )
            for thread in self.review_comments.values():
                if thread["artifact_id"] == artifact_id and not thread.get("locked_at"):
                    thread["locked_at"] = now
                    thread["updated_at"] = now
            if notification is not None:
                await self.enqueue_outbox(notification)
            return deepcopy(artifact)

    async def approve_artifact(
        self,
        artifact_id: str,
        *,
        reviewer: Mapping[str, Any],
        reason: str,
        expected_version: str,
        expected_archive_sha256: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        if not reason or not reason.strip():
            raise ValueError("review_reason_required")
        async with self._lock:
            for decision in self.decisions.values():
                if decision["idempotency_key"] == idempotency_key:
                    if decision["artifact_id"] != artifact_id:
                        raise ValueError("idempotency_key_conflict")
                    artifact = self.artifacts.get(decision["artifact_id"])
                    return deepcopy(artifact) if artifact else None
            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return None
            plugin = self._plugin(artifact["plugin_id"]) or {}
            if artifact["review_status"] != ReviewStatus.PENDING_REVIEW.value:
                raise ArtifactStateError(
                    "artifact_not_pending_review",
                    artifact["review_status"],
                    ReviewStatus.APPROVED.value,
                )
            if (
                reviewer.get("role") != "core_admin"
                and is_admin(reviewer)
                and self.store is not None
                and await store_call(
                    self.store,
                    "find_active_plugin_management_grant",
                    str(reviewer.get("id") or ""),
                    owner_user_id=str(plugin.get("owner_user_id") or ""),
                    plugin_id=str(artifact["plugin_id"]),
                )
            ):
                raise ArtifactStateError(
                    "self_approval_forbidden",
                    artifact["review_status"],
                    ReviewStatus.APPROVED.value,
                )
            if (artifact["version"], artifact["archive_sha256"]) != (
                expected_version,
                expected_archive_sha256,
            ):
                raise ValueError("artifact_identity_changed")
            current = self._with_plugin(artifact)
            if cdn_binding_is_stale(current):
                withdrawn = await self._withdraw_artifact_in_lock(
                    artifact_id,
                    reason=reason,
                    reviewer=reviewer,
                    idempotency_key=idempotency_key,
                    audit_action="manual_approve",
                    cancel_code=CdnPublicationError.code,
                    cancel_message=CDN_WITHDRAWAL_MESSAGE,
                )
                if withdrawn is None:
                    return None
                return withdrawn
            payload = approved_publish_payload(current)
            self._check_version_slot(current)
            effective_policy_id = str(artifact.get("policy_version_id") or "") or None
            effective_policy_version = "p1"
            if effective_policy_id:
                policy = self.policies.get(effective_policy_id)
                if not policy:
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                effective_policy_version = str(policy["version"])
            succeeded = {
                run["type"]
                for run in self.runs.values()
                if run["artifact_id"] == artifact_id
                and run["status"] == "succeeded"
                and run.get("policy_version_id") == effective_policy_id
            }
            manual_mode = (
                str((artifact.get("review_coverage") or {}).get("review_mode") or "") == "manual"
            )
            required_runs = {"precheck"} if manual_mode else {"precheck", "static"}
            if not required_runs.issubset(succeeded):
                raise ValueError("required_review_runs_missing")
            publish_key = f"publish:{artifact_id}"
            existing_publish = next(
                (job for job in self.jobs.values() if job["idempotency_key"] == publish_key), None
            )
            _check_publish_job(existing_publish, artifact_id, effective_policy_id)
            decision = {
                "id": new_domain_id("decision"),
                "artifact_id": artifact_id,
                "action": "approve",
                "from_status": artifact["review_status"],
                "to_status": ReviewStatus.APPROVED.value,
                "reason": reason,
                "reviewer_user_id": reviewer.get("id"),
                "reviewer_nickname": _reviewer_name(reviewer),
                "policy_version": effective_policy_version,
                "policy_version_id": effective_policy_id,
                "source": "admin",
                "input_run_ids": [],
                "input_fingerprints": [],
                "coverage_sha256": "",
                "metadata": dict(payload),
                "idempotency_key": idempotency_key,
                "created_at": _utc_now(),
            }
            self.decisions[decision["id"]] = decision
            artifact["review_status"] = ReviewStatus.APPROVED.value
            now_dt = datetime.now(UTC)
            now = now_dt.isoformat().replace("+00:00", "Z")
            artifact["reviewed_at"] = now
            artifact["updated_at"] = now
            self._memory_close_external_review_for_decision(
                artifact_id=artifact_id,
                terminal_status="manual_decided",
                terminal_reason="approve",
                cancel_running_control_jobs=True,
                now_dt=now_dt,
            )
            for thread in self.review_comments.values():
                if thread["artifact_id"] == artifact_id and not thread.get("locked_at"):
                    thread["locked_at"] = now
                    thread["updated_at"] = now
            job = {
                "id": new_domain_id("job"),
                "artifact_id": artifact_id,
                "type": "publish",
                "status": JobStatus.QUEUED.value,
                "payload": payload,
                "attempts": 0,
                "max_attempts": 5,
                "available_at": now,
                "lease_owner": None,
                "lease_expires_at": None,
                "idempotency_key": publish_key,
                "policy_version_id": artifact.get("policy_version_id"),
                "run_id": None,
                "stage_name": "publish",
                "last_error_code": "",
                "last_error": "",
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
            }
            if existing_publish is None:
                self.jobs[job["id"]] = job
            return deepcopy(artifact)

    async def auto_approve_artifact(
        self,
        artifact_id: str,
        *,
        reason: str,
        expected_archive_sha256: str,
        expected_version: str,
        idempotency_key: str,
        policy_version_id: str,
        input_run_ids: Sequence[str],
        input_fingerprints: Sequence[str],
        coverage_sha256: str,
        metadata: Mapping[str, Any],
        risk_level: str,
    ) -> dict[str, Any] | None:
        if not input_run_ids:
            raise ValueError("required_review_runs_missing")
        async with self._lock:
            for decision in self.decisions.values():
                if decision["idempotency_key"] == idempotency_key:
                    if decision["artifact_id"] != artifact_id:
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    artifact = self.artifacts.get(artifact_id)
                    return deepcopy(artifact) if artifact else None
            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return None
            if artifact["review_status"] != ReviewStatus.SCANNING.value:
                raise ArtifactStateError(
                    ArtifactErrorCode.ARTIFACT_ALREADY_DECIDED,
                    artifact["review_status"],
                    ReviewStatus.APPROVED.value,
                )
            effective_policy_id = _resolved_policy_snapshot(
                artifact.get("policy_version_id"),
                policy_version_id,
            )
            policy = self.policies.get(str(effective_policy_id or ""))
            if not effective_policy_id or not policy:
                raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
            if (artifact["version"], artifact["archive_sha256"]) != (
                expected_version,
                expected_archive_sha256,
            ):
                raise ValueError("artifact_identity_changed")
            current = self._with_plugin(artifact)
            payload = approved_publish_payload(current)
            self._check_version_slot(current)
            policy_doc = _mapping_or_empty(policy.get("policy"))
            ocr_cfg = _mapping_or_empty(policy_doc.get("ocr"))
            optional_ocr_allowed = str(ocr_cfg.get("mode") or "") == "optional" or (
                is_declaration_free_policy_doc(policy_doc)
            )
            unique_run_ids = sorted(set(input_run_ids))
            matching_runs = [self.runs.get(run_id) for run_id in unique_run_ids]
            if any(
                run is None
                or run["artifact_id"] != artifact_id
                or run.get("policy_version_id") != effective_policy_id
                or not _is_valid_auto_approve_run(run, optional_ocr_allowed=optional_ocr_allowed)
                for run in matching_runs
            ):
                raise ValueError("required_review_runs_invalid")

            publish_key = f"publish:{artifact_id}"
            existing_publish = next(
                (job for job in self.jobs.values() if job["idempotency_key"] == publish_key),
                None,
            )
            _check_publish_job(existing_publish, artifact_id, effective_policy_id)

            now = _utc_now()
            decision = {
                "id": new_domain_id("decision"),
                "artifact_id": artifact_id,
                "action": "auto_approve",
                "from_status": artifact["review_status"],
                "to_status": ReviewStatus.APPROVED.value,
                "reason": reason,
                "reviewer_user_id": None,
                "reviewer_nickname": "自动策略",
                "policy_version": str(policy["version"]),
                "policy_version_id": effective_policy_id,
                "source": "policy",
                "input_run_ids": unique_run_ids,
                "input_fingerprints": sorted(set(input_fingerprints)),
                "coverage_sha256": coverage_sha256,
                "metadata": {**metadata, **payload},
                "idempotency_key": idempotency_key,
                "created_at": now,
            }
            publish_job = {
                "id": new_domain_id("job"),
                "artifact_id": artifact_id,
                "type": JobType.PUBLISH.value,
                "status": JobStatus.QUEUED.value,
                "payload": payload,
                "attempts": 0,
                "max_attempts": 5,
                "available_at": now,
                "lease_owner": None,
                "lease_expires_at": None,
                "idempotency_key": publish_key,
                "policy_version_id": effective_policy_id,
                "run_id": None,
                "stage_name": "",
                "last_error_code": "",
                "last_error": "",
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
            }
            self.decisions[decision["id"]] = decision
            artifact["review_status"] = ReviewStatus.APPROVED.value
            artifact["risk_level"] = risk_level
            artifact["reviewed_at"] = now
            artifact["updated_at"] = now
            self._memory_close_external_review_for_decision(
                artifact_id=artifact_id,
                terminal_status="cancelled",
                terminal_reason="auto_approve",
                cancel_running_control_jobs=False,
                now_dt=datetime.now(UTC),
            )
            for thread in self.review_comments.values():
                if thread["artifact_id"] == artifact_id and not thread.get("locked_at"):
                    thread["locked_at"] = now
                    thread["updated_at"] = now
            if existing_publish is None:
                self.jobs[publish_job["id"]] = publish_job
            return deepcopy(artifact)

    def _memory_close_external_review_for_decision(
        self,
        *,
        artifact_id: str,
        terminal_status: str,
        terminal_reason: str,
        cancel_running_control_jobs: bool,
        now_dt: datetime,
    ) -> None:
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        for req in self.external_review_requests.values():
            if req["artifact_id"] == artifact_id and req["request_state"] == "active":
                req.update(
                    {
                        "request_state": "terminal",
                        "phase": "cancelled",
                        "terminal_status": terminal_status,
                        "terminal_reason": terminal_reason,
                        "finished_at": now_dt,
                        "next_reconcile_at": None,
                        "updated_at": now_dt,
                    }
                )
        for job in self.jobs.values():
            if (
                job.get("artifact_id") != artifact_id
                or job.get("type") not in REVIEW_JOB_TYPES
                or job.get("stage_name") == "runtime:shadow"
            ):
                continue
            status = job.get("status")
            should_cancel = status == JobStatus.QUEUED.value or (
                status == JobStatus.RUNNING.value
                and (
                    cancel_running_control_jobs
                    or job.get("type") not in {JobType.PRECHECK.value, JobType.ROUTE_REVIEW.value}
                )
            )
            if should_cancel:
                job.update(
                    {
                        "status": JobStatus.CANCELLED.value,
                        "lease_owner": None,
                        "lease_expires_at": None,
                        "completed_at": now_iso,
                        "updated_at": now_iso,
                    }
                )

    async def prepare_whitelist_publication(
        self,
        artifact: Mapping[str, Any],
        inspection: PrecheckResult | None,
        *,
        expected_repo_version: str,
        expected_cdn_generation: int,
    ) -> bool:
        artifact_id = artifact["id"]
        async with self._lock:
            row = self.artifacts.get(artifact_id)
            if not row:
                return False
            current = self._with_plugin(row, publication_context=True)
            if current["review_status"] != ReviewStatus.QUARANTINED.value:
                return bool(current.get("whitelist_approval"))
            if current["publication_status"] != PublicationStatus.UNPUBLISHED.value:
                return False
            if not should_approve_whitelist(
                current, artifact, inspection, expected_repo_version, expected_cdn_generation
            ):
                await self.enqueue_job(precheck_job(artifact_id))
                await self.enqueue_outbox(_submitted_event(row))
                row.update(review_status=ReviewStatus.PRECHECKING.value, updated_at=_utc_now())
                return False
            assert inspection is not None
            self._check_version_slot(
                {**current, "normalized_version": inspection.normalized_version}
            )
            now = _utc_now()
            decision_key = f"cdn-whitelist-approve:{artifact_id}"
            if any(item["idempotency_key"] == decision_key for item in self.decisions.values()):
                raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
            await self.record_decision(
                artifact_id,
                action="auto_approve",
                from_status=ReviewStatus.QUARANTINED.value,
                to_status=ReviewStatus.APPROVED.value,
                reason="发布作业验证隔离包并复核管理员白名单",
                reviewer={"internal_username": "管理员白名单直发"},
                source="system",
                idempotency_key=decision_key,
                metadata=approval_metadata(current, inspection),
            )
            row.update(
                review_status=ReviewStatus.APPROVED.value,
                publication_status=PublicationStatus.PUBLISHING.value,
                risk_level="low",
                version=inspection.version,
                normalized_version=inspection.normalized_version,
                tree_sha256=inspection.tree_sha256,
                reviewed_at=now,
                updated_at=now,
            )
            return True

    async def request_revoke_artifact(
        self,
        artifact_id: str,
        *,
        reason: str,
        reviewer: Mapping[str, Any],
        idempotency_key: str,
        historical: bool = False,
        source: str = "admin",
        input_fingerprints: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        finding_link: Mapping[str, Any] | None = None,
        notification: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        decision_metadata = dict(metadata or {})
        if historical:
            if finding_link:
                raise ValueError(ArtifactErrorCode.STABLE_RELEASE_CORRELATION_REQUIRED.value)
            decision_metadata["historical"] = True
        fingerprints = [str(item) for item in input_fingerprints if str(item)]
        link_payload = dict(finding_link or {})
        notification_payload = dict(notification or {})
        async with self._lock:
            for decision in self.decisions.values():
                if decision["idempotency_key"] == idempotency_key:
                    if not _same_revoke_request(
                        decision,
                        artifact_id=artifact_id,
                        reason=reason,
                        reviewer=reviewer,
                        source=source,
                        input_fingerprints=fingerprints,
                        metadata=decision_metadata,
                    ):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    if link_payload:
                        link_event = next(
                            (
                                event
                                for event in self.finding_events.values()
                                if event["idempotency_key"] == link_payload["idempotency_key"]
                            ),
                            None,
                        )
                        if not link_event or not _same_finding_link_request(
                            link_event, link_payload
                        ):
                            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    if notification_payload:
                        outbox_event = next(
                            (
                                event
                                for event in self.outbox.values()
                                if event["dedupe_key"] == notification_payload["dedupe_key"]
                            ),
                            None,
                        )
                        if not outbox_event or not _same_outbox_request(
                            outbox_event, notification_payload
                        ):
                            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    artifact = self.artifacts.get(artifact_id)
                    return deepcopy(artifact) if artifact else None
            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return None
            plugin = self._plugin(artifact["plugin_id"])
            if not plugin:
                return None
            is_current = plugin.get("current_artifact_id") == artifact_id
            if historical and is_current:
                raise ValueError("artifact_is_current_release")
            if not historical and not is_current:
                raise ArtifactStateError(
                    "artifact_not_current_release",
                    artifact["publication_status"],
                    PublicationStatus.REVOKING.value,
                )
            validate_publication_transition(
                artifact["publication_status"], PublicationStatus.REVOKING.value
            )
            now = _utc_now()
            effective_policy_id = str(artifact.get("policy_version_id") or "") or None
            effective_policy_version = "p1"
            if effective_policy_id:
                policy = self.policies.get(effective_policy_id)
                if not policy:
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                effective_policy_version = str(policy["version"])
            finding = None
            link_event = None
            target_status = ""
            target_correlation: dict[str, Any] = {}
            if link_payload:
                finding = self._memory_finding(str(link_payload["finding_id"]))
                if not finding or finding["artifact_id"] != link_payload["candidate_artifact_id"]:
                    raise ValueError("artifact_finding_not_found")
                candidate = self.artifacts.get(str(link_payload["candidate_artifact_id"]))
                if not candidate or candidate["plugin_id"] != artifact["plugin_id"]:
                    raise ValueError(ArtifactErrorCode.STABLE_RELEASE_CORRELATION_REQUIRED.value)
                target_status = str(link_payload.get("status") or finding["status"])
                target_correlation = dict(link_payload.get("correlation") or {})
                if (
                    finding.get("severity") != "critical"
                    or target_status not in {"open", "accepted"}
                    or link_payload.get("affects_current_release") is not True
                    or str(target_correlation.get("stable_artifact_id") or "") != artifact_id
                ):
                    raise ValueError(ArtifactErrorCode.STABLE_RELEASE_CORRELATION_REQUIRED.value)
                link_event = next(
                    (
                        event
                        for event in self.finding_events.values()
                        if event["idempotency_key"] == link_payload["idempotency_key"]
                    ),
                    None,
                )
                if link_event:
                    if not _same_finding_link_request(link_event, link_payload) or (
                        finding.get("status") != target_status
                        or dict(finding.get("correlation") or {}) != target_correlation
                        or not bool(finding.get("affects_current_release"))
                    ):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                elif int(finding.get("version") or 1) != int(link_payload["expected_version"]):
                    raise ValueError(ArtifactErrorCode.FINDING_VERSION_CONFLICT.value)
                elif not _same_finding_snapshot(finding, link_payload.get("expected_finding")):
                    raise ValueError(ArtifactErrorCode.FINDING_VERSION_CONFLICT.value)
            existing_outbox = None
            if notification_payload:
                existing_outbox = next(
                    (
                        event
                        for event in self.outbox.values()
                        if event["dedupe_key"] == notification_payload["dedupe_key"]
                    ),
                    None,
                )
                if existing_outbox and not _same_outbox_request(
                    existing_outbox, notification_payload
                ):
                    raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
            expected_job_payload = {"reason": reason, **decision_metadata}
            existing_job = next(
                (job for job in self.jobs.values() if job["idempotency_key"] == idempotency_key),
                None,
            )
            if existing_job and (
                existing_job["artifact_id"] != artifact_id
                or existing_job["type"] != JobType.REVOKE.value
                or dict(existing_job.get("payload") or {}) != expected_job_payload
                or (str(existing_job.get("policy_version_id") or "") or None) != effective_policy_id
            ):
                raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
            decision = {
                "id": new_domain_id("decision"),
                "artifact_id": artifact_id,
                "action": "revoke",
                "from_status": artifact["publication_status"],
                "to_status": PublicationStatus.REVOKING.value,
                "reason": reason,
                "reviewer_user_id": reviewer.get("id"),
                "reviewer_nickname": _reviewer_name(reviewer),
                "policy_version": effective_policy_version,
                "policy_version_id": effective_policy_id,
                "source": source,
                "input_run_ids": [],
                "input_fingerprints": fingerprints,
                "coverage_sha256": "",
                "metadata": decision_metadata,
                "idempotency_key": idempotency_key,
                "created_at": now,
            }
            if finding is not None and link_event is None:
                old_status = str(finding.get("status") or "open")
                old_affects = bool(finding.get("affects_current_release"))
                finding["status"] = target_status
                finding["correlation"] = target_correlation
                finding["affects_current_release"] = True
                finding["status_actor_user_id"] = link_payload.get("actor_user_id")
                finding["status_actor_nickname"] = str(link_payload.get("actor_nickname") or "")
                finding["status_updated_at"] = now
                finding["version"] = int(finding.get("version") or 1) + 1
                event = {
                    "id": str(link_payload.get("id") or new_domain_id("finding_event")),
                    "finding_id": finding["id"],
                    "artifact_id": finding["artifact_id"],
                    "type": (
                        "status_changed"
                        if old_status != target_status
                        else (
                            "current_release_linked" if not old_affects else "correlation_changed"
                        )
                    ),
                    "from_status": old_status,
                    "to_status": target_status,
                    "actor_user_id": link_payload.get("actor_user_id"),
                    "actor_nickname": str(link_payload.get("actor_nickname") or ""),
                    "actor_source": str(link_payload.get("actor_source") or "user"),
                    "reason": str(link_payload.get("reason") or ""),
                    "metadata": dict(link_payload.get("metadata") or {}),
                    "idempotency_key": str(link_payload["idempotency_key"]),
                    "created_at": now,
                }
                self.finding_events[event["id"]] = event
            self.decisions[decision["id"]] = decision
            artifact["publication_status"] = PublicationStatus.REVOKING.value
            artifact["updated_at"] = now
            if is_current:
                plugin["status"] = "unlisted"
            job = {
                "id": new_domain_id("job"),
                "artifact_id": artifact_id,
                "type": "revoke",
                "status": JobStatus.QUEUED.value,
                "payload": expected_job_payload,
                "attempts": 0,
                "max_attempts": 5,
                "available_at": now,
                "lease_owner": None,
                "lease_expires_at": None,
                "idempotency_key": idempotency_key,
                "policy_version_id": artifact.get("policy_version_id"),
                "run_id": None,
                "stage_name": "revoke",
                "last_error_code": "",
                "last_error": "",
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
            }
            if existing_job is None:
                self.jobs[job["id"]] = job
            if notification_payload and existing_outbox is None:
                outbox_event = {
                    "id": str(notification_payload.get("id") or new_domain_id("outbox")),
                    "event_type": str(notification_payload["event_type"]),
                    "aggregate_type": str(notification_payload["aggregate_type"]),
                    "aggregate_id": str(notification_payload["aggregate_id"]),
                    "recipient_user_id": notification_payload.get("recipient_user_id"),
                    "payload": dict(notification_payload.get("payload") or {}),
                    "dedupe_key": str(notification_payload["dedupe_key"]),
                    "status": "queued",
                    "attempts": 0,
                    "available_at": now,
                    "lease_owner": None,
                    "lease_expires_at": None,
                    "delivered_at": None,
                    "last_error": "",
                    "created_at": now,
                    "updated_at": now,
                }
                self.outbox[outbox_event["id"]] = outbox_event
            return deepcopy(artifact)

    async def publish_artifact(
        self,
        artifact_id: str,
        *,
        expected_artifact: Mapping[str, Any],
        published_key: str,
        download_url: str,
        expected_repo: str | None = None,
        expected_owner_user_id: str | None = None,
        expected_cdn_generation: int = 0,
        verified_archive_sha256: str | None = None,
        verified_repository: Mapping[str, str] | None = None,
        published_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        async with self._lock:
            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return None
            plugin = self._plugin(artifact["plugin_id"])
            if not plugin:
                raise ValueError("repository_authorization_changed")
            current = self._with_plugin(artifact, publication_context=True)
            check_package_generation(current, expected_cdn_generation)
            _check_publication_review(
                current,
                expected_artifact,
                expected_repo,
                expected_owner_user_id,
                verified_archive_sha256,
                verified_repository,
            )
            if artifact["publication_status"] == "published":
                if artifact["published_key"] != published_key:
                    raise ValueError("published_key_changed")
                return deepcopy(artifact)
            self._check_version_slot(current)
            validate_publication_transition(artifact["publication_status"], "published")
            now = _utc_now()
            zip_patch = (
                _published_plugin_patch(plugin, current, published_metadata, download_url)
                if current.get("hosting_mode") == "zip"
                else None
            )
            if zip_patch is not None and current["submitted_by"] != plugin["owner_user_id"]:
                proof = current["submitted_by_snapshot"]["repository_authorization"]
                if not self.store.find_active_plugin_management_grant(
                    current["submitted_by"],
                    owner_user_id=plugin["owner_user_id"],
                    plugin_id=plugin["id"],
                    grant_id=proof["management_grant_id"],
                ):
                    raise ValueError("plugin_management_grant_revoked")
            if zip_patch is not None or matches_latest_version(current):
                self.store.apply_artifact_publication(plugin["id"], artifact_id, now, zip_patch)
            artifact.update(
                publication_status="published",
                published_key=published_key,
                download_url=None,
                published_at=now,
                updated_at=now,
            )
            return deepcopy(artifact)

    async def revoke_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        artifact = self.artifacts.get(artifact_id)
        if not artifact:
            return None
        validate_publication_transition(
            artifact["publication_status"], PublicationStatus.REVOKED.value
        )
        artifact.update(
            {
                "publication_status": PublicationStatus.REVOKED.value,
                "download_url": None,
                "revoked_at": _utc_now(),
                "updated_at": _utc_now(),
            }
        )
        plugin = self._plugin(artifact["plugin_id"])
        if plugin and plugin.get("current_artifact_id") == artifact_id:
            plugin["current_artifact_id"] = None
            plugin["status"] = "unlisted"
        return deepcopy(artifact)

    async def list_current_publications(
        self, plugin_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        publications: dict[str, dict[str, Any]] = {}
        for plugin_id in plugin_ids:
            plugin = self._plugin(plugin_id)
            artifact = self.artifacts.get(str((plugin or {}).get("current_artifact_id") or ""))
            if artifact:
                publications[plugin_id] = deepcopy(
                    {
                        **artifact,
                        "plugin_id": plugin_id,
                        "repo_version": plugin.get("repo_version", "") if plugin else "",
                    }
                )
        return publications

    async def list_published_artifacts(
        self, plugin_id: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), 100))
        matching = [
            artifact
            for artifact in self.artifacts.values()
            if str(artifact.get("plugin_id") or "") == str(plugin_id)
            and artifact.get("publication_status") == "published"
        ]
        matching.sort(
            key=lambda item: (
                str(item.get("published_at") or item.get("created_at") or ""),
                str(item.get("created_at") or ""),
            ),
            reverse=True,
        )
        return deepcopy(matching[:clamped])

    async def list_review_decisions(self, artifact_id: str) -> list[dict[str, Any]]:
        values = [
            decision
            for decision in self.decisions.values()
            if decision["artifact_id"] == artifact_id
        ]
        return deepcopy(sorted(values, key=lambda item: item["created_at"]))

    async def record_decision(
        self,
        artifact_id: str,
        *,
        action: str,
        from_status: str,
        to_status: str,
        reason: str,
        reviewer: Mapping[str, Any] | None,
        idempotency_key: str,
        policy_version: str = "p1",
        policy_version_id: str | None = None,
        source: str | None = None,
        input_run_ids: Sequence[str] = (),
        input_fingerprints: Sequence[str] = (),
        coverage_sha256: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        for decision in self.decisions.values():
            if decision["idempotency_key"] == idempotency_key:
                if decision["artifact_id"] != artifact_id:
                    raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                return deepcopy(decision)
        artifact = self.artifacts.get(artifact_id)
        if not artifact:
            raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
        effective_policy_id = _resolved_policy_snapshot(
            artifact.get("policy_version_id"),
            policy_version_id,
        )
        effective_policy_version = policy_version
        if effective_policy_id:
            policy = self.policies.get(effective_policy_id)
            if not policy:
                raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
            effective_policy_version = str(policy["version"])
        decision_source = source or (
            "policy" if action in {"auto_reject", "auto_approve"} else "admin"
        )
        decision = {
            "id": new_domain_id("decision"),
            "artifact_id": artifact_id,
            "action": action,
            "from_status": from_status,
            "to_status": to_status,
            "reason": reason,
            "reviewer_user_id": (reviewer or {}).get("id"),
            "reviewer_nickname": _reviewer_name(reviewer),
            "policy_version": effective_policy_version,
            "policy_version_id": effective_policy_id,
            "source": decision_source,
            "input_run_ids": list(input_run_ids),
            "input_fingerprints": list(input_fingerprints),
            "coverage_sha256": coverage_sha256,
            "metadata": dict(metadata or {}),
            "idempotency_key": idempotency_key,
            "created_at": _utc_now(),
        }
        self.decisions[decision["id"]] = decision
        return deepcopy(decision)

    async def enqueue_outbox(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        for event in self.outbox.values():
            if event["dedupe_key"] == payload["dedupe_key"]:
                return deepcopy(event)
        now = _utc_now()
        event = {
            "id": str(payload.get("id") or new_domain_id("outbox")),
            "event_type": str(payload["event_type"]),
            "aggregate_type": str(payload["aggregate_type"]),
            "aggregate_id": str(payload["aggregate_id"]),
            "recipient_user_id": payload.get("recipient_user_id"),
            "payload": dict(payload.get("payload") or {}),
            "dedupe_key": str(payload["dedupe_key"]),
            "status": "queued",
            "attempts": 0,
            "available_at": now,
            "lease_owner": None,
            "lease_expires_at": None,
            "delivered_at": None,
            "last_error": "",
            "created_at": now,
            "updated_at": now,
        }
        self.outbox[event["id"]] = event
        return deepcopy(event)

    async def list_pending_outbox(self, limit: int) -> list[dict[str, Any]]:
        items = [event for event in self.outbox.values() if event["status"] in {"queued", "failed"}]
        items.sort(key=lambda item: item["created_at"])
        return deepcopy(items[:limit])

    async def has_pending_outbox(self, now: datetime | None = None) -> bool:
        """Return whether any outbox event currently satisfies the claim predicate."""
        current_time = now or datetime.now(UTC)
        for event in self.outbox.values():
            if event["attempts"] >= 5:
                continue
            if (
                event["status"] in {"queued", "failed"}
                and _parse_time(event["available_at"]) <= current_time
            ):
                return True
            if (
                event["status"] == "running"
                and event.get("lease_expires_at")
                and _parse_time(event["lease_expires_at"]) < current_time
            ):
                return True
        return False

    async def claim_outbox(
        self, worker_id: str, limit: int, lease_seconds: int
    ) -> list[dict[str, Any]]:
        async with self._lock:
            now = datetime.now(UTC)
            candidates = []
            for event in self.outbox.values():
                available = _parse_time(event["available_at"]) <= now
                expired = event["status"] == "running" and (
                    event.get("lease_expires_at") and _parse_time(event["lease_expires_at"]) < now
                )
                if event["attempts"] < 5 and (
                    (event["status"] in {"queued", "failed"} and available) or expired
                ):
                    candidates.append(event)
            candidates.sort(key=lambda item: (item["available_at"], item["created_at"]))
            claimed = candidates[:limit]
            for event in claimed:
                event["status"] = "running"
                event["attempts"] += 1
                event["lease_owner"] = worker_id
                event["lease_expires_at"] = (now + timedelta(seconds=lease_seconds)).isoformat()
                event["updated_at"] = _utc_now()
            return deepcopy(claimed)

    async def complete_outbox(self, event_id: str, worker_id: str) -> bool:
        event = self.outbox.get(event_id)
        if not event or event["status"] != "running" or event.get("lease_owner") != worker_id:
            return False
        event.update(
            {
                "status": "delivered",
                "lease_owner": None,
                "lease_expires_at": None,
                "delivered_at": _utc_now(),
                "updated_at": _utc_now(),
            }
        )
        return True

    async def fail_outbox(
        self,
        event_id: str,
        worker_id: str,
        *,
        error_message: str,
        retry: bool,
        retry_delay_seconds: int = 0,
    ) -> bool:
        event = self.outbox.get(event_id)
        if not event or event["status"] != "running" or event.get("lease_owner") != worker_id:
            return False
        should_retry = retry and event["attempts"] < 5
        event.update(
            {
                "status": "failed" if should_retry else "cancelled",
                "available_at": (
                    datetime.now(UTC) + timedelta(seconds=retry_delay_seconds)
                ).isoformat(),
                "lease_owner": None,
                "lease_expires_at": None,
                "last_error": error_message,
                "updated_at": _utc_now(),
            }
        )
        return True

    async def mark_outbox_delivered(self, event_id: str) -> bool:
        event = self.outbox.get(event_id)
        if not event or event["status"] == "delivered":
            return False
        event["status"] = "delivered"
        event["delivered_at"] = _utc_now()
        event["updated_at"] = _utc_now()
        return True

    def _can_retry_publish(self, artifact: Mapping[str, Any]) -> bool:
        if artifact["review_status"] != "approved" or artifact["publication_status"] not in {
            "unpublished",
            "publish_failed",
        }:
            return False
        jobs = [j for j in self.jobs.values() if j["artifact_id"] == artifact["id"]]
        return failed_publish_job(artifact, jobs) is not None

    def _check_version_slot(self, artifact: Mapping[str, Any]) -> None:
        plugin_id, version = artifact["plugin_id"], artifact["normalized_version"]
        generation = cdn_generation(artifact) if artifact_has_cdn_binding(artifact) else None
        request = None
        if generation is not None:
            request = getattr(self.store, "_cdn_review_requests", {}).get(
                (plugin_id, generation, version)
            )
        owner_selection = None
        for decision in reversed(self.decisions.values()):
            if decision["action"] != "author_rereview":
                continue
            candidate = self.artifacts.get(decision["artifact_id"])
            evidence = decision["metadata"]
            if (
                candidate
                and generation is not None
                and candidate["plugin_id"] == plugin_id
                and candidate["normalized_version"] == version
                and candidate["review_status"] != "withdrawn"
                and evidence.get("artifact_id") == candidate["id"]
                and (candidate["submitted_by_snapshot"].get("review_snapshot") or {}).get(
                    "cdn_generation"
                )
                == generation
            ):
                owner_selection = evidence
                break
        others = [
            a
            for a in self.artifacts.values()
            if a["id"] != artifact["id"]
            and a["plugin_id"] == plugin_id
            and a.get("normalized_version") == version
        ]
        check_version_slot(
            artifact,
            request,
            owner_selection,
            already_published=any(
                a.get("published_at")
                or a.get("published_key")
                or a["publication_status"] in {"published", "revoking", "revoked", "revoke_failed"}
                for a in others
            ),
            other_approved=any(a["review_status"] == "approved" for a in others),
        )

    def _with_plugin(
        self, artifact: Mapping[str, Any], *, publication_context: bool = False
    ) -> dict[str, Any]:
        plugin = self._plugin(str(artifact["plugin_id"])) or {}
        current = self.artifacts.get(str(plugin.get("current_artifact_id") or "")) or {}
        owner = self._user(str(plugin.get("owner_user_id") or ""))
        submitter = self._user(str(artifact.get("submitted_by") or ""))
        approval = None
        original = None
        if publication_context and artifact.get("review_status") == ReviewStatus.APPROVED.value:
            for decision in reversed(list(self.decisions.values())):
                if (
                    decision["artifact_id"] != artifact["id"]
                    or decision["action"] not in {"approve", "manual_approve", "auto_approve"}
                    or decision["to_status"] != "approved"
                ):
                    continue
                metadata = decision.get("metadata") or {}
                keys = {f"publish:{artifact['id']}", f"publish:{decision['id']}"}
                if metadata.get("cdn_whitelist") is True:
                    keys.add(f"cdn-whitelist-publish:{artifact['id']}")
                original = next(
                    (
                        job["payload"]
                        for job in self.jobs.values()
                        if job["idempotency_key"] in keys
                    ),
                    None,
                )
                if metadata.get("cdn_whitelist") is True:
                    approval = _whitelist_audit(metadata, original)
                break
        result = {
            **artifact,
            "cdn_enabled": cdn_enabled(plugin),
            "cdn_generation": cdn_generation(plugin),
            "cdn_whitelist": cdn_whitelist(plugin),
            "repo_external_id": plugin.get("repo_external_id"),
            "whitelist_approval": approval,
            "approval_payload": original,
            "plugin_name": plugin.get("name", artifact["plugin_id"]),
            "plugin_author": plugin.get("author", ""),
            "hosting_mode": plugin.get("hosting_mode") or artifact.get("hosting_mode"),
            "plugin_repo": plugin.get("repo", artifact.get("source_repo", "")),
            "repo_version": plugin.get("repo_version", ""),
            "plugin_logo_object_key": plugin.get("logo_object_key", ""),
            "current_artifact_id": plugin.get("current_artifact_id"),
            "can_retry_publish": self._can_retry_publish(artifact),
            "published_version": current.get("version", ""),
            "owner_user_id": plugin.get("owner_user_id"),
            "owner_github_login": plugin.get("owner_github_login", ""),
            "owner_role": (owner or {}).get("role", ""),
            "owner_github_id": (owner or {}).get("github_id"),
            "submitter_role": (submitter or {}).get("role", ""),
        }
        proof = (artifact.get("submitted_by_snapshot") or {}).get("repository_authorization") or {}
        whitelist = result["cdn_whitelist"] and result["submitted_by"] == result["owner_user_id"]
        if publication_context and (whitelist or _needs_binding_check(proof)):
            subscription = getattr(self.store, "_cdn_subscriptions", {}).get(artifact["plugin_id"])
            repo_key = artifact["source_repo"].lower()
            binding = max(
                (
                    item
                    for item in self.store.list_git_repository_bindings(include_revoked=True)
                    if item["normalized_repo"].lower() == repo_key
                ),
                key=lambda item: item["binding_generation"],
                default=None,
            )
            result["binding_valid"] = _publication_binding_valid(
                result, proof, subscription, binding
            )
            if whitelist:
                result["whitelist_identity"] = whitelist_identity(result, subscription, binding)
        return result

    def _user(self, user_id: str) -> dict[str, Any] | None:
        if not self.store or not user_id:
            return None
        finder = getattr(self.store, "get_user_by_id", None)
        return finder(user_id) if finder else None

    def _plugin(self, plugin_id: str) -> dict[str, Any] | None:
        if not self.store:
            return None
        finder = getattr(self.store, "get_plugin", None)
        return finder(plugin_id) if finder else None

    def _plugin_owner(self, plugin_id: str) -> str | None:
        return (self._plugin(plugin_id) or {}).get("owner_user_id")


def _check_publish_job(
    job: Mapping[str, Any] | None, artifact_id: str, policy_id: str | None
) -> None:
    if job is not None and (
        job["artifact_id"] != artifact_id
        or job["type"] != JobType.PUBLISH.value
        or job["policy_version_id"] != policy_id
    ):
        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)


def _whitelist_audit(metadata: Mapping[str, Any], original_job: Mapping[str, Any] | None) -> dict:
    # Older approvals kept the CDN generation on their original publish job.
    audit = dict(metadata)
    if "cdn_generation" not in audit and original_job is not None:
        audit["cdn_generation"] = int(original_job.get("cdn_generation") or 0)
    return audit


def _needs_binding_check(proof: Mapping[str, Any]) -> bool:
    return bool(
        proof.get("id")
        or proof.get("binding_generation")
        or proof.get("mode") == "cdn_subscription"
    )


def _publication_binding_valid(
    artifact: Mapping[str, Any],
    proof: Mapping[str, Any],
    subscription: Mapping[str, Any] | None,
    binding: Mapping[str, Any] | None,
) -> bool:
    if not _needs_binding_check(proof):
        return True
    if proof.get("mode") == "cdn_subscription":
        if not subscription or subscription["generation"] != artifact["cdn_generation"]:
            return False
        bound = subscription["authorization"]
        if not bound or any(
            proof.get(key) != bound.get(key)
            for key in ("id", "owner_id", "user_id", "plugin_owner_user_id", "binding_generation")
        ):
            return False
    generation = proof.get("binding_generation")
    if not binding:
        return generation is None and proof.get("provider", "github") == "github"
    return (
        binding["revoked_at"] is None
        and binding["binding_generation"] == (generation if generation is not None else 1)
        and binding["user_id"] == proof.get("user_id")
        and binding["repo_external_id"] == str(proof.get("id") or "")
        and binding["owner_id"] == str(proof.get("owner_id") or "")
        and binding["normalized_repo"] == artifact["source_repo"]
    )


def _published_plugin_patch(
    plugin: Mapping[str, Any],
    artifact: Mapping[str, Any],
    published_metadata: Mapping[str, Any] | None,
    download_url: str,
) -> dict[str, Any]:
    source = published_metadata or {}
    for field in ("name", "author"):
        registered = str(plugin.get(field) or "").strip().lower()
        if not registered or registered != str(source.get(field) or "").strip().lower():
            raise ValueError("plugin_identity_mismatch")
    patch = {
        key: source[key]
        for key in (
            "display_name",
            "desc",
            "short_desc",
            "tags",
            "support_platforms",
            "astrbot_version",
            "social_link",
            "contributors",
            "links",
            "i18n",
            "readme_content",
            "readme_filename",
            "logo",
            "logo_object_key",
            "logo_mime",
            "logo_sha256",
        )
        if key in source
    }
    patch.update(
        {
            "version": str(artifact.get("version") or ""),
            "repo_version": str(artifact.get("version") or ""),
            "download_url": str(download_url or ""),
        }
    )
    plugin_meta = _mapping_or_empty(plugin.get("metadata"))
    category_explicit = bool(
        plugin.get("category_explicit")
        if "category_explicit" in plugin
        else plugin_meta.get("category_explicit", False)
    )
    category_source = str(plugin.get("category_source") or "")
    if category_source == "ai":
        patch["category"] = str(plugin.get("category") or source.get("category") or "other")
        patch["category_source"] = "ai"
        patch["category_explicit"] = False
    elif category_source != "reviewer" and not category_explicit:
        patch["category"] = str(source.get("category") or "other")
        patch["category_source"] = "user"
        patch["category_explicit"] = False
    return patch


def _check_publication_review(
    artifact: Mapping[str, Any],
    expected_artifact: Mapping[str, Any],
    expected_repo: str | None,
    expected_owner_user_id: str | None,
    verified_archive_sha256: str | None,
    verified_repository: Mapping[str, str] | None,
) -> None:
    if artifact["review_status"] != ReviewStatus.APPROVED.value:
        raise ValueError("artifact_not_approved")
    reviewed_package_version(artifact)
    check_submission_owner(artifact)
    if any(
        artifact.get(key) != expected_artifact.get(key)
        for key in (
            "id",
            "plugin_id",
            "archive_sha256",
            "tree_sha256",
            "version",
            "normalized_version",
            "size_bytes",
            "path_suffix",
            "source_repo",
            "source_ref",
            "source_commit_sha",
            "submitted_by",
            "submitted_by_snapshot",
            "quarantine_key",
        )
    ):
        raise ValueError("artifact_identity_changed")
    if artifact.get("approval_payload") is not None:
        check_publish_payload(artifact, artifact["approval_payload"])
    proof = (artifact.get("submitted_by_snapshot") or {}).get("repository_authorization")
    if artifact.get("hosting_mode") == "zip":
        if (
            not proof
            or proof.get("mode") != "zip"
            or proof.get("user_id") != artifact["submitted_by"]
            or proof.get("acting_user_id") != artifact["submitted_by"]
            or bool(proof.get("management_grant_id"))
            != (artifact["submitted_by"] != artifact["owner_user_id"])
        ):
            raise ValueError("repository_authorization_changed")
        if (
            str(artifact.get("source_repo") or "")
            or expected_repo not in {None, ""}
            or (
                expected_owner_user_id is not None
                and artifact.get("owner_user_id") != expected_owner_user_id
            )
        ):
            raise ValueError("repository_authorization_changed")
    else:
        if (
            normalize_supported_git_repo(artifact["plugin_repo"])
            != normalize_supported_git_repo(artifact["source_repo"])
            or (expected_repo is not None and artifact["plugin_repo"] != expected_repo)
            or (
                expected_owner_user_id is not None
                and artifact["owner_user_id"] != expected_owner_user_id
            )
            or (proof and (not expected_repo or not expected_owner_user_id))
            or (
                proof
                and proof.get("id")
                and artifact.get("repo_external_id")
                and str(proof["id"]) != artifact["repo_external_id"]
            )
        ):
            raise ValueError("repository_authorization_changed")

    if verified_archive_sha256 is not None and not artifact.get("whitelist_approval"):
        raise ValueError("artifact_not_approved")
    if artifact.get("hosting_mode") != "zip" and artifact.get("whitelist_approval"):
        if not expected_repo or not expected_owner_user_id:
            raise ValueError("repository_authorization_changed")
        if verified_archive_sha256 != artifact["archive_sha256"]:
            raise ValueError("artifact_identity_changed")
        check_whitelist_approval(artifact)
        check_verified_repository(artifact["whitelist_approval"], verified_repository)
    if artifact.get("hosting_mode") != "zip" and artifact.get("binding_valid") is False:
        raise ValueError("repository_authorization_changed")


def artifact_status_event(
    artifact: Mapping[str, Any],
    event_type: str,
    suffix: str,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event_type": event_type,
        "aggregate_type": "artifact",
        "aggregate_id": artifact["id"],
        "recipient_user_id": artifact.get("submitted_by"),
        "payload": {
            "artifact_id": artifact["id"],
            "plugin_id": artifact["plugin_id"],
            **({"suppress_email": True} if artifact.get("suppress_email") is True else {}),
            **dict(extra or {}),
        },
        "dedupe_key": f"artifact:{artifact['id']}:{suffix}",
    }


def _submitted_event(artifact: Mapping[str, Any]) -> dict[str, Any]:
    return artifact_status_event(artifact, "artifact_submitted", "submitted")


def _has_review_package_version(payload: Mapping[str, Any]) -> bool:
    snapshot = payload.get("submitted_by_snapshot") or {}
    review_snapshot = snapshot.get("review_snapshot") or {}
    return bool(str(review_snapshot.get("package_version") or "").strip())


def _plugin_unlisted_withdrawal_snapshot(artifact: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = dict(_mapping_or_empty(artifact.get("submitted_by_snapshot")))
    withdrawal = dict(_mapping_or_empty(snapshot.get("withdrawal")))
    withdrawal["reason"] = "plugin_unlisted"
    snapshot["withdrawal"] = withdrawal
    return snapshot


def _has_plugin_unlisted_closeout(existing: Mapping[str, Any]) -> bool:
    snapshot = _mapping_or_empty(existing.get("submitted_by_snapshot"))
    withdrawal = _mapping_or_empty(snapshot.get("withdrawal"))
    return (
        withdrawal.get("reason") == "plugin_unlisted"
        or existing.get("_plugin_unlisted_closeout") is True
    )


def _has_inmemory_plugin_unlisted_closeout(repository: Any, artifact: Mapping[str, Any]) -> bool:
    if _has_plugin_unlisted_closeout(artifact):
        return True
    artifact_id = str(artifact["id"])
    return any(
        str(job.get("artifact_id")) == artifact_id
        and job.get("status") == JobStatus.CANCELLED.value
        and job.get("last_error_code") == "plugin_unlisted"
        for job in repository.jobs.values()
    ) or any(
        str(run.get("artifact_id")) == artifact_id
        and run.get("status") == ReviewRunStatus.CANCELLED.value
        and run.get("error_code") == "plugin_unlisted"
        for run in repository.runs.values()
    )


def _same_relist_source(existing: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    if not _has_review_package_version(payload):
        return False
    if not _has_plugin_unlisted_closeout(existing):
        return False
    source_type = str(existing.get("source_type") or "")
    if source_type != str(payload.get("source_type") or ""):
        return False
    existing_repo = str(existing.get("source_repo") or "")
    payload_repo = str(payload.get("source_repo") or "")
    if existing_repo == payload_repo:
        return True
    if source_type not in {"github", "git"} or not existing_repo or not payload_repo:
        return False
    try:
        return normalize_supported_git_repo(existing_repo) == normalize_supported_git_repo(
            payload_repo
        )
    except PrecheckError:
        return False


def _record(row: asyncpg.Record | Mapping[str, Any] | None) -> dict[str, Any]:
    if row is None:
        raise RuntimeError("expected a PostgreSQL row")
    if isinstance(row, asyncpg.Record):
        return {str(key): _serialize(row[key]) for key in row.keys()}
    return {str(key): _serialize(value) for key, value in row.items()}


def _mapping_or_empty(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _serialize(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, list):
        return [_serialize(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _serialize(item) for key, item in value.items()}
    if isinstance(value, Decimal):
        return float(value)
    return value


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _parse_time(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _as_datetime(value: Any) -> datetime | None:
    """把可选的 ISO 字符串/时间戳归一化为 datetime，供 asyncpg 时间参数使用。"""
    if value in {None, ""}:
        return None
    return _parse_time(value)


def _reviewer_name(reviewer: Mapping[str, Any] | None) -> str:
    value = reviewer or {}
    return str(
        value.get("github_name")
        or value.get("github_login")
        or value.get("internal_username")
        or ""
    )


def _resolved_policy_snapshot(current: Any, requested: Any) -> str | None:
    current_id = str(current or "") or None
    requested_id = str(requested or "") or None
    if requested_id is not None and requested_id != current_id:
        raise ValueError(ArtifactErrorCode.ARTIFACT_POLICY_SNAPSHOT_CONFLICT.value)
    return current_id


def _same_decision_request(
    existing: Mapping[str, Any],
    *,
    artifact_id: str,
    action: str,
    target_status: str,
    reason: str,
    reviewer: Mapping[str, Any] | None,
) -> bool:
    return (
        str(existing.get("artifact_id") or "") == artifact_id
        and str(existing.get("action") or "") == action
        and str(existing.get("to_status") or "") == target_status
        and str(existing.get("reason") or "") == reason
        and (str(existing.get("reviewer_user_id") or "") or None)
        == (str((reviewer or {}).get("id") or "") or None)
    )


def _same_revoke_request(
    existing: Mapping[str, Any],
    *,
    artifact_id: str,
    reason: str,
    reviewer: Mapping[str, Any],
    source: str,
    input_fingerprints: Sequence[str],
    metadata: Mapping[str, Any],
) -> bool:
    return (
        str(existing.get("artifact_id") or "") == artifact_id
        and str(existing.get("action") or "") == "revoke"
        and str(existing.get("to_status") or "") == PublicationStatus.REVOKING.value
        and str(existing.get("reason") or "") == reason
        and (str(existing.get("reviewer_user_id") or "") or None)
        == (str(reviewer.get("id") or "") or None)
        and str(existing.get("source") or "") == source
        and list(existing.get("input_fingerprints") or []) == list(input_fingerprints)
        and dict(existing.get("metadata") or {}) == dict(metadata)
    )


def _same_finding_link_request(existing: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    return (
        str(existing.get("finding_id") or "") == str(payload.get("finding_id") or "")
        and str(existing.get("artifact_id") or "")
        == str(payload.get("candidate_artifact_id") or "")
        and str(existing.get("to_status") or "") == str(payload.get("status") or "")
        and (str(existing.get("actor_user_id") or "") or None)
        == (str(payload.get("actor_user_id") or "") or None)
        and str(existing.get("actor_source") or "") == str(payload.get("actor_source") or "user")
        and str(existing.get("reason") or "") == str(payload.get("reason") or "")
        and dict(existing.get("metadata") or {}) == dict(payload.get("metadata") or {})
    )


def _same_finding_snapshot(existing: Mapping[str, Any], value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    correlation = value.get("correlation")
    if correlation is None:
        correlation = {}
    elif not isinstance(correlation, Mapping):
        return False
    return (
        str(existing.get("fingerprint") or "") == str(value.get("fingerprint") or "")
        and str(existing.get("run_id") or "") == str(value.get("run_id") or "")
        and str(existing.get("rule_id") or "") == str(value.get("rule_id") or "")
        and str(existing.get("source") or "") == str(value.get("source") or "")
        and bool(existing.get("deterministic")) is bool(value.get("deterministic"))
        and str(existing.get("severity") or "") == str(value.get("severity") or "")
        and str(existing.get("status") or "") == str(value.get("status") or "")
        and str(existing.get("file_path") or "") == str(value.get("file_path") or "")
        and (str(existing.get("file_sha256") or "") or None)
        == (str(value.get("file_sha256") or "") or None)
        and dict(existing.get("correlation") or {}) == dict(correlation)
    )


def _same_outbox_request(existing: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    return (
        str(existing.get("event_type") or "") == str(payload.get("event_type") or "")
        and str(existing.get("aggregate_type") or "") == str(payload.get("aggregate_type") or "")
        and str(existing.get("aggregate_id") or "") == str(payload.get("aggregate_id") or "")
        and (str(existing.get("recipient_user_id") or "") or None)
        == (str(payload.get("recipient_user_id") or "") or None)
        and dict(existing.get("payload") or {}) == dict(payload.get("payload") or {})
        and str(existing.get("dedupe_key") or "") == str(payload.get("dedupe_key") or "")
    )


async def _pg_close_external_review_for_decision(
    connection: ConnectionLike,
    *,
    artifact_id: str,
    terminal_status: str,
    terminal_reason: str,
    cancel_running_control_jobs: bool,
) -> None:
    await connection.execute(
        """
        UPDATE external_review_requests
           SET request_state = 'terminal',
               phase = 'cancelled',
               terminal_status = $2,
               terminal_reason = $3,
               finished_at = now(),
               next_reconcile_at = NULL,
               updated_at = now()
         WHERE artifact_id = $1
           AND request_state = 'active'
        """,
        artifact_id,
        terminal_status,
        terminal_reason,
    )
    if cancel_running_control_jobs:
        await connection.execute(
            """
            UPDATE artifact_jobs
               SET status = 'cancelled',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   completed_at = now(),
                   updated_at = now()
             WHERE artifact_id = $1
               AND type = ANY($2::text[])
               AND status IN ('queued', 'running')
               AND stage_name IS DISTINCT FROM 'runtime:shadow'
            """,
            artifact_id,
            list(REVIEW_JOB_TYPES),
        )
    else:
        await connection.execute(
            """
            UPDATE artifact_jobs
               SET status = 'cancelled',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   completed_at = now(),
                   updated_at = now()
             WHERE artifact_id = $1
               AND type = ANY($2::text[])
               AND stage_name IS DISTINCT FROM 'runtime:shadow'
               AND (
                   status = 'queued'
                   OR (
                       status = 'running'
                       AND type NOT IN ('precheck', 'route_review')
                   )
               )
            """,
            artifact_id,
            list(REVIEW_JOB_TYPES),
        )


def _is_valid_auto_approve_run(
    run: Mapping[str, Any],
    *,
    optional_ocr_allowed: bool,
) -> bool:
    status = str(run.get("status") or "")
    if status == "succeeded":
        return True
    if not optional_ocr_allowed:
        return False
    coverage = _mapping_or_empty(run.get("coverage"))
    return (
        str(run.get("type") or "") == "ocr_deep_review"
        and status == "cancelled"
        and str(coverage.get("outcome") or "") == "skipped"
    )


def _finding_source_for_run(run_type: str) -> str:
    if run_type in {"precheck", "archive_verify"}:
        return "precheck"
    if run_type in {"runtime", "egress_observation"}:
        return "runtime"
    if run_type in {"triage_small_llm", "ocr_deep_review"} or run_type.startswith("llm_"):
        return "llm"
    if run_type in {"clamav", "yara", "dependency"}:
        return run_type
    return "static"
