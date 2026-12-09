"""Accept a fixed package observation and link the already queued review in the same transaction."""

from collections.abc import Mapping

import asyncpg

from ..cdn import cdn_error
from ..store import is_stale_observation


def _conflict():
    return cdn_error("rereview_observation_changed", "仓库版本或审查目标已有更新，请刷新后重新拉取")


async def accept_observation(
    db: asyncpg.Connection,
    target: Mapping,
    reservation: Mapping,
    candidate: Mapping,
    candidate_id: str,
    generation: int,
) -> None:
    plugin_id = target["plugin_id"]
    observed = candidate["version"]
    normalized = candidate["normalized_version"]
    started = reservation["started_at"]
    patch = {"version": observed, "github_sync_fetched_at": started.isoformat()}
    if (
        target["repo_version"] != reservation["listing_version"]
        or target["version_updated_at"] != reservation["listing_version_updated_at"]
        or target["cdn"].get("github_sync_fetched_at") != reservation["listing_fetched_at"]
        or is_stale_observation(target["cdn"], patch, "github_sync_fetched_at")
    ):
        raise _conflict()

    snapshot = candidate["submitted_by_snapshot"]["review_snapshot"]
    linked = await db.fetchval(
        """INSERT INTO plugin_cdn_review_requests AS r
                 (plugin_id,generation,requested_version,observed_version,observed_at,source_target,artifact_id,state)
           VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7,'submitted')
           ON CONFLICT (plugin_id,generation,requested_version) DO UPDATE SET
                 observed_version=EXCLUDED.observed_version, observed_at=EXCLUDED.observed_at,
                 source_target=EXCLUDED.source_target, artifact_id=EXCLUDED.artifact_id,
                 state='submitted', lease_id='', lease_until=NULL, last_error_code='', available_at=now()
           WHERE r.observed_at <= EXCLUDED.observed_at
             AND (r.artifact_id IS NULL OR r.artifact_id IN ($7,$8)) RETURNING true""",
        plugin_id,
        generation,
        normalized,
        observed,
        started,
        snapshot["source_target"],
        candidate_id,
        target["id"],
    )
    if not linked:
        raise _conflict()
    if target["id"] != candidate_id:
        await db.execute(
            """UPDATE plugin_cdn_review_requests SET state='blocked', lease_id='', lease_until=NULL,
                      last_error_code='author_rereview_superseded'
                WHERE plugin_id=$1 AND generation=$2 AND requested_version<>$3 AND artifact_id=$4""",
            plugin_id,
            generation,
            normalized,
            target["id"],
        )

    await db.execute(
        """UPDATE market_plugins SET version_updated_at=CASE WHEN repo_version<>$2 THEN now()
                    ELSE version_updated_at END, repo_version=$2,
                  metadata=(metadata - 'repo_version') || $3::jsonb, updated_at=now() WHERE id=$1""",
        plugin_id,
        observed,
        patch,
    )
    await db.execute(
        """UPDATE plugin_cdn_subscriptions SET requested_version=$2, artifact_id=$3, state='submitted',
                  lease_id='', lease_until=NULL, last_error_code='', available_at=now(), updated_at=now()
            WHERE plugin_id=$1 AND generation=$4""",
        plugin_id,
        normalized,
        candidate_id,
        generation,
    )
