from pathlib import Path
from typing import Literal, TypedDict

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.plugin_reports import (
    PluginReportRateLimited,
    PluginReportResolution,
    PluginReportSubmission,
)
from app.store import InMemoryMarketStore, LocalFileMarketStore

pytestmark = pytest.mark.unit


class ReportPayload(TypedDict):
    category: Literal["security_vulnerability"]
    reason: str


class ResolutionPayload(TypedDict):
    status: Literal["upheld"]
    resolution_note: str


CREATE = "/v1/plugins/{plugin_id}/reports"
SUBMIT = CREATE.format(plugin_id="p1")
QUEUE = "/v1/admin/plugin-reports"
REASON = "\u3000" + "𠮷" * 24 + "\n证\ufeff"
PAYLOAD: ReportPayload = {"category": "security_vulnerability", "reason": REASON}
DECISION: ResolutionPayload = {"status": "upheld", "resolution_note": " 核实属实。\n"}


def seed() -> dict:
    return {
        "users": [
            {"id": "reader", "role": "user"},
            {"id": "author", "role": "user"},
            {"id": "admin", "role": "admin"},
            {"id": "core", "role": "core_admin"},
        ],
        "plugins": [
            {
                "id": "p1",
                "name": "astrbot_plugin_first",
                "status": "listed",
                "owner_user_id": "author",
                "current_artifact_id": None,
                "cdn_enabled": False,
            },
            {"id": "p2", "name": "astrbot_plugin_second", "status": "pending"},
        ],
        "options": {"MARKET_COMMENTS_ENABLED": "false"},
    }


def clients() -> dict[str, TestClient]:
    store = InMemoryMarketStore(seed())
    app = create_app(store=store)
    result = {"guest": TestClient(app)}
    for user in store.list_users():
        client = TestClient(app)
        token = store.create_session(user["id"])["token"]
        client.cookies.set(app.state.settings.session_cookie_name, token)
        result[user["id"]] = client
    return result


def test_report_routes_follow_session_roles_and_openapi_visibility() -> None:
    for role, client in clients().items():
        admin = role in {"admin", "core"}
        schema = client.get("/openapi.json").json()
        assert (CREATE in schema["paths"]) == (role != "guest")
        assert (QUEUE in schema["paths"]) == admin
        assert (QUEUE + "/{report_id}" in schema["paths"]) == admin
        assert ("AdminPluginReport" in schema["components"]["schemas"]) == admin
        created = client.post(SUBMIT, json=PAYLOAD)
        assert created.status_code == (401 if role == "guest" else 201), created.text
        assert created.headers["cache-control"] == "private, no-store"
        if role != "guest":
            assert set(created.json()) == {"id", "status", "created_at"}
            assert created.json()["status"] == "pending"
        listed = client.get(QUEUE)
        report_id = created.json().get("id", "missing")
        resolved = client.patch(f"{QUEUE}/{report_id}", json=DECISION)
        expected = 200 if admin else (401 if role == "guest" else 403)
        assert listed.status_code == resolved.status_code == expected
        assert listed.headers["cache-control"] == "private, no-store"
        assert resolved.headers["cache-control"] == "private, no-store"
        if admin:
            assert resolved.json()["resolved_by"] == role


