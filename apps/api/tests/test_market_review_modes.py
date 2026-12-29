from __future__ import annotations

import pytest

from app.config import load_settings, resolve_market_review_settings
from app.main import resolve_market_review_config

pytestmark = pytest.mark.unit


def test_explicit_review_modes_control_compatibility_projection() -> None:
    off = load_settings({"MARKET_REVIEW_MODE": "off"})
    manual = load_settings({"MARKET_REVIEW_MODE": "manual"})
    external = load_settings(
        {
            "MARKET_REVIEW_MODE": "external",
            "MARKET_REVIEW_AUTO_APPROVE_ENABLED": "true",
        }
    )

    assert (off.market_review_mode, off.market_review_mode_explicit) == ("off", True)
    assert off.plugin_auto_approve_enabled is True
    assert (manual.market_review_mode, manual.market_review_mode_explicit) == ("manual", True)
    assert manual.plugin_auto_approve_enabled is False
    assert external.market_review_mode == "external"
    assert external.artifacts.review.auto_approve_enabled is True


def test_legacy_auto_approve_does_not_expand_to_zip_or_cdn() -> None:
    settings = load_settings(
        {
            "ARTIFACTS_ENABLED": "true",
            "PLUGIN_AUTO_APPROVE_ENABLED": "true",
        }
    )

    assert settings.market_review_mode == "external"
    assert settings.market_review_mode_explicit is False
    assert settings.plugin_auto_approve_enabled is True
    resolved = resolve_market_review_settings(
        settings,
        {"PLUGIN_AUTO_APPROVE_ENABLED": "true"},
    )
    assert (resolved.mode, resolved.explicit) == ("external", False)


def test_runtime_explicit_mode_wins_over_legacy_auto_approve() -> None:
    settings = load_settings({"PLUGIN_AUTO_APPROVE_ENABLED": "true"})

    assert resolve_market_review_config(
        settings,
        {
            "MARKET_REVIEW_MODE": "manual",
            "PLUGIN_AUTO_APPROVE_ENABLED": "true",
        },
    ) == ("manual", False, False)
    assert settings.with_updates(market_review_mode="off").plugin_auto_approve_enabled is True
