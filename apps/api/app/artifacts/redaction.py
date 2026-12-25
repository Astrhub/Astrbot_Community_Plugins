from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

MAX_REDACTED_TEXT_BYTES = 128 * 1024

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u2060\ufeff]")
_SECRET_PATTERNS = (
    re.compile(
        r"-----BEGIN(?: [A-Z]+)? PRIVATE KEY-----.*?"
        r"-----END(?: [A-Z]+)? PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{24,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"),
    re.compile(r"https://(?:canary\.)?discord(?:app)?\.com/api/webhooks/[^\s]+", re.IGNORECASE),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]{8,}", re.IGNORECASE),
    re.compile(r"([a-z][a-z0-9+.-]*://)[^/@\s:]+:[^/@\s]+@", re.IGNORECASE),
    re.compile(
        r"([?&](?:access_token|api[_-]?key|key|password|secret|signature|token)=)"
        r"[^&#\s]+",
        re.IGNORECASE,
    ),
    re.compile(
        r"(['\"]?\b(?:accountkey|api[_-]?key|access[_-]?token|client[_-]?secret|password|"
        r"private[_-]?token|secret|token)['\"]?\s*[:=]\s*\")"
        r"(?:\\.|[^\"\\\r\n])*"
        r"(?=\")",
        re.IGNORECASE,
    ),
    re.compile(
        r"(['\"]?\b(?:accountkey|api[_-]?key|access[_-]?token|client[_-]?secret|password|"
        r"private[_-]?token|secret|token)['\"]?\s*[:=]\s*')"
        r"(?:\\.|[^'\\\r\n])*"
        r"(?=')",
        re.IGNORECASE,
    ),
    re.compile(
        r'"(?:file://[^\r\n"]*'
        r"|(?:/(?:tmp|srv|workspace|etc|root|opt|var|home|usr|proc|run|app)/|[A-Za-z]:[\\/])"
        r'[^\r\n"]*)"',
        re.IGNORECASE,
    ),
    re.compile(
        r"'(?:file://[^\r\n']*"
        r"|(?:/(?:tmp|srv|workspace|etc|root|opt|var|home|usr|proc|run|app)/|[A-Za-z]:[\\/])"
        r"[^\r\n']*)'",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![A-Za-z0-9_])file://[^\s\"'`<>]*[^\s,;\"'`<>]",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![A-Za-z0-9_./])(?:"
        r"/(?:tmp|srv|workspace|etc|root|opt|var|home|usr|proc|run|app)/[^\s,;\"'`]+"
        r"|[A-Za-z]:\\(?:[^\r\n\\/:;,\"'`<>]+\\)*[^\s\\/,:;\"'`<>]*"
        r"|[A-Za-z]:/(?:[^\r\n\\/:;,\"'`<>]+/)*[^\s\\/,:;\"'`<>]*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(accountkey|api[_-]?key|access[_-]?token|client[_-]?secret|password|"
        r"private[_-]?token|secret|token)"
        r"(\s*[:=]\s*)[^\s,;\"'}]+",
        re.IGNORECASE,
    ),
)


def redact_llm_text(value: str, *, maximum: int) -> str:
    normalized = _CONTROL.sub(" ", str(value).replace("\x00", " "))
    normalized = _redact_secrets(normalized)
    normalized = " ".join(normalized.split())
    return normalized[:maximum]


def redact_llm_source(value: str, *, maximum: int) -> str:
    normalized = str(value).replace("\x00", " ")
    normalized = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", normalized)
    return _redact_secrets(normalized)[:maximum]


def redact_private_payload(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key)[:128]: redact_private_payload(item) for key, item in list(value.items())[:300]
        }
    if isinstance(value, (list, tuple)):
        return [redact_private_payload(item) for item in value[:300]]
    if isinstance(value, str):
        return redact_llm_text(value, maximum=MAX_REDACTED_TEXT_BYTES)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_llm_text(str(value), maximum=1000)


def _redact_secrets(value: str) -> str:
    normalized = value
    for pattern in _SECRET_PATTERNS:

        def replace(match: re.Match[str]) -> str:
            prefix = "".join(group or "" for group in match.groups())
            replacement = f"{prefix}[REDACTED]"
            missing_newlines = match.group(0).count("\n") - prefix.count("\n")
            return replacement + ("\n" * max(0, missing_newlines))

        normalized = pattern.sub(replace, normalized)
    return normalized


__all__ = [
    "MAX_REDACTED_TEXT_BYTES",
    "redact_llm_source",
    "redact_llm_text",
    "redact_private_payload",
]
