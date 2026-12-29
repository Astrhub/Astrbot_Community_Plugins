import pytest

from app.store import is_stale_observation

pytestmark = pytest.mark.unit


def test_is_stale_observation_compares_instants_not_strings() -> None:
    current = {"observed_at": "2026-12-04T12:00:00.000001Z"}
    assert is_stale_observation(current, {"observed_at": "2026-12-04T12:00:00Z"}, "observed_at")
    assert not is_stale_observation(
        current, {"observed_at": "2026-12-04T12:00:00.000002Z"}, "observed_at"
    )


def test_is_stale_observation_allows_unversioned_writes() -> None:
    current = {"observed_at": "2026-12-04T12:00:00Z"}
    assert not is_stale_observation(current, {}, "observed_at")
    assert not is_stale_observation(current, {"observed_at": ""}, "observed_at")
    assert not is_stale_observation({}, {"observed_at": "2026-12-04T11:00:00Z"}, "observed_at")
