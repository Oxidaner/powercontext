# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Compare exact memories through authenticated Dashboard reads and a real browser."""

import json
import socket
import threading
import time
from pathlib import Path
from secrets import token_urlsafe
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser

ORIGIN = {"Origin": "http://testserver"}
TEXT = "项目要求 Python 3.11。\nKeep punctuation: ==, <, >, &!"


def memory(client: TestClient | httpx.Client, scope: str, text: str = TEXT) -> dict[str, Any]:
    response = client.post(
        f"/v1/scopes/{scope}/artifacts",
        json={"family": "atomic-memory", "content": {"kind": "constraint", "text": text}},
    )
    assert response.status_code == 201, response.text
    return response.json()


def selection(scope: str, entry: dict[str, Any]) -> dict[str, Any]:
    return {"scope": scope, "artifact": entry["artifact_id"], "revision": entry["revision"]}


def pair(scope: str, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return {**selection(scope, left), "other": right["artifact_id"], "other_revision": right["revision"]}


def test_real_text_search_and_exact_comparison_are_read_only(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Python environments")["scope_id"]
    other_scope = create_scope(dashboard, "Separate Python environment")["scope_id"]
    left = memory(dashboard, scope)
    right = memory(dashboard, scope, TEXT.replace("3.11", "3.12"))
    identical = memory(dashboard, scope)
    foreign = memory(dashboard, other_scope)
    tag_path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{left['artifact_id']}/tags"
    tags = dashboard.get(tag_path)
    tagged = dashboard.put(tag_path, json={"tags": ["keep"]}, headers={"If-Match": tags.headers["etag"]})
    assert tagged.status_code == 200, tagged.text
    before = dashboard.post("/v1/atomic-memory/list", json={"scope_id": scope}).json()
    expected = dashboard.post(
        "/v1/atomic-memory/search", json={"scope_id": scope, "query": TEXT, "mode": "text", "limit": 6}
    ).json()["hits"]
    response = dashboard.post("/dashboard/notes/similar", params=selection(scope, left), headers=ORIGIN)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["query"] == TEXT
    candidates = response.json()["candidates"]
    assert [item["artifact_id"] for item in candidates] == [
        hit["memory"]["artifact"]["artifact_id"]
        for hit in expected
        if hit["memory"]["artifact"]["artifact_id"] != left["artifact_id"]
    ]
    assert {item["artifact_id"] for item in candidates} == {right["artifact_id"], identical["artifact_id"]}
    compared = dashboard.get("/dashboard/notes/compare", params=pair(scope, left, right))
    assert compared.status_code == 200, compared.text
    value = compared.json()
    assert not value["identical"]
    assert value["left"]["parts"] == [
        {"text": "项目要求 Python 3.11。\n", "changed": True},
        {"text": "Keep punctuation: ==, <, >, &!", "changed": False},
    ]
    assert value["right"]["parts"][0] == {"text": "项目要求 Python 3.12。\n", "changed": True}
    same = dashboard.get("/dashboard/notes/compare", params=pair(scope, left, identical)).json()
    assert same["identical"]
    assert "".join(part["text"] for part in same["right"]["parts"]) == TEXT
    assert not any(part["changed"] for part in same["left"]["parts"])
    crossed = dashboard.get("/dashboard/notes/compare", params=pair(scope, left, foreign))
    assert crossed.status_code == 404
    assert TEXT not in crossed.text
    assert dashboard.get("/dashboard/notes/compare", params=pair(scope, left, left)).status_code == 422
    assert dashboard.post("/v1/atomic-memory/list", json={"scope_id": scope}).json() == before
    assert dashboard.get(tag_path).json() == tagged.json()
    assert dashboard.get(tag_path).headers["etag"] == tagged.headers["etag"]
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{right['artifact_id']}"
    current = dashboard.get(path)
    updated = dashboard.put(
        path,
        json={"content": {"kind": "constraint", "text": "Use Python 3.13."}},
        headers={"If-Match": current.headers["etag"]},
    )
    assert updated.status_code == 200, updated.text
    old = dashboard.get("/dashboard/notes/compare", params=pair(scope, left, right)).json()
    assert old["right"]["revision"] == right["revision"]
    assert "3.12" in "".join(part["text"] for part in old["right"]["parts"])
    historical = dashboard.get("/dashboard/notes", params=selection(scope, right))
    assert historical.status_code == 200
    assert "data-memory-compare" in historical.text
    from_old_revision = dashboard.post("/dashboard/notes/similar", params=selection(scope, right), headers=ORIGIN)
    assert from_old_revision.status_code == 200
    assert from_old_revision.json()["query"] == TEXT.replace("3.11", "3.12")
    missing = dashboard.get("/dashboard/notes/compare", params={**pair(scope, left, right), "other_revision": 999})
    assert missing.status_code == 404
    assert "parts" not in missing.json()


def test_five_candidates_and_active_only_action(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Five suggestions")["scope_id"]
    left = memory(dashboard, scope, "Python environment for project")
    for index in range(7):
        memory(dashboard, scope, f"Python environment for project {index}")
    result = dashboard.post("/dashboard/notes/similar", params=selection(scope, left), headers=ORIGIN)
    assert result.status_code == 200
    assert len(result.json()["candidates"]) == 5
    assert len({item["artifact_id"] for item in result.json()["candidates"]}) == 5
    lifecycle = dashboard.post(
        "/v1/atomic-memory/lifecycle",
        json={
            "scope_id": scope,
            "target": {
                "artifact": {"family": "atomic-memory", "artifact_id": left["artifact_id"], "revision": 1},
                "state_version": 0,
            },
            "state": "forgotten",
        },
    )
    assert lifecycle.status_code == 200, lifecycle.text
    detail = dashboard.get("/dashboard/notes", params=selection(scope, left))
    assert detail.status_code == 200
    assert "data-memory-compare" not in detail.text
    assert dashboard.post("/dashboard/notes/similar", params=selection(scope, left), headers=ORIGIN).status_code == 409


def test_suggestions_are_bounded_deduplicated_and_search_once(dashboard: TestClient, monkeypatch) -> None:
    scope = create_scope(dashboard, "Bounded suggestions")["scope_id"]
    left = memory(dashboard, scope)
    original = DashboardAPI.read
    searches = []

    async def read(api, path, payload=None):
        if path != "/v1/atomic-memory/search":
            return await original(api, path, payload)
        searches.append(payload)
        hits = []
        for artifact, revision, state in [
            (left["artifact_id"], 2, "active"),
            ("a", 2, "active"),
            ("a", 1, "active"),
            ("inactive", 1, "forgotten"),
            ("b", 4, "active"),
            ("c", 1, "active"),
        ]:
            hits.append({
                "memory": {
                    "artifact": {"artifact_id": artifact, "revision": revision},
                    "state": state,
                    "kind": "fact",
                    "text": artifact,
                }
            })
        return {"hits": hits}

    monkeypatch.setattr(DashboardAPI, "read", read)
    detail = dashboard.get("/dashboard/notes", params=selection(scope, left))
    assert detail.status_code == 200
    assert not searches
    for count in (1, 2):
        response = dashboard.post("/dashboard/notes/similar", params=selection(scope, left), headers=ORIGIN)
        assert response.status_code == 200
        assert len(searches) == count
        assert searches[-1] == {"scope_id": scope, "query": TEXT, "mode": "text", "limit": 6}
        assert [(item["artifact_id"], item["revision"]) for item in response.json()["candidates"]] == [
            ("a", 2),
            ("b", 4),
            ("c", 1),
        ]


def test_search_failure_empty_result_and_visible_shortening(dashboard: TestClient, monkeypatch) -> None:
    scope = create_scope(dashboard, "Search outcomes")["scope_id"]
    left = memory(dashboard, scope)
    original = DashboardAPI.read
    calls = []
    failed = True

    async def read(api, path, payload=None):
        if path != "/v1/atomic-memory/search":
            return await original(api, path, payload)
        calls.append(payload)
        if failed:
            raise ReadError(503, "service_unavailable")
        return {"hits": []}

    monkeypatch.setattr(DashboardAPI, "read", read)
    response = dashboard.post("/dashboard/notes/similar", params=selection(scope, left), headers=ORIGIN)
    assert response.status_code == 503
    assert "candidates" not in response.json()
    failed = False
    empty = dashboard.post("/dashboard/notes/similar", params=selection(scope, left), headers=ORIGIN)
    assert empty.json()["candidates"] == []
    original_get = DashboardAPI.atomic_memory_get

    async def legacy_text(api, scope, artifact, revision):
        value = await original_get(api, scope, artifact, revision)
        return {**value, "text": "中😀" * 4096 + "end"}

    monkeypatch.setattr(DashboardAPI, "atomic_memory_get", legacy_text)
    shortened = dashboard.post("/dashboard/notes/similar", params=selection(scope, left), headers=ORIGIN).json()
    assert shortened["shortened"]
    assert shortened["query"] == "中😀" * 4096
    assert len(calls[-1]["query"]) == 8192
    assert len(calls) == 3


def test_comparison_works_with_dashboard_cookie_alone(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Session only")["scope_id"]
    left, right = memory(dashboard, scope), memory(dashboard, scope, "Python 3.12")
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    assert dashboard.get("/dashboard/notes/compare", params=pair(scope, left, right)).status_code == 401
    login = dashboard.post("/dashboard/session", data={"token": token}, headers=ORIGIN)
    assert login.status_code == 200
    assert dashboard.get("/v1/scopes").status_code == 401
    searched = dashboard.post("/dashboard/notes/similar", params=selection(scope, left), headers=ORIGIN)
    assert searched.status_code == 200, searched.text
    assert dashboard.get("/dashboard/notes/compare", params=pair(scope, left, right)).status_code == 200
    assert dashboard.post("/dashboard/notes/similar", params=selection(scope, left)).status_code == 403
    detail = dashboard.get("/dashboard/notes", params=selection(scope, left))
    assert token not in detail.text
    assert "data-memory-compare" in detail.text
    dashboard.cookies.clear()
    denied = dashboard.get("/dashboard/notes/compare", params=pair(scope, left, right))
    assert denied.status_code == 401
    assert TEXT not in denied.text


@pytest.fixture
def live_dashboard(tmp_path: Path):
    token = token_urlsafe(24)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path}/browser.db"),
            dashboard=DashboardConfig(enabled=True),
            mcp=McpConfig(enabled=False),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(token)),
        )
    )
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 20
            while thread.is_alive() and not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            with httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {token}"}) as client:
                yield client, base_url
        finally:
            server.should_exit = True
            thread.join(timeout=20)


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("late_operation", ["similar", "compare"])
def test_signed_in_browser_compares_and_clears_results(live_dashboard, language: str, late_operation: str) -> None:
    from powercontext.server.dashboard.preferences import CATALOGS

    playwright = pytest.importorskip("playwright.sync_api")
    labels = CATALOGS[language]
    dashboard, base_url = live_dashboard
    scopes = []
    for title in ("Browser Python environment", "Foreign browser environment"):
        created = dashboard.post("/v1/scopes", json={"title": title, "summary": title, "idempotency_key": title})
        assert created.status_code == 201, created.text
        scopes.append(created.json()["scope_id"])
    scope, other_scope = scopes
    left, right = memory(dashboard, scope), memory(dashboard, scope, TEXT.replace("3.11", "3.12"))
    identical = memory(dashboard, scope)
    foreign = memory(dashboard, other_scope)
    memory(dashboard, other_scope)
    token_header = dashboard.headers.pop("Authorization")
    original = dashboard.get(
        f"/v1/scopes/{scope}/artifacts/atomic-memory/{right['artifact_id']}",
        headers={"Authorization": token_header},
    )
    requests = []
    mode = "normal"
    pending = []

    def serve(route):
        nonlocal mode
        request = route.request
        path = urlsplit(request.url).path
        if path in {"/dashboard/notes/similar", "/dashboard/notes/compare"}:
            requests.append(path)
            if mode == "hold":
                pending.append(route)
                return
            if mode == "failure":
                mode = "normal"
                route.fulfill(status=503, content_type="application/json", body="{}")
                return
            if mode == "missing" and path.endswith("compare"):
                mode = "normal"
                route.fulfill(status=404, content_type="application/json", body="{}")
                return
            if mode == "empty":
                mode = "normal"
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"scope": scope, "query": TEXT, "shortened": True, "candidates": []}),
                )
                return
        route.continue_()

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.route(base_url + "/**", serve)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base_url + "/dashboard/notes?" + urlencode({**selection(scope, left), "lang": language}))
            page.locator("#token").fill(token_header.removeprefix("Bearer "))
            page.locator('button[type="submit"]').click()
            page.wait_for_load_state()
            panel = page.locator("#note-reading [data-memory-compare]")
            playwright.expect(panel).to_be_visible()
            assert requests == []
            assert token_header.removeprefix("Bearer ") not in page.content()
            search = panel.locator("[data-similar-search]")
            search.click()
            rows = panel.locator("[data-candidate-id]")
            playwright.expect(rows).to_have_count(2)
            assert requests == ["/dashboard/notes/similar"]
            assert rows.locator(f'[data-candidate-id="{foreign["artifact_id"]}"]').count() == 0
            candidate = panel.locator(f'[data-candidate-id="{right["artifact_id"]}"]')
            assert candidate.locator("a").get_attribute("href") == "/dashboard/notes?" + urlencode({
                "scope": scope,
                "artifact": right["artifact_id"],
                "revision": right["revision"],
                "lang": language,
            })
            updated = dashboard.put(
                f"/v1/scopes/{scope}/artifacts/atomic-memory/{right['artifact_id']}",
                json={"content": {"kind": "constraint", "text": "Now Python 3.13."}},
                headers={"Authorization": token_header, "If-Match": original.headers["etag"]},
            )
            assert updated.status_code == 200, updated.text
            candidate.locator("button").click()
            comparison = panel.locator("[data-similar-comparison]")
            playwright.expect(comparison.locator("del")).to_have_text("项目要求 Python 3.11。\n")
            playwright.expect(comparison.locator("ins")).to_have_text("项目要求 Python 3.12。\n")
            assert comparison.locator("pre").nth(0).text_content() == TEXT
            assert comparison.locator("pre").nth(1).text_content() == TEXT.replace("3.11", "3.12")
            assert "3.13" not in comparison.text_content()
            playwright.expect(comparison.locator("pre").first).to_have_css("white-space", "pre-wrap")
            panel.locator(f'[data-candidate-id="{identical["artifact_id"]}"] button').click()
            playwright.expect(comparison).to_contain_text(labels["similar_memory_identical"])
            assert comparison.locator("del,ins").count() == 0
            mode = "missing"
            candidate.locator("button").click()
            playwright.expect(comparison).to_have_text(labels["similar_memory_revision_missing"])
            panel.locator("[data-similar-close]").click()
            playwright.expect(rows).to_have_count(0)
            playwright.expect(comparison).to_be_hidden()
            source_details = page.locator("#note-reading .supporting-details").first
            source_details.locator("summary").first.click()
            playwright.expect(source_details).to_have_attribute("open", "")
            mode = "failure"
            search.click()
            playwright.expect(panel.locator("[data-similar-status]")).to_have_text(
                labels["similar_memory_search_failed"]
            )
            panel.get_by_role("button", name=labels["retry"], exact=True).click()
            playwright.expect(rows).to_have_count(2)
            mode = "empty"
            search.click()
            playwright.expect(panel.locator("[data-similar-status]")).to_contain_text(labels["similar_memory_empty"])
            playwright.expect(panel.locator("[data-similar-status]")).to_contain_text(
                labels["similar_memory_shortened"]
            )
            assert panel.locator("[data-similar-query] pre").text_content() == TEXT
            if late_operation == "compare":
                search.click()
                playwright.expect(rows).to_have_count(2)
            mode = "hold"
            if late_operation == "similar":
                search.click()
            else:
                panel.locator(f'[data-candidate-id="{identical["artifact_id"]}"] button').click()
            page.wait_for_timeout(50)
            assert len(pending) == 1
            page.evaluate(
                "url => htmx.ajax('GET', url, {target: '#workspace', select: '#workspace', swap: 'outerHTML'})",
                "/dashboard/notes?" + urlencode({"scope": other_scope, "lang": language}),
            )
            playwright.expect(page.locator("[data-memory-compare]").first).to_have_attribute("data-scope", other_scope)
            pending.pop().fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "scope": scope,
                    "query": TEXT,
                    "shortened": False,
                    "candidates": [
                        {"artifact_id": "late-result", "revision": 1, "kind": "fact", "text": "late response"}
                    ],
                }),
            )
            assert page.locator('[data-candidate-id="late-result"]').count() == 0
            mode = "normal"
            panel = page.locator("#note-reading [data-memory-compare]")
            panel.locator("[data-similar-search]").click()
            playwright.expect(panel.locator("[data-candidate-id]")).to_have_count(1)
            panel.locator("[data-candidate-id] button").click()
            playwright.expect(panel.locator("[data-similar-comparison] pre")).to_have_count(2)
            page.context.clear_cookies()
            panel.locator("[data-candidate-id] button").click()
            playwright.expect(panel.locator("[data-similar-status]")).to_have_text(labels["similar_memory_denied"])
            assert panel.locator("[data-candidate-id]").count() == 0
            assert page.locator("[data-memory-compare] [data-candidate-id]").count() == 0
            assert panel.locator("[data-similar-comparison]").text_content() == ""
            assert errors == []
        finally:
            browser.close()
