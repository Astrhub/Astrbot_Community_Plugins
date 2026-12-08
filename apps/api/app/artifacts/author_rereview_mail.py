"""Order unsent candidate-status mail against the owner's review replacement."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

QUIET_REVIEW_EVENTS = frozenset(
    {
        "artifact_author_rereview",
        "artifact_submitted",
        "artifact_precheck_failed",
        "artifact_pending_review",
        "artifact_changes_requested",
        "artifact_rejected",
        "artifact_processing_failed",
        "artifact_malware_critical",
        "artifact_malware_degraded",
        "artifact_runtime_failed",
        "artifact_dependency_failed",
        "artifact_review_tool_degraded",
    }
)


async def suppress_review_email(db: Any, artifact_ids: set[str]) -> None:
    for artifact_id in sorted(artifact_ids):
        await db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"review_mail:{artifact_id}"
        )
    await db.execute(
        "UPDATE plugin_artifacts SET quiet_review_email=true WHERE id=ANY($1::text[])",
        list(artifact_ids),
    )


@asynccontextmanager
async def review_email_delivery(store: Any, artifact_id: str, event: str) -> AsyncIterator[bool]:
    if event not in QUIET_REVIEW_EVENTS or not artifact_id or not hasattr(store, "_pool"):
        yield True
        return
    async with store._pool().acquire() as db, db.transaction():
        await db.execute(
            "SELECT pg_advisory_xact_lock_shared(hashtextextended($1,0))",
            f"review_mail:{artifact_id}",
        )
        quiet = await db.fetchval(
            "SELECT quiet_review_email FROM plugin_artifacts WHERE id=$1", artifact_id
        )
        yield not quiet
