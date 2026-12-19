"""Review maintenance switch shared by the HTTP intake routes and background review claiming."""

from __future__ import annotations

from typing import Any

MAINTENANCE_CODE = "artifact_review_maintenance"
RETRY_AFTER_SECONDS = 300
MAINTENANCE_MESSAGE = "审查服务维护中，暂不接受新的审查请求"


def review_maintenance_enabled(runtime: Any) -> bool:
    """Read ARTIFACT_REVIEW_MAINTENANCE from the artifact runtime's settings.

    Runtimes built without settings, such as test doubles, report maintenance as off.
    """

    config = getattr(runtime, "config", None)
    return bool(getattr(config, "review_maintenance", False))
