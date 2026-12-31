# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""Exercise reviewed startup selections through the Dashboard and public bootstrap API."""

from typing import cast
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lxml import html

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.api import DashboardAPI
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser
from tests.test_dashboard_scope_selection import _grant

ORIGIN = {"Origin": "http://testserver"}
ORDINARY = ["Build", "测试"]


@pytest.fixture
def memory(dashboard: TestClient):
    scope = create_scope(dashboard, "Test conventions")["scope_id"]
    saved = dashboard.post(
        "/v1/memory/remember",
        json={"scope_id": scope, "kind": "decision", "text": "Run tests with `make test`"},
    ).raise_for_status()
    ref = saved.json()["records"][0]["artifact"]
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
    _replace_tags(dashboard, path, ORDINARY)
    return scope, ref, path


def _replace_tags(client, path, labels):
    tags = client.get(path + "/tags").raise_for_status()
    client.put(path + "/tags", json={"tags": labels}, headers={"If-Match": tags.headers["ETag"]}).raise_for_status()


def _detail(scope, ref):
    return "/dashboard/notes?" + urlencode({
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": ref["revision"],
        "lang": "en",
    })


def _form(response):
    document = html.fromstring(response.raise_for_status().text)
    form = next(
        form for form in document.iter("form") if form.get("action", "").startswith("/dashboard/notes/startup?")
    )
    return form.get("action"), {field.get("name"): field.get("value") for field in form.iter("input")}


def _bootstrap(client, scope, event_id, *, enabled=True):
    response = client.post(
        "/v1/context/bootstrap",
        json={
            "scope_id": scope,
            "enabled": enabled,
            "integration": "dashboard-acceptance",
            "lifecycle": "startup",
            "event_id": event_id,
            "max_bytes": 4096,
        },
    )
    result = response.raise_for_status().json()
    assert result["content_bytes"] <= 4096
    return result["status"], [item["artifact"] for item in result["items"]]


def test_dashboard_selection_changes_only_startup_tag_and_fresh_bootstraps(dashboard, memory):
    scope, ref, path = memory
    detail = _detail(scope, ref)
    assert _bootstrap(dashboard, scope, "before") == ("empty", [])
    for action, expected, status, items in (
        ("add", [*ORDINARY, "bootstrap-context"], "ready", [ref]),
        ("remove", ORDINARY, "empty", []),
    ):
        url, form = _form(dashboard.get(detail))
        assert form["action"] == action
        assert form["etag"] == dashboard.get(path + "/tags").headers["ETag"]
        response = dashboard.post(url, data=form, headers=ORIGIN)
        assert ("Remove from startup" if action == "add" else "Add to startup") in response.text
        assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted(expected)
        assert dashboard.get(path).json()["revision"] == ref["revision"]
        assert _bootstrap(dashboard, scope, "after-" + action) == (status, items)
        assert _form(dashboard.get(detail)) == _form(response)
        if action == "add":
            assert _bootstrap(dashboard, scope, "opt-out", enabled=False) == ("skipped", [])


def test_selection_follows_revisions_but_stale_and_inactive_forms_cannot_write(dashboard, memory):
    scope, ref, path = memory
    _replace_tags(dashboard, path, [*ORDINARY, "BOOTSTRAP-CONTEXT"])
    original = _detail(scope, ref)
    url, form = _form(dashboard.get(original))
    assert form["action"] == "remove"
    response = dashboard.put(
        path,
        headers={"If-Match": dashboard.get(path).headers["ETag"]},
        json={"content": {"kind": "decision", "text": "Run all tests with make test."}},
    )
    changed = response.raise_for_status().json()
    assert "/notes/startup" not in dashboard.get(original).text
    assert "memory changed" in dashboard.post(url, data=form, headers=ORIGIN).text
    latest = _detail(scope, changed)
    url, form = _form(dashboard.get(latest))
    assert form["action"] == "remove"
    state = dashboard.get(path + "/state").json()
    assert _bootstrap(dashboard, scope, "revised") == ("ready", [state["artifact"]])
    target = {"artifact": state["artifact"], "state_version": state["state_version"]}
    dashboard.post(
        "/v1/atomic-memory/lifecycle", json={"scope_id": scope, "target": target, "state": "forgotten"}
    ).raise_for_status()
    assert "/notes/startup" not in dashboard.get(latest).text
    assert "memory changed" in dashboard.post(url, data=form, headers=ORIGIN).text
    assert set(dashboard.get(path + "/tags").json()["tags"]) == {*ORDINARY, "BOOTSTRAP-CONTEXT"}


def test_viewer_and_foreign_origin_cannot_submit_owner_form(dashboard, memory, monkeypatch):
    scope, ref, path = memory
    detail = _detail(scope, ref)
    url, form = _form(dashboard.get(detail))
    assert dashboard.post(url, data=form, headers={"Origin": "https://foreign.example"}).status_code == 403
    viewer = {"type": "user", "id": "memory-viewer"}
    _grant(dashboard, viewer, {"type": "scope", "scope_id": scope}, "scope.viewer")
    provider = cast(FastAPI, dashboard.app).state.authentication_provider
    monkeypatch.setattr(provider, "_principal", PrincipalRef(**viewer))
    page = dashboard.get(detail).text
    assert "Not selected" in page and "Read only" in page and "/notes/startup" not in page
    assert "do not have permission" in dashboard.post(url, data=form, headers=ORIGIN).text
    assert dashboard.get(path + "/tags").json()["tags"] == ORDINARY


