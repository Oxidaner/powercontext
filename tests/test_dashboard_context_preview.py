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

"""Exercise explicit Dashboard preparation and the exact text presented to the user."""

import pytest

from powercontext.server.dashboard.api import DashboardAPI
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

QUESTION = "How do we release this project?"
PREVIEW = "/dashboard/context-preview"
ORIGIN = "http://testserver"


@pytest.fixture
def preparations(monkeypatch):
    requests = []
    send = DashboardAPI.send

    async def record(self, method, path, payload=None, headers=None):
        if path == "/v1/context/prepare":
            requests.append((method, payload))
        return await send(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", record)
    return requests


def test_preview_only_prepares_valid_same_origin_submissions(dashboard, preparations):
    scope = create_scope(dashboard, "Preview permissions")["scope_id"]
    page = dashboard.get(PREVIEW, params={"scope": scope, "lang": "zh"})
    assert page.status_code == 200 and "可能会执行检索、产生模型调用费用并创建诊断记录" in page.text
    request = {
        "scope_id": scope,
        "query": QUESTION,
        "max_bytes": 32768,
        "families": ["topic-memory", "profile", "experience", "memory"],
    }
    assert dashboard.post(PREVIEW, json=request).status_code == 403
    headers = {"Origin": ORIGIN}
    for invalid in (
        {"query": " \n"},
        {"families": []},
        {"families": ["code"]},
        {"max_bytes": 511},
        {"max_bytes": 32769},
        {"max_bytes": 512.5},
    ):
        assert dashboard.post(PREVIEW, json=request | invalid, headers=headers).status_code == 422
    assert not preparations
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    dashboard.post("/dashboard/session", data={"token": token}, headers=headers)
    response = dashboard.post(PREVIEW, json=request, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["status"] == "empty"
    assert preparations == [
        (
            "POST",
            {
                "scope_id": scope,
                "query": QUESTION,
                "max_bytes": 32768,
                "include_receipt": True,
                "assembly": {
                    "format": "markdown",
                    "sections": [
                        {"family": "memory", "limit": 2},
                        {"family": "experience", "limit": 1},
                        {"family": "profile", "limit": 1},
                        {"family": "topic-memory", "limit": 1},
                    ],
                },
            },
        )
    ]


@pytest.fixture
def browser_page(dashboard):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(error))
            page.add_init_script(
                "Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => {"
                "window.copied = text; }}})"
            )
            _route_dashboard_browser(page, dashboard)
            yield page
            assert not errors
        finally:
            browser.close()


def test_preview_compares_actual_service_text_and_receipts(dashboard, preparations, browser_page):
    scope = create_scope(dashboard, "Project releases")["scope_id"]
    for body in (
        "Release this project by tagging the tested commit. 发布 🚀",
        "Project release rollback conventions: " + "Restore the last stable build and verify health. " * 16,
    ):
        saved = dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": body})
        assert saved.status_code == 200, saved.text
    page = browser_page
    page.goto(f"{ORIGIN}/dashboard/home?scope={scope}&lang=en")
    page.get_by_role("link", name="Context preview").click()
    page.get_by_label("Question").fill(QUESTION)
    submit = page.get_by_role("button", name="Prepare preview")
    text = page.locator("#main pre")
    assert not preparations
    for index, budget in enumerate((4096, 512)):
        page.get_by_label("Byte budget").fill(str(budget))
        assert text.is_hidden()
        assert len(preparations) == index
        with page.expect_response(ORIGIN + PREVIEW) as response:
            submit.click()
        prepared = response.value.json()
        page.locator("[data-receipt]").wait_for()
        assert len(preparations) == index + 1
        request = preparations[-1][1]
        assert request["query"] == QUESTION and request["max_bytes"] == budget
        assert request["assembly"]["sections"] == [{"family": "memory", "limit": 2}]
        content = prepared["content"] or ""
        if budget == 4096:
            assert "发布 🚀" in content and "rollback conventions" in content
        assert text.text_content() == content
        assert page.locator("[data-size]").inner_text() == f"{len(content.encode())} / {budget} B (UTF-8)"
        if content:
            page.get_by_role("button", name="Copy text").click()
            assert page.evaluate("window.copied") == content
        else:
            assert prepared["status"] == "empty" and page.locator("[data-copy]").is_disabled()
            assert page.locator("[data-status]").inner_text() == "No context selected"
        for item in prepared["receipt"]["selected"]:
            address = item["artifact_address"]
            ref = address["artifact"]
            row = page.locator("[data-selected] tr").filter(has_text=ref["artifact_id"])
            assert row.locator("td").all_text_contents() == [
                ref["family"],
                address["scope_id"],
                f"{ref['artifact_id']} @{ref['revision']}",
                "Truncated" if item["truncated"] else "Complete",
            ]
        for group in prepared["receipt"]["omitted"]:
            row = page.locator("[data-omitted] tr").filter(has_text=group["family"])
            assert str(group["count"]) in row.inner_text()


def test_preview_validation_missing_receipt_and_failures(dashboard, browser_page):
    scope = create_scope(dashboard, "Preview inputs")["scope_id"]
    page = browser_page
    requests = []
    content = "  <b>发布</b> 🚀\n\n  rollback  \n"
    responses = [
        (200, {"status": "ready", "content": content, "content_bytes": len(content.encode())}),
        (
            200,
            {
                "status": "empty",
                "content": None,
                "content_bytes": 0,
                "receipt": {
                    "selected": [],
                    "omitted": [{"family": "topic-memory", "reason": "not_retrieved", "count": 1}],
                },
            },
        ),
        (403, {}),
        (503, {}),
    ]

    def serve(route):
        requests.append(route.request.post_data_json)
        status, body = responses.pop(0)
        route.fulfill(status=status, json=body)

    page.route(ORIGIN + PREVIEW, serve)
    page.goto(f"{ORIGIN}{PREVIEW}?scope={scope}&lang=en")
    question = page.get_by_label("Question")
    submit = page.get_by_role("button", name="Prepare preview")
    budget = page.get_by_label("Byte budget")
    question.fill("   ")
    page.get_by_label("Atomic Memory").uncheck()
    for invalid in ("511", "32769", "512.5", ""):
        budget.fill(invalid)
        submit.click()
        assert page.locator("#main [role=alert]:visible").count() == 3
    question.fill(QUESTION)
    page.get_by_label("Topic Memory").check()
    page.get_by_label("Profile", exact=True).check()
    budget.fill("32768")
    assert not requests
    submit.click()
    page.get_by_text("No receipt returned.", exact=False).wait_for()
    assert requests == [
        {"scope_id": scope, "query": QUESTION, "families": ["profile", "topic-memory"], "max_bytes": 32768}
    ]
    assert page.locator("[data-receipt]").is_hidden()
    assert page.locator("#main pre").text_content() == content
    page.get_by_role("button", name="Copy text").click()
    assert page.evaluate("window.copied") == content
    page.get_by_label("Experience", exact=True).check()
    assert page.locator("#main pre").is_hidden() and page.locator("[data-copy]").is_disabled()
    assert len(requests) == 1
    for message in ("No matching context", "Access denied", "Context preparation failed"):
        submit.click()
        page.get_by_text(message, exact=False).wait_for()
        assert page.locator("[data-copy]").is_disabled()
    assert len(requests) == 4


def test_preview_ignores_superseded_requests_and_resets_on_scope_change(dashboard, browser_page):
    first = create_scope(dashboard, "Release scope")["scope_id"]
    second = create_scope(dashboard, "Another scope")["scope_id"]
    page = browser_page
    pending = []
    page.route(ORIGIN + PREVIEW, lambda route: pending.append(route))
    page.goto(f"{ORIGIN}{PREVIEW}?scope={first}&lang=en")
    question = page.get_by_label("Question")
    submit = page.get_by_role("button", name="Prepare preview")
    budget = page.get_by_label("Byte budget")
    budget.fill("512")
    page.get_by_label("Experience", exact=True).check()
    for query in (QUESTION, "rollback"):
        question.fill(query)
        with page.expect_request(ORIGIN + PREVIEW):
            submit.click()
        assert submit.is_disabled()
    receipt = {
        "selected": [
            {
                "artifact_address": {
                    "scope_id": "reference",
                    "artifact": {"family": "experience", "artifact_id": "rollback", "revision": 17},
                },
                "truncated": True,
            }
        ],
        "omitted": [{"family": "atomic-memory", "reason": "below_min_bytes", "count": 3}],
    }
    pending.pop().fulfill(json={"status": "ready", "content": "new", "receipt": receipt})
    page.locator("#main pre").wait_for()
    with page.expect_request_finished(lambda request: request.url == ORIGIN + PREVIEW):
        pending.pop().fulfill(json={"status": "ready", "content": "old"})
    assert page.locator("#main pre").text_content() == "new"
    assert page.locator("[data-selected] td").all_text_contents() == [
        "experience",
        "reference",
        "rollback @17",
        "Truncated",
    ]
    assert page.locator("[data-omitted] td").all_text_contents() == [
        "atomic-memory",
        "Insufficient remaining bytes",
        "3",
    ]
    question.fill(QUESTION)
    assert page.locator("#main pre").is_hidden()
    with page.expect_request(ORIGIN + PREVIEW):
        submit.click()
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Another scope")
    page.locator(f'.scope-picker .option[data-value="{second}"]').click()
    page.wait_for_url(f"**scope={second}")
    with page.expect_request_finished(lambda request: request.url == ORIGIN + PREVIEW):
        pending.pop().fulfill(json={"status": "ready", "content": "other scope"})
    assert question.input_value() == "" and budget.input_value() == "4096"
    assert not page.get_by_label("Experience", exact=True).is_checked()
    assert page.locator("#main pre").text_content() == ""
    assert page.locator("[data-copy]").is_disabled()
