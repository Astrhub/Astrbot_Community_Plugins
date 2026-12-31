"""Concurrency-safe cleanup for failed quarantine writes with zero active references."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime

from .repository import ArtifactRepository, PgArtifactRepository
from .storage import ArtifactStorage

LOGGER = logging.getLogger(__name__)


def quarantine_lock_id(quarantine_key: str) -> int:
    """Return a deterministic signed 64-bit PostgreSQL advisory lock key for a quarantine object."""
    digest = hashlib.sha256(f"quarantine_object:{quarantine_key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def cleanup_failed_quarantine_object(
    *,
    repository: ArtifactRepository | None,
    storage: ArtifactStorage | None,
    quarantine_key: str,
    expected_sha256: str = "",
    exclude_artifact_id: str = "",
    exclude_rereview_request_id: str = "",
    grace_until: datetime | str | None = None,
) -> bool:
    """Delete a failed quarantine write only after verifying zero references under lock."""
    key = str(quarantine_key or "").strip()
    sha = str(expected_sha256 or "").strip().lower()
    excl_artifact = str(exclude_artifact_id or "").strip()
    excl_rereview = str(exclude_rereview_request_id or "").strip()
    if not key or storage is None or repository is None:
        LOGGER.warning(
            "quarantine_cleanup_skipped reason=invalid_arguments quarantine_key=%s",
            key,
        )
        return False

    if not isinstance(repository, PgArtifactRepository):
        LOGGER.warning(
            "quarantine_cleanup_skipped reason=non_pg_repository quarantine_key=%s repo_type=%s",
            key,
            type(repository).__name__,
        )
        return False

    try:
        pool = repository._pool()
    except Exception as exc:
        LOGGER.warning(
            "quarantine_cleanup_skipped reason=pg_pool_error quarantine_key=%s error_type=%s",
            key,
            type(exc).__name__,
        )
        return False
    if pool is None:
        LOGGER.warning(
            "quarantine_cleanup_skipped reason=pg_pool_unavailable quarantine_key=%s",
            key,
        )
        return False

    try:
        async with pool.acquire() as db, db.transaction():
            await db.execute(
                "SELECT pg_advisory_xact_lock($1::bigint)",
                quarantine_lock_id(key),
            )
            artifact_ref = await db.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1
                      FROM plugin_artifacts
                     WHERE (quarantine_key = $1 AND ($2 = '' OR id <> $2))
                        OR ($2 <> '' AND archive_root_id = $2)
                )
                """,
                key,
                excl_artifact,
            )
            if artifact_ref:
                LOGGER.warning(
                    "quarantine_cleanup_skipped reason=referenced_by_plugin_artifacts "
                    "quarantine_key=%s exclude_artifact_id=%s",
                    key,
                    excl_artifact,
                )
                return False

            rereview_ref = await db.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1
                      FROM author_rereview_requests
                     WHERE ($3 = '' OR id <> $3)
                       AND (
                           (state = 'fetching' AND EXISTS (
                               SELECT 1 FROM plugin_artifacts a
                                WHERE a.id = author_rereview_requests.target_id
                                  AND a.quarantine_key = $1
                           ))
                           OR strpos(result::text, $1) > 0
                           OR (
                               state = 'completed'
                               AND $2 <> ''
                               AND (
                                   strpos(result::text, $2) > 0
                                   OR request_sha256 = $2
                               )
                           )
                       )
                )
                """,
                key,
                sha,
                excl_rereview,
            )
            if rereview_ref:
                LOGGER.warning(
                    "quarantine_cleanup_skipped reason=referenced_by_author_rereview "
                    "quarantine_key=%s exclude_rereview_request_id=%s",
                    key,
                    excl_rereview,
                )
                return False

            has_migrations = await db.fetchval(
                """
                SELECT to_regclass('market_storage_migrations') IS NOT NULL
                   AND to_regclass('market_storage_migration_items') IS NOT NULL
                """
            )
            if has_migrations:
                migration_ref = await db.fetchval(
                    """
                    SELECT EXISTS(
                        SELECT 1
                          FROM market_storage_migrations
                         WHERE (
                               purpose = 'artifact-quarantine'
                               AND status NOT IN ('completed', 'cancelled')
                           )
                            OR (
                               status NOT IN ('completed', 'cancelled')
                               AND strpos(unknown_objects::text, $1) > 0
                           )
                    )
                    OR EXISTS(
                        SELECT 1
                          FROM market_storage_migration_items i
                          JOIN market_storage_migrations m ON m.id = i.migration_id
                         WHERE (i.source_key = $1 OR i.target_key = $1)
                           AND (
                               i.status IN ('pending', 'running', 'failed')
                               OR m.status NOT IN ('completed', 'cancelled')
                           )
                    )
                    """,
                    key,
                )
                if migration_ref:
                    LOGGER.warning(
                        "quarantine_cleanup_skipped reason=referenced_by_storage_migration "
                        "quarantine_key=%s",
                        key,
                    )
                    return False

            has_ext_review = await db.fetchval(
                "SELECT to_regclass('external_review_requests') IS NOT NULL"
            )
            if not has_ext_review:
                LOGGER.warning(
                    "quarantine_cleanup_skipped reason=external_review_table_missing "
                    "quarantine_key=%s",
                    key,
                )
                return False

            ext_ref = await db.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1
                      FROM external_review_requests
                     WHERE request_state = 'active'
                       AND (
                           strpos(source_snapshot::text, $1) > 0
                           OR ($2 <> '' AND strpos(source_snapshot::text, $2) > 0)
                       )
                )
                """,
                key,
                sha,
            )
            if ext_ref:
                LOGGER.warning(
                    "quarantine_cleanup_skipped reason=referenced_by_external_review "
                    "quarantine_key=%s",
                    key,
                )
                return False

            try:
                await storage.delete_quarantine(key)
            except Exception as exc:
                if getattr(exc, "code", "") == "object_missing":
                    deadline = grace_until
                    if deadline is not None:
                        if isinstance(deadline, str):
                            deadline = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
                        if deadline.tzinfo is None:
                            deadline = deadline.replace(tzinfo=UTC)
                        if datetime.now(UTC) < deadline:
                            LOGGER.warning(
                                "quarantine_cleanup_deferred reason=missing_during_grace "
                                "quarantine_key=%s",
                                key,
                            )
                            return False
                    return True
                LOGGER.warning(
                    "quarantine_cleanup_failed reason=storage_delete_failed quarantine_key=%s "
                    "error_type=%s",
                    key,
                    type(exc).__name__,
                )
                return False
    except Exception as exc:
        LOGGER.warning(
            "quarantine_cleanup_skipped reason=reference_check_failed quarantine_key=%s "
            "error_type=%s",
            key,
            type(exc).__name__,
        )
        return False
    return True


__all__ = ["cleanup_failed_quarantine_object", "quarantine_lock_id"]