def test_report_validation_and_admin_queue() -> None:
    sessions = clients()
    reporter, admin = sessions["reader"], sessions["admin"]
    guest = sessions["guest"]
    public_detail = guest.get("/v1/plugins/p1")
    assert public_detail.status_code == 200
    whitespace = "\t\r\n\v\f \u0085\u00a0\u1680\u2000\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
    for payload in (
        {},
        {"category": "other"},
        {"reason": REASON},
        {**PAYLOAD, "category": "unknown"},
        {**PAYLOAD, "reason": "𠮷" * 24 + whitespace},
        {**PAYLOAD, "reason": "证" * 4001},
        {**PAYLOAD, "reason": REASON + "\0"},
        {**PAYLOAD, "reporter_id": "core"},
    ):
        assert reporter.post(SUBMIT, json=payload).status_code == 422
    for target in ("missing", "p2"):
        assert reporter.post(CREATE.format(plugin_id=target), json=PAYLOAD).status_code == 404

    categories = [
        "malicious_behavior",
        "privacy",
        "security_vulnerability",
        "copyright",
        "impersonation",
        "spam",
        "other",
    ]
    receipts = []
    for index, category in enumerate(categories):
        client = reporter if index < 5 else sessions["author"]
        reason = "𠮷" * 4000 if index == 0 else REASON
        response = client.post(SUBMIT, json={"category": category, "reason": reason})
        assert response.status_code == 201, response.text
        receipts.append(response.json())

    page = admin.get(QUEUE, params={"limit": 2, "offset": 1}).json()
    assert (page["total"], page["limit"], page["offset"]) == (7, 2, 1)
    newest_first = [r["id"] for r in reversed(receipts)]
    assert [r["id"] for r in page["items"]] == newest_first[1:3]
    assert admin.get(QUEUE, params={"offset": 7}).json()["items"] == []
    for params in ({"status": "unknown"}, {"limit": 0}, {"limit": 101}, {"offset": -1}):
        assert admin.get(QUEUE, params=params).status_code == 422

    receipt = receipts[2]
    pending = next(r for r in admin.get(QUEUE).json()["items"] if r["id"] == receipt["id"])
    assert pending == {
        **receipt,
        **PAYLOAD,
        "plugin_id": "p1",
        "plugin_name": "astrbot_plugin_first",
        "reporter_id": "reader",
        "resolution_note": None,
        "resolved_at": None,
        "resolved_by": None,
    }
    target = f"{QUEUE}/{receipt['id']}"
    for invalid in (
        {"status": "upheld"},
        {**DECISION, "resolution_note": whitespace},
        {**DECISION, "status": "pending"},
        {**DECISION, "resolution_note": "x" * 2001},
    ):
        assert admin.patch(target, json=invalid).status_code == 422
    assert admin.patch(f"{QUEUE}/missing", json=DECISION).status_code == 404
    resolved = admin.patch(target, json=DECISION).json()
    assert resolved["resolved_at"]
    assert resolved == {
        **pending,
        **DECISION,
        "resolved_by": "admin",
        "resolved_at": resolved["resolved_at"],
    }
    repeated = admin.patch(target, json={"status": "dismissed", "resolution_note": "再次处理"})
    assert repeated.status_code == 409
    assert repeated.json()["code"] == "plugin_report_already_resolved"
    assert admin.get(QUEUE, params={"status": "upheld"}).json()["items"] == [resolved]
    assert admin.get(QUEUE, params={"status": "dismissed"}).json()["total"] == 0
    assert admin.get(QUEUE).json()["total"] == 6
    limited = reporter.post(SUBMIT, json=PAYLOAD)
    assert limited.status_code == 429
    assert limited.json()["code"] == "plugin_report_rate_limited"
    assert 1 <= int(limited.headers["Retry-After"]) <= 86400
    assert guest.get("/v1/plugins/p1").json() == public_detail.json()


def test_local_report_persistence_and_failed_write(tmp_path: Path) -> None:
    path = tmp_path / "market.json"
    store = LocalFileMarketStore(path, seed=seed())
    store.connect()
    payload = PluginReportSubmission(**PAYLOAD)
    for _ in range(4):
        store.create_plugin_report("p1", "reader", payload)
    store.data_path = tmp_path / "not-a-file"
    store.data_path.mkdir()
    with pytest.raises(OSError):
        store.create_plugin_report("p1", "reader", payload)
    store.data_path = path
    receipt = store.create_plugin_report("p1", "reader", payload)
    assert receipt is not None
    resolved = store.resolve_plugin_report(
        receipt["id"], "admin", PluginReportResolution(**DECISION)
    )

    reloaded = LocalFileMarketStore(path)
    reloaded.connect()
    assert reloaded.list_plugin_reports("upheld", 20, 0)["items"] == [resolved]
    assert reloaded.list_plugin_reports("pending", 20, 0)["total"] == 4
    with pytest.raises(PluginReportRateLimited):
        reloaded.create_plugin_report("p1", "reader", payload)
