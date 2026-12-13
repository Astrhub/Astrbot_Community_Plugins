"""Composite default ranking and privacy-preserving page-view helpers."""

from __future__ import annotations

import hashlib
import hmac
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from ipaddress import ip_address
from typing import Any

from fastapi import Request

RANKING_WINDOW_DAYS = 30
VIEW_VISITOR_RETENTION_DAYS = 35
VIEW_RATE_LIMIT_RPM = 60

_BOT_USER_AGENT_RE = re.compile(
    r"(?i)(?:"
    r"bot|spider|crawl|slurp|bingpreview|facebookexternalhit|telegrambot|"
    r"discordbot|whatsapp|twitterbot|linkedinbot|slackbot|headlesschrome|"
    r"lighthouse|pagespeed|curl/|wget/|python-requests|python-httpx|"
    r"httpx/|aiohttp|go-http-client|scrapy|feedfetcher|preview"
    r")"
)


@dataclass(frozen=True)
class PluginRankingSignals:
    """Rolling-window engagement signals used for internal default ranking."""

    recent_likes: int = 0
    recent_comments: int = 0
    recent_views: int = 0


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _parse_utc_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value or "").strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _resolve_timestamp(*candidates: Any) -> datetime | None:
    for value in candidates:
        parsed = _parse_utc_datetime(value)
        if parsed is not None:
            return parsed
    return None


def _age_days(now: datetime, timestamp: datetime) -> float:
    delta_seconds = (now - timestamp).total_seconds()
    return max(0.0, delta_seconds / 86400.0)


def _metadata_quality_score(plugin: Mapping[str, Any]) -> float:
    score = 0.0
    if str(plugin.get("logo") or "").strip():
        score += 0.20
    if str(plugin.get("readme_url") or "").strip():
        score += 0.20
    summary = str(plugin.get("short_desc") or plugin.get("desc") or "").strip()
    if len(summary) >= 12:
        score += 0.15
    raw_tags = plugin.get("tags")
    if isinstance(raw_tags, list) and any(str(tag).strip() for tag in raw_tags):
        score += 0.15
    category = str(plugin.get("category") or "").strip().lower()
    if category and category != "other":
        score += 0.10
    return score


def coerce_ranking_signals(raw: Any) -> PluginRankingSignals:
    if isinstance(raw, PluginRankingSignals):
        return raw
    if isinstance(raw, Mapping):
        return PluginRankingSignals(
            recent_likes=max(0, _safe_int(raw.get("recent_likes"))),
            recent_comments=max(0, _safe_int(raw.get("recent_comments"))),
            recent_views=max(0, _safe_int(raw.get("recent_views"))),
        )
    return PluginRankingSignals()


def compute_plugin_ranking_score(
    plugin: Mapping[str, Any],
    signals: PluginRankingSignals | Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> float:
    """Compute the internal composite ranking score for a public plugin.

    Combines log-scaled popularity (stars, likes, capped comments, and a lightly
    capped CDN download bonus), 30-day community trend (recent likes, comments,
    and deduplicated detail views), version maintenance recency, new-listing
    exposure, and metadata completeness. Never reads ``updated_at`` so background
    syncs and unrelated row writes cannot disturb list ordering.
    """
    current_time = now or datetime.now(UTC)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=UTC)
    sig = coerce_ranking_signals(signals)

    stars = max(0, _safe_int(plugin.get("stars")))
    likes = max(0, _safe_int(plugin.get("likes")))
    comments = min(max(0, _safe_int(plugin.get("comments_count"))), 50)
    downloads = max(0, _safe_int(plugin.get("download_count")))

    popularity = (
        1.0 * math.log1p(stars)
        + 1.4 * math.log1p(likes)
        + 0.35 * math.log1p(comments)
        + min(0.60, 0.12 * math.log1p(downloads))
    )

    recent_likes = max(0, sig.recent_likes)
    recent_comments = min(max(0, sig.recent_comments), 30)
    recent_views = max(0, sig.recent_views)
    trend = (
        1.1 * math.log1p(recent_likes)
        + 0.30 * math.log1p(recent_comments)
        + min(1.80, 0.35 * math.log1p(recent_views))
    )

    version_ts = _resolve_timestamp(
        plugin.get("version_updated_at"),
        plugin.get("listed_at"),
        plugin.get("created_at"),
    )
    maintenance = (
        1.8 * math.exp(-_age_days(current_time, version_ts) / 90.0)
        if version_ts is not None
        else 0.0
    )

    listed_ts = _resolve_timestamp(plugin.get("listed_at"), plugin.get("created_at"))
    new_boost = (
        1.2 * math.exp(-_age_days(current_time, listed_ts) / 10.0) if listed_ts is not None else 0.0
    )

    quality = _metadata_quality_score(plugin)
    return popularity + trend + maintenance + new_boost + quality


