"""Map same-origin market URLs to module labels for notifications and email."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

Presentation = Literal["button", "text"]

_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_DANGLING_LABEL = re.compile(
    r"(?m)^(?:查看详情|工作台|我的插件|插件详情|插件审查工作台|审查策略|账号设置|协同管理)[：:]\s*$"
)
_TRAILING_URL_PUNCTUATION = ").,;]。、，）】》"


@dataclass(frozen=True, slots=True)
class SiteAction:
    path: str
    url: str
    label: str
    presentation: Presentation


def site_origin(web_url: str) -> str:
    return str(web_url or "").strip().rstrip("/")


def strip_trailing_url_punctuation(value: str) -> str:
    return str(value or "").strip().rstrip(_TRAILING_URL_PUNCTUATION)


def join_site_url(web_url: str, path: str) -> str:
    origin = site_origin(web_url)
    normalized = path if path.startswith("/") else f"/{path}"
    if not origin:
        return normalized
    return urljoin(f"{origin}/", normalized.lstrip("/"))


def describe_site_path(path_and_query: str) -> tuple[str, Presentation] | None:
    parsed = urlparse(path_and_query)
    pathname = parsed.path or "/"
    if pathname != "/" and pathname.endswith("/"):
        pathname = pathname.rstrip("/")
    query = parse_qs(parsed.query, keep_blank_values=False)
    if pathname == "/plugin-workbench":
        if query.get("view") == ["policy"]:
            return ("审查策略", "button")
        return ("插件审查工作台", "button")
    parts = pathname.split("/")
    if len(parts) == 4 and parts[1] == "plugin" and parts[2] and parts[3]:
        return ("插件详情", "button")
    if len(parts) == 3 and parts[1] == "author" and parts[2]:
        return ("我的插件", "button")
    if pathname == "/settings/personal":
        if query.get("section") == ["collaboration"]:
            return ("协同管理", "button")
        return ("账号设置", "text")
    return None


def canonical_action_path(path_and_query: str) -> str:
    parsed = urlparse(path_and_query)
    pathname = parsed.path or "/"
    if pathname != "/" and pathname.endswith("/"):
        pathname = pathname.rstrip("/")
    query = parse_qs(parsed.query, keep_blank_values=False)
    kept: list[tuple[str, str]] = []
    if pathname == "/plugin-workbench":
        if query.get("view"):
            kept.append(("view", query["view"][0]))
        if query.get("artifact"):
            kept.append(("artifact", query["artifact"][0]))
    elif pathname == "/settings/personal" and query.get("section") == ["collaboration"]:
        kept.append(("section", "collaboration"))
    query_string = urlencode(kept)
    return pathname + (f"?{query_string}" if query_string else "")


def site_action(web_url: str, path: str) -> SiteAction | None:
    normalized = str(path or "").strip()
    if not normalized:
        return None
    try:
        parsed = urlparse(normalized)
    except ValueError:
        return None
    if parsed.scheme and parsed.netloc:
        relative = canonical_action_path(normalized)
    else:
        relative = canonical_action_path(
            normalized if normalized.startswith("/") else f"/{normalized}"
        )
    described = describe_site_path(relative)
    if described is None:
        return None
    label, presentation = described
    return SiteAction(
        path=relative,
        url=join_site_url(web_url, relative),
        label=label,
        presentation=presentation,
    )


def ascii_url_head(raw_url: str) -> str:
    """Return the ASCII prefix of a raw URL match, stopping at the first non-ASCII character."""
    for index, character in enumerate(str(raw_url or "")):
        if character > "\x7f":
            return str(raw_url)[:index]
    return str(raw_url or "")


def parse_site_url(web_url: str, raw_url: str) -> SiteAction | None:
    origin = site_origin(web_url)
    candidate = strip_trailing_url_punctuation(ascii_url_head(raw_url))
    if not origin or not candidate:
        return None
    try:
        parsed = urlparse(candidate)
        origin_parsed = urlparse(origin)
    except ValueError:
        return None
    if parsed.scheme.lower() != origin_parsed.scheme.lower():
        return None
    if parsed.netloc.lower() != origin_parsed.netloc.lower():
        return None
    return site_action(web_url, candidate)


def extract_site_actions(text: str, web_url: str) -> tuple[str, list[SiteAction]]:
    origin = site_origin(web_url)
    if not origin:
        return str(text or ""), []
    actions: list[SiteAction] = []
    seen: set[str] = set()
    remainder = str(text or "")
    for match in _URL_PATTERN.findall(remainder):
        action = parse_site_url(web_url, match)
        if action is None:
            continue
        tail = match[len(ascii_url_head(match)) :]
        remainder = remainder.replace(match, tail, 1)
        if action.path in seen:
            continue
        seen.add(action.path)
        actions.append(action)
    remainder = _DANGLING_LABEL.sub("", remainder)
    remainder = re.sub(r"[ \t]+\n", "\n", remainder)
    remainder = re.sub(r"\n{3,}", "\n\n", remainder).strip()
    return remainder, actions


def append_action_line(text: str, action: SiteAction) -> str:
    body = str(text or "").rstrip()
    line = f"{action.label}：{action.url}"
    if not body:
        return line
    return f"{body}\n{line}"


def render_email_html(content: str, web_url: str) -> str:
    remainder, actions = extract_site_actions(content, web_url)
    escaped = html.escape(remainder).replace("\n", "<br>\n")
    buttons: list[str] = []
    for action in actions:
        safe_url = html.escape(action.url, quote=True)
        safe_label = html.escape(action.label)
        if action.presentation == "text":
            marker = html.escape(action.label)
            if marker in escaped:
                escaped = escaped.replace(
                    marker,
                    (
                        f'<a href="{safe_url}" style="color:#0e74e4;text-decoration:underline;">'
                        f"{safe_label}</a>"
                    ),
                    1,
                )
            else:
                escaped += (
                    f'<br>\n<a href="{safe_url}" style="color:#0e74e4;text-decoration:underline;">'
                    f"{safe_label}</a>"
                )
            continue
        buttons.append(
            '<table role="presentation" cellspacing="0" cellpadding="0" '
            'style="margin:16px 0 8px;">'
            '<tr><td bgcolor="#0e74e4" style="border-radius:8px;">'
            f'<a href="{safe_url}" style="display:inline-block;padding:10px 18px;'
            "font:600 14px/1.4 -apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            f'color:#ffffff;text-decoration:none;">{safe_label}</a>'
            "</td></tr></table>"
        )
    button_block = "".join(buttons)
    return (
        '<!DOCTYPE html><html><body style="margin:0;padding:16px;font:14px/1.6 '
        '-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;color:#18181b;">'
        f"<div>{escaped}</div>{button_block}</body></html>"
    )
