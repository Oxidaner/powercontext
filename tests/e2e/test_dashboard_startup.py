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
from tests.test_dashboard_scope_selection import _grant, _revoke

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


def _detail(scope, ref, *, lang="en", **extra):
    return "/dashboard/notes?" + urlencode({
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": ref["revision"],
        "lang": lang,
        **extra,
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
        page = dashboard.get(detail)
        for tag in ORDINARY:
            assert tag in page.text
        url, form = _form(page)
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


def test_cookie_only_session_hides_credentials_and_renders_bilingual(dashboard, memory):
    scope, ref, path = memory
    authorization = dashboard.headers.pop("Authorization")
    token = authorization.removeprefix("Bearer ")
    try:
        login = dashboard.post("/dashboard/session", data={"token": token}, headers=ORIGIN, follow_redirects=False)
        assert login.status_code == 303
        zh_page = dashboard.get(_detail(scope, ref, lang="zh")).raise_for_status()
        assert "会话启动上下文" in zh_page.text and "加入启动上下文" in zh_page.text
        assert token not in zh_page.text
        url, form = _form(zh_page)
        added = dashboard.post(url, data=form, headers=ORIGIN)
        assert "已选中" in added.text and "从启动上下文移除" in added.text
        assert token not in added.text
        url, form = _form(added)
        removed = dashboard.post(url, data=form, headers=ORIGIN)
        assert "未选中" in removed.text and "加入启动上下文" in removed.text
    finally:
        dashboard.headers["Authorization"] = authorization
    assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted(ORDINARY)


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
    historical_page = dashboard.get(original).raise_for_status()
    assert "/notes/startup" not in historical_page.text
    assert "Only the current active revision" in historical_page.text
    document = html.fromstring(historical_page.text)
    current_links = [
        anchor
        for anchor in document.iter("a")
        if "Open current revision" in "".join(str(part) for part in anchor.itertext())
    ]
    assert current_links and current_links[0].get("hx-boost") == "false"
    assert f"revision={changed['revision']}" in (current_links[0].get("href") or "")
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
    forgotten_page = dashboard.get(latest).raise_for_status().text
    assert "/notes/startup" not in forgotten_page and "Only the current active revision" in forgotten_page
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


def test_record_only_owner_without_scope_grant_can_manage_startup_without_scope_title(dashboard, monkeypatch):
    private_title = "Confidential Scope Title"
    scope = create_scope(dashboard, private_title)["scope_id"]
    owner = {"type": "user", "id": "startup-owner"}
    binding = _grant(dashboard, owner, {"type": "scope", "scope_id": scope}, "scope.contributor")
    provider = cast(FastAPI, dashboard.app).state.authentication_provider
    with monkeypatch.context() as patch:
        patch.setattr(provider, "_principal", PrincipalRef(**owner))
        saved = dashboard.post(
            "/v1/memory/remember",
            json={"scope_id": scope, "kind": "decision", "text": "Run tests with make test"},
        ).raise_for_status()
        ref = saved.json()["records"][0]["artifact"]
    _revoke(dashboard, binding)
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
    with monkeypatch.context() as patch:
        patch.setattr(provider, "_principal", PrincipalRef(**owner))
        page = dashboard.get(_detail(scope, ref))
        assert page.status_code == 200, page.text
        assert "Run tests with make test" in page.text
        assert private_title not in page.text and scope in page.text
        url, form = _form(page)
        updated = dashboard.post(url, data=form, headers=ORIGIN)
        assert updated.status_code == 200 and "Remove from startup" in updated.text
        assert private_title not in updated.text
    assert dashboard.get(path + "/tags").json()["tags"] == ["bootstrap-context"]


def test_secret_memory_kind_cannot_be_added_but_existing_tag_can_be_removed(dashboard):
    scope = create_scope(dashboard, "Secrets scope")["scope_id"]
    saved = dashboard.post(
        "/v1/memory/remember",
        json={"scope_id": scope, "kind": "access-key", "text": "Rotated placeholder key"},
    ).raise_for_status()
    ref = saved.json()["records"][0]["artifact"]
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
    _replace_tags(dashboard, path, ORDINARY)
    etag = dashboard.get(path + "/tags").headers["ETag"]
    detail = _detail(scope, ref)
    page = dashboard.get(detail).raise_for_status().text
    assert "excluded from session startup" in page and "/notes/startup" not in page
    forced_url = "/dashboard/notes/startup?" + urlencode({
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": ref["revision"],
        "lang": "en",
    })
    rejected = dashboard.post(forced_url, data={"action": "add", "etag": etag}, headers=ORIGIN)
    assert "excluded from session startup" in rejected.text
    assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted(ORDINARY)

    _replace_tags(dashboard, path, [*ORDINARY, "Bootstrap-Context"])
    assert _bootstrap(dashboard, scope, "secret-excluded") == ("empty", [])
    tagged_page = dashboard.get(detail)
    assert "Remove from startup" in tagged_page.text
    url, form = _form(tagged_page)
    assert form["action"] == "remove"
    removed = dashboard.post(url, data=form, headers=ORIGIN)
    assert "/notes/startup" not in removed.text
    assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted(ORDINARY)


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


def test_expired_session_on_tag_read_or_post_prompts_login(dashboard, memory, monkeypatch):
    scope, ref, path = memory
    detail = _detail(scope, ref)
    url, form = _form(dashboard.get(detail))
    send = DashboardAPI.send

    async def expired_read(api, method, target, *args, **kwargs):
        if method == "GET" and target == path + "/tags":
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})
        return await send(api, method, target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "send", expired_read)
        page = dashboard.get(detail)
        assert page.status_code == 401
        assert page.headers.get("X-Dashboard-HTML") == "1"
        assert "Could not read" not in page.text

    authorization = dashboard.headers.pop("Authorization")
    try:
        posted = dashboard.post(url, data=form, headers=ORIGIN, follow_redirects=False)
        assert posted.status_code == 401
        assert posted.headers.get("X-Dashboard-HTML") == "1"
    finally:
        dashboard.headers["Authorization"] = authorization
    assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted(ORDINARY)