def compute_plugin_ranking_scores(
    plugins: Iterable[Mapping[str, Any]],
    signals_by_id: Mapping[str, PluginRankingSignals | Mapping[str, Any]] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, float]:
    current_time = now or datetime.now(UTC)
    lookup = signals_by_id or {}
    scores: dict[str, float] = {}
    for plugin in plugins:
        plugin_id = str(plugin.get("id") or plugin.get("name") or "").strip()
        if not plugin_id:
            continue
        scores[plugin_id] = compute_plugin_ranking_score(
            plugin,
            lookup.get(plugin_id),
            now=current_time,
        )
    return scores


def ranking_search_multiplier(ranking_score: float) -> float:
    """Return a gentle multiplicative boost for BM25 search scores."""
    return 1.0 + 0.06 * math.log1p(max(0.0, float(ranking_score)))


def sort_plugins_by_default_ranking(
    plugins: Iterable[dict[str, Any]],
    signals_by_id: Mapping[str, PluginRankingSignals | Mapping[str, Any]] | None = None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Sort plugins descending by composite score with deterministic tie-breakers."""
    current_time = now or datetime.now(UTC)
    lookup = signals_by_id or {}

    def _sort_key(plugin: Mapping[str, Any]) -> tuple[float, float, str]:
        plugin_id = str(plugin.get("id") or plugin.get("name") or "").strip()
        score = round(
            compute_plugin_ranking_score(plugin, lookup.get(plugin_id), now=current_time),
            6,
        )
        version_ts = _resolve_timestamp(
            plugin.get("version_updated_at"),
            plugin.get("listed_at"),
            plugin.get("created_at"),
        )
        epoch = version_ts.timestamp() if version_ts is not None else 0.0
        return (-score, -epoch, plugin_id)

    return sorted(plugins, key=_sort_key)


def extract_client_ip(request: Request) -> str:
    client_ip = request.client.host if request.client and request.client.host else "unknown"
    if client_ip in {"127.0.0.1", "::1"}:
        forwarded = request.headers.get("x-forwarded-for", "")
        candidate = (
            forwarded.rsplit(",", 1)[-1].strip()
            if forwarded
            else request.headers.get("x-real-ip", "").strip()
        )
        try:
            return str(ip_address(candidate))
        except ValueError:
            return client_ip
    return client_ip


def is_automated_view_request(request: Request) -> bool:
    """Filter crawlers, link-previewers, CLI scripts, and cross-site beacons."""
    sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    if sec_fetch_site == "cross-site":
        return True
    user_agent = request.headers.get("user-agent", "").strip()
    if not user_agent:
        return True
    return bool(_BOT_USER_AGENT_RE.search(user_agent))


def build_plugin_view_visitor_hash(
    request: Request,
    *,
    view_date: date,
    user_id: str | None = None,
    salt: str = "",
) -> str:
    """Build a daily-rotating anonymous fingerprint for per-day unique view deduplication."""
    key = f"{salt or 'astrbot-market-plugin-view'}:{view_date.isoformat()}".encode()
    if user_id:
        payload = f"u:{user_id}".encode()
    else:
        client_ip = extract_client_ip(request)
        user_agent = request.headers.get("user-agent", "").strip()[:200]
        payload = f"a:{client_ip}\0{user_agent}".encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()