@pytest.mark.parametrize("status", [503, 200])
def test_unavailable_tags_or_missing_etag_are_not_an_empty_selection(dashboard, memory, monkeypatch, status):
    scope, ref, path = memory
    send = DashboardAPI.send

    async def unavailable(api, method, url, *args, **kwargs):
        if method == "GET" and url == path + "/tags":
            return httpx.Response(status, json={"tags": []})
        return await send(api, method, url, *args, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", unavailable)
    page = dashboard.get(_detail(scope, ref)).raise_for_status().text
    assert "Run tests with" in page and "Could not read" in page
    assert "Not selected" not in page and "/notes/startup" not in page


def test_stale_ordinary_tags_require_reload_and_survive_removal(dashboard, memory):
    scope, ref, path = memory
    detail = _detail(scope, ref)
    _replace_tags(dashboard, path, [*ORDINARY, "Bootstrap-Context"])
    url, form = _form(dashboard.get(detail))
    updated = [*ORDINARY, "Second window", "Bootstrap-Context"]
    _replace_tags(dashboard, path, updated)
    conflict = dashboard.post(url, data=form, headers=ORIGIN)
    assert "tags changed" in conflict.text and "Reload" in conflict.text
    assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted(updated)
    url, form = _form(dashboard.get(detail))
    dashboard.post(url, data=form, headers=ORIGIN).raise_for_status()
    assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted(updated[:-1])


def test_concurrent_change_during_confirmation_loses_no_tags(dashboard, memory, monkeypatch):
    scope, ref, path = memory
    url, form = _form(dashboard.get(_detail(scope, ref)))
    send = DashboardAPI.send
    updated = [*ORDINARY, "Concurrent"]

    async def concurrent_edit(api, method, target, *args, **kwargs):
        if method == "PUT" and target == path + "/tags":
            other = await api.client.put(target, json={"tags": updated}, headers={"If-Match": form["etag"]})
            other.raise_for_status()
        return await send(api, method, target, *args, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", concurrent_edit)
    conflict = dashboard.post(url, data=form, headers=ORIGIN)
    assert "tags changed" in conflict.text and "Reload" in conflict.text
    assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted(updated)


def test_full_tag_set_cannot_silently_drop_ordinary_tags(dashboard, memory):
    scope, ref, path = memory
    labels = [f"tag-{index}" for index in range(32)]
    _replace_tags(dashboard, path, labels)
    url, form = _form(dashboard.get(_detail(scope, ref)))
    rejected = dashboard.post(url, data=form, headers=ORIGIN)
    assert "Could not confirm" in rejected.text
    assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted(labels)


def test_signed_in_windows_cancel_conflict_and_mobile_removal(dashboard, memory):
    playwright = pytest.importorskip("playwright.sync_api")
    scope, ref, path = memory
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    dashboard.post("/dashboard/session", data={"token": token}, headers=ORIGIN).raise_for_status()
    detail = "http://testserver" + _detail(scope, ref)
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            context = browser.new_context()
            context.add_cookies([
                {"name": cookie.name, "value": cookie.value, "domain": "testserver", "path": cookie.path}
                for cookie in dashboard.cookies.jar
            ])
            first, second = context.new_page(), context.new_page()
            _route_dashboard_browser(first, dashboard)
            _route_dashboard_browser(second, dashboard)
            first.goto(detail)
            second.goto(detail)
            writes = []
            first.on("request", lambda request: writes.append(request.url) if request.method != "GET" else None)
            panel = first.get_by_role("region", name="Session startup")
            panel.get_by_text("Add to startup").click()
            for explanation in ("Test conventions", "later revisions", "candidate", "host must opt in", "byte budgets"):
                playwright.expect(panel).to_contain_text(explanation)
            panel.get_by_role("button", name="Cancel").click()
            playwright.expect(panel.get_by_text("Confirm addition")).not_to_be_visible()
            assert writes == []
            panel.get_by_text("Add to startup").click()
            other = second.get_by_role("region", name="Session startup")
            other.get_by_text("Add to startup").click()
            other.get_by_text("Confirm addition").click()
            playwright.expect(other.get_by_text("Remove from startup")).to_be_visible()
            panel.get_by_text("Confirm addition").click()
            playwright.expect(panel.get_by_role("alert")).to_contain_text("tags changed")
            panel.get_by_role("link", name="Reload").click()
            playwright.expect(panel.get_by_text("Remove from startup")).to_be_visible()
            first.set_viewport_size({"width": 390, "height": 844})
            first.reload()
            panel.get_by_text("Remove from startup").click()
            panel.get_by_text("Confirm removal").click()
            playwright.expect(panel.get_by_text("Not selected")).to_be_visible()
            tags = dashboard.get(path + "/tags", headers={"Authorization": f"Bearer {token}"})
            assert tags.json()["tags"] == ORDINARY
        finally:
            browser.close()