def test_unverified_post_write_readback_never_replays_put(dashboard, memory, monkeypatch):
    scope, ref, path = memory
    url, form = _form(dashboard.get(_detail(scope, ref)))
    send = DashboardAPI.send
    calls: list[str] = []

    async def fail_verification(api, method, target, *args, **kwargs):
        if target == path + "/tags":
            calls.append(method)
            if calls == ["GET", "PUT", "GET"]:
                return httpx.Response(503)
        return await send(api, method, target, *args, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", fail_verification)
    response = dashboard.post(url, data=form, headers=ORIGIN, follow_redirects=False)
    assert response.status_code == 303
    assert "startup_error=write" in response.headers["location"]
    assert calls == ["GET", "PUT", "GET"]
    assert sorted(dashboard.get(path + "/tags").json()["tags"]) == sorted([*ORDINARY, "bootstrap-context"])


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


def test_search_pagination_and_reload_preserved_after_tag_conflict(dashboard):
    scope = create_scope(dashboard, "Release notes")["scope_id"]
    refs = []
    for index in range(14):
        saved = dashboard.post(
            "/v1/memory/remember",
            json={"scope_id": scope, "kind": "decision", "text": f"Release checklist item {index}"},
        ).raise_for_status()
        refs.append(saved.json()["records"][0]["artifact"])
    search_url = "/dashboard/notes?" + urlencode({"scope": scope, "q": "Release", "mode": "fts", "lang": "en"})
    page = dashboard.get(search_url).raise_for_status()
    url, form = _form(page)
    assert "q=Release" in url
    doc = html.fromstring(page.text)
    selected_href = next(
        href for a in doc.iter("a") if a.get("aria-current") == "true" and "artifact=" in (href := a.get("href") or "")
    )
    selected_id = next(
        part.split("=", 1)[1] for part in selected_href.split("?", 1)[1].split("&") if part.startswith("artifact=")
    )
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{selected_id}"
    _replace_tags(dashboard, path, ["Concurrent"])

    conflict = dashboard.post(url, data=form, headers=ORIGIN)
    assert conflict.status_code == 200 and "tags changed" in conflict.text
    conflict_doc = html.fromstring(conflict.text)
    reload_href = next(
        href
        for a in conflict_doc.iter("a")
        if "".join(str(part) for part in a.itertext()).strip() == "Reload" and (href := a.get("href"))
    )
    assert "q=Release" in reload_href and "startup_error=" not in reload_href
    assert dashboard.get(reload_href).status_code == 200
    next_href = next(href for a in conflict_doc.iter("a") if "notes_page=2" in (href := a.get("href") or ""))
    assert "q=Release" in next_href and "startup_error=" not in next_href
    page2 = dashboard.get(next_href)
    assert page2.status_code == 200 and "Release checklist" in page2.text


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
    assert "maximum number of tags" in rejected.text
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
            # Arriving at the redirected conflict URL cleans startup_error so browser reload clears the banner.
            first.goto(detail + "&startup_error=conflict")
            playwright.expect(panel.get_by_role("alert")).to_contain_text("tags changed")
            assert "startup_error=" not in first.url
            first.reload()
            playwright.expect(panel.get_by_text("Remove from startup")).to_be_visible()
            playwright.expect(panel.get_by_role("alert")).not_to_be_visible()
            first.set_viewport_size({"width": 390, "height": 844})
            first.reload()
            panel.get_by_text("Remove from startup").click()
            panel.get_by_text("Confirm removal").click()
            playwright.expect(panel.get_by_text("Not selected")).to_be_visible()
            tags = dashboard.get(path + "/tags", headers={"Authorization": f"Bearer {token}"})
            assert tags.json()["tags"] == ORDINARY
        finally:
            browser.close()
