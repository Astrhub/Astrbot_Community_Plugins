from typing import Any
from urllib.parse import urlparse

PLUGIN_CREDIT_LINK_KEYS = ("homepage", "issues", "documentation", "community")
PLUGIN_CREDIT_FUNDING_KEYS = (
    "github",
    "afdian",
    "open_collective",
    "buy_me_a_coffee",
    "patreon",
    "ko_fi",
)


def is_https_url(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    return parsed.scheme.lower() == "https" and bool(parsed.netloc)


def _https_credit_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if is_https_url(text) else ""


def normalize_plugin_credits(raw_metadata: Any) -> dict[str, Any]:
    source = raw_metadata if isinstance(raw_metadata, dict) else {}
    contributors: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    raw_contributors = source.get("contributors")
    if isinstance(raw_contributors, list):
        for item in raw_contributors:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            name_key = name.strip().casefold()
            if name_key in seen_names:
                continue
            seen_names.add(name_key)
            contributor: dict[str, Any] = {"name": name.strip()}
            raw_contact = item.get("contact")
            if isinstance(raw_contact, dict):
                contact: dict[str, str] = {}
                email = raw_contact.get("email")
                if isinstance(email, str) and email.strip():
                    contact["email"] = email.strip()
                homepage = _https_credit_url(raw_contact.get("homepage"))
                if homepage:
                    contact["homepage"] = homepage
                if contact:
                    contributor["contact"] = contact
            contributors.append(contributor)

    links: dict[str, Any] = {}
    raw_links = source.get("links")
    if isinstance(raw_links, dict):
        for key in PLUGIN_CREDIT_LINK_KEYS:
            url = _https_credit_url(raw_links.get(key))
            if url:
                links[key] = url
        raw_funding = raw_links.get("funding")
        if isinstance(raw_funding, dict):
            funding: dict[str, Any] = {}
            for key in PLUGIN_CREDIT_FUNDING_KEYS:
                url = _https_credit_url(raw_funding.get(key))
                if url:
                    funding[key] = url
            raw_custom = raw_funding.get("custom")
            if isinstance(raw_custom, list):
                custom = [url for url in (_https_credit_url(item) for item in raw_custom) if url]
                if custom:
                    funding["custom"] = custom
            if funding:
                links["funding"] = funding
    return {"contributors": contributors, "links": links}
