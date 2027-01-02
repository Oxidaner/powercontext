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

"""Exercise explicit Dashboard preparation, receipt integrity, and navigation guards."""

from __future__ import annotations

import hashlib
from typing import Any

import httpx
import pytest

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.context_preview import is_assembly_entry_limit_error
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

QUESTION = "How do we release this project?"
PREVIEW = "/dashboard/context-preview"
ORIGIN = "http://testserver"


@pytest.fixture
def preparations(monkeypatch):
    requests: list[tuple[str, Any]] = []
    send = DashboardAPI.send

    async def record(self, method, path, payload=None, headers=None):
        if path == "/v1/context/prepare":
            requests.append((method, payload))
        return await send(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", record)
    return requests


def test_preview_only_prepares_valid_same_origin_submissions(dashboard, preparations):
    scope = create_scope(dashboard, "Preview permissions")["scope_id"]
    for lang, snippet in (
        ("zh", "可能会执行检索、产生模型调用费用并创建诊断记录"),
        ("en", "incur model usage charges and create diagnostic records"),
    ):
        page = dashboard.get(PREVIEW, params={"scope": scope, "lang": lang})
        assert page.status_code == 200 and snippet in page.text
    request = {
        "scope_id": scope,
        "query": QUESTION,
        "max_bytes": 32768,
        "families": ["topic-memory", "profile", "experience", "memory"],
    }
    assert dashboard.post(PREVIEW, json=request).status_code == 403
    assert dashboard.post(PREVIEW, json=request, headers={"Origin": "https://other.example"}).status_code == 403
    headers = {"Origin": ORIGIN}
    for invalid in (
        {"query": " \n"},
        {"query": "q" * 8193},
        {"families": []},
        {"families": ["code"]},
        {"families": ["atomic-memory"]},
        {"families": ["memory", "memory"]},
        {"max_bytes": 511},
        {"max_bytes": 32769},
        {"max_bytes": 512.5},
        {"include_receipt": False},
    ):
        resp = dashboard.post(PREVIEW, json=request | invalid, headers=headers)
        assert resp.status_code == 422
        assert QUESTION not in resp.text
    assert not preparations

    # Sign in using only the Dashboard session cookie and verify login redirects back to context-preview.
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    unauth = dashboard.get(PREVIEW, params={"scope": scope, "lang": "en"})
    assert unauth.status_code == 401
    assert f"value=&quot;/dashboard/context-preview?scope={scope}" in unauth.text or PREVIEW in unauth.text
    signed_in = dashboard.post(
        "/dashboard/session",
        data={"token": token, "next": f"{PREVIEW}?scope={scope}&lang=en"},
        headers=headers,
        follow_redirects=False,
    )
    assert signed_in.status_code == 303
    assert signed_in.headers["location"] == f"{PREVIEW}?scope={scope}&lang=en"
    page_after_login = dashboard.get(signed_in.headers["location"])
    assert page_after_login.status_code == 200
    assert token not in page_after_login.text

    response = dashboard.post(PREVIEW, json=request, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["status"] == "empty"
    assert body["content"] is None
    assert body["receipt"]["no_matches"] is True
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


def test_preview_enforces_scope_permissions(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Private scope")["scope_id"]
    viewer = PrincipalRef(type="user", id="unrelated-viewer")
    monkeypatch.setattr(dashboard.app.state.authentication_provider, "_principal", viewer)
    response = dashboard.post(
        PREVIEW,
        headers={"Origin": ORIGIN},
        json={"scope_id": scope, "query": QUESTION, "max_bytes": 4096, "families": ["memory"]},
    )
    assert response.status_code == 403 and not response.content


@pytest.mark.parametrize(
    ("cap", "families", "expected_limits"),
    [
        (1, ["memory"], [("memory", 1)]),
        (2, ["memory"], [("memory", 2)]),
        (2, ["memory", "experience"], [("memory", 1), ("experience", 1)]),
        (
            4,
            ["memory", "experience", "profile", "topic-memory"],
            [("memory", 1), ("experience", 1), ("profile", 1), ("topic-memory", 1)],
        ),
        (8, ["memory", "experience"], [("memory", 2), ("experience", 1)]),
    ],
)
def test_preview_respects_configured_assembly_entry_limit(
    dashboard, preparations, monkeypatch, cap, families, expected_limits
):
    scope = create_scope(dashboard, f"Cap {cap}")["scope_id"]
    monkeypatch.setattr(dashboard.app.state.application, "context_assembly_max_entries", cap)
    response = dashboard.post(
        PREVIEW,
        headers={"Origin": ORIGIN},
        json={"scope_id": scope, "query": QUESTION, "max_bytes": 4096, "families": families},
    )
    assert response.status_code == 200, response.text
    assert len(preparations) == 1
    sections = preparations[0][1]["assembly"]["sections"]
    assert [(item["family"], item["limit"]) for item in sections] == expected_limits


def test_preview_rejects_selection_exceeding_configured_entry_limit(dashboard, preparations, monkeypatch):
    scope = create_scope(dashboard, "Over cap")["scope_id"]
    monkeypatch.setattr(dashboard.app.state.application, "context_assembly_max_entries", 1)
    response = dashboard.post(
        PREVIEW,
        headers={"Origin": ORIGIN},
        json={"scope_id": scope, "query": QUESTION, "max_bytes": 4096, "families": ["memory", "experience"]},
    )
    assert response.status_code == 422
    assert response.json() == {"error": "context_assembly_entry_limit", "max_entries": 1}
    assert not preparations


def test_preview_maps_core_assembly_entry_limit_envelope_to_actionable_422(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Core envelope")["scope_id"]
    wrapped = {
        "error": {
            "code": "invalid_request",
            "message": "The request is invalid.",
            "details": {"reason": "context-assembly-entry-limit"},
        }
    }
    assert is_assembly_entry_limit_error(httpx.Response(422, json=wrapped))
    assert is_assembly_entry_limit_error(
        httpx.Response(422, json={"details": {"reason": "context-assembly-entry-limit"}})
    )
    assert not is_assembly_entry_limit_error(httpx.Response(422, json={"error": {"code": "invalid_request"}}))

    async def fake_send(_self, _method, _path, _payload=None, _headers=None):
        return httpx.Response(422, json=wrapped)

    monkeypatch.setattr(DashboardAPI, "send", fake_send)
    response = dashboard.post(
        PREVIEW,
        headers={"Origin": ORIGIN},
        json={"scope_id": scope, "query": QUESTION, "max_bytes": 4096, "families": ["memory"]},
    )
    assert response.status_code == 422
    assert response.json() == {"error": "context_assembly_entry_limit", "max_entries": None}


@pytest.mark.parametrize(
    ("outcome", "expected_no_matches"), [("completed", True), ("not_run", False), ("failed", False)]
)
def test_preview_no_matches_requires_completed_search_evidence(dashboard, monkeypatch, outcome, expected_no_matches):
    scope = create_scope(dashboard, f"No match {outcome}")["scope_id"]

    async def fake_send(_self, _method, _path, _payload=None, _headers=None):
        return httpx.Response(
            200,
            json={
                "status": "empty",
                "content": None,
                "content_bytes": 0,
                "receipt": {
                    "query_digest": "sha256:hidden",
                    "used_bytes": 0,
                    "content_digest": None,
                    "selected": [],
                    "omitted": [{"family": "atomic-memory", "reason": "not_retrieved", "count": 1}],
                    "retrieval": {"searches": [{"family": "atomic-memory", "outcome": outcome}]},
                },
            },
        )

    monkeypatch.setattr(DashboardAPI, "send", fake_send)
    response = dashboard.post(
        PREVIEW,
        headers={"Origin": ORIGIN},
        json={"scope_id": scope, "query": QUESTION, "max_bytes": 4096, "families": ["memory"]},
    )
    assert response.status_code == 200
    assert "sha256:hidden" not in response.text
    assert response.json()["receipt"]["no_matches"] is expected_no_matches


def test_preview_preserves_text_when_receipt_missing_or_invalid(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Receipt resilience")["scope_id"]
    exact_text = " \t发布说明 🚀 <script>\r\n\n "
    actual_bytes = len(exact_text.encode("utf-8"))
    digest = "sha256:" + hashlib.sha256(exact_text.encode("utf-8")).hexdigest()

    responses = iter([
        {"status": "ready", "content": exact_text, "content_bytes": actual_bytes},
        {
            "status": "ready",
            "content": exact_text,
            "content_bytes": actual_bytes,
            "receipt": {
                "used_bytes": actual_bytes,
                "content_digest": "sha256:wrong",
                "selected": [],
                "omitted": [],
            },
        },
        {
            "status": "ready",
            "content": exact_text,
            "content_bytes": actual_bytes,
            "receipt": {
                "used_bytes": actual_bytes + 1,
                "content_digest": digest,
                "selected": [],
                "omitted": [],
            },
        },
    ])

    async def fake_send(_self, _method, _path, _payload=None, _headers=None):
        return httpx.Response(200, json=next(responses))

    monkeypatch.setattr(DashboardAPI, "send", fake_send)
    missing = dashboard.post(
        PREVIEW,
        headers={"Origin": ORIGIN},
        json={"scope_id": scope, "query": QUESTION, "max_bytes": 4096, "families": ["memory"]},
    ).json()
    assert missing == {
        "status": "ready",
        "content": exact_text,
        "content_bytes": actual_bytes,
        "receipt": None,
        "receipt_invalid": False,
    }
    for _ in range(2):
        invalid = dashboard.post(
            PREVIEW,
            headers={"Origin": ORIGIN},
            json={"scope_id": scope, "query": QUESTION, "max_bytes": 4096, "families": ["memory"]},
        ).json()
        assert invalid["content"] == exact_text
        assert invalid["receipt"] is None
        assert invalid["receipt_invalid"] is True


@pytest.fixture(scope="module")
def _browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def browser_page(dashboard, _browser):
    page = _browser.new_page()
    page.set_default_timeout(5000)
    errors: list[Any] = []
    page.on("pageerror", lambda error: errors.append(error))
    page.add_init_script(
        "Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => {window.copied = text; }}})"
    )
    _route_dashboard_browser(page, dashboard)
    try:
        yield page
        assert not errors
    finally:
        page.close()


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
    text = page.locator("#main [data-text]")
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
            page.locator("[data-copy-status]").get_by_text("Copied").wait_for()
            assert page.evaluate("window.copied") == content
        else:
            assert prepared["status"] == "empty" and page.locator("[data-copy]").is_disabled()
            status_text = page.locator("[data-status]").inner_text()
            assert "no_fitting_truncation" in status_text or "below_min_bytes" in status_text
        for item in prepared["receipt"]["selected"]:
            row = page.locator("[data-selected] tr").filter(has_text=item["artifact_id"])
            assert row.locator("td").all_text_contents() == [
                item["family"],
                item["scope_id"],
                f"{item['artifact_id']} @{item['revision']}",
                f"{item['rendered_bytes']} B",
                "Truncated" if item["truncated"] else "Complete",
            ]
        for group in prepared["receipt"]["omitted"]:
            row = page.locator("[data-omitted] tr").filter(has_text=group["family"])
            cells = row.locator("td").all_text_contents()
            assert group["reason"] in cells[1]
            expected_count = "—" if group["reason"] == "not_retrieved" else str(group["count"])
            assert cells[2] == expected_count


def test_preview_validation_entry_cap_receipt_states_and_failures(dashboard, browser_page, monkeypatch):
    scope = create_scope(dashboard, "Preview inputs")["scope_id"]
    monkeypatch.setattr(dashboard.app.state.application, "context_assembly_max_entries", 2)
    page = browser_page
    requests: list[Any] = []
    content = "  <b>发布</b> 🚀\r\n\n  rollback  \n"
    responses = [
        (
            200,
            {
                "status": "ready",
                "content": content,
                "content_bytes": len(content.encode()),
                "receipt": None,
                "receipt_invalid": False,
            },
        ),
        (
            200,
            {
                "status": "ready",
                "content": content,
                "content_bytes": len(content.encode()),
                "receipt": None,
                "receipt_invalid": True,
            },
        ),
        (
            200,
            {
                "status": "empty",
                "content": None,
                "content_bytes": 0,
                "receipt": {
                    "selected": [],
                    "omitted": [
                        {"family": "atomic-memory", "reason": "no_fitting_truncation", "count": 2},
                        {"family": "profile", "reason": "not_retrieved", "count": 1},
                    ],
                    "budget_omission_reasons": ["no_fitting_truncation"],
                    "no_matches": False,
                },
                "receipt_invalid": False,
            },
        ),
        (
            200,
            {
                "status": "empty",
                "content": None,
                "content_bytes": 0,
                "receipt": {
                    "selected": [],
                    "omitted": [
                        {"family": "profile", "reason": "not_retrieved", "count": 1},
                        {"family": "topic-memory", "reason": "not_retrieved", "count": 1},
                    ],
                    "budget_omission_reasons": [],
                    "no_matches": True,
                },
                "receipt_invalid": False,
            },
        ),
        (200, {"status": "empty", "content": None, "content_bytes": 0, "receipt": None, "receipt_invalid": False}),
        (422, {"error": "context_assembly_entry_limit", "max_entries": None}),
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

    # Selecting 3 families when Server cap is 2 must stop locally before sending any request.
    question.fill(QUESTION)
    budget.fill("32768")
    page.get_by_label("Atomic Memory").check()
    page.get_by_label("Profile", exact=True).check()
    page.get_by_label("Topic Memory").check()
    submit.click()
    assert page.locator("#family-limit-error").is_visible()
    assert "2" in page.locator("#family-limit-error").inner_text()
    assert not requests

    # Reduce to 2 families -> valid submission.
    page.get_by_label("Atomic Memory").uncheck()
    submit.click()
    page.locator("[data-no-receipt]").wait_for()
    assert requests == [
        {"scope_id": scope, "query": QUESTION, "families": ["profile", "topic-memory"], "max_bytes": 32768}
    ]
    assert page.locator("[data-receipt]").is_hidden()
    assert page.locator("#main [data-text]").text_content() == content
    page.get_by_role("button", name="Copy text").click()
    assert page.evaluate("window.copied") == content

    # Invalid receipt still displays exact text and allows exact copying.
    submit.click()
    page.locator("[data-invalid-receipt]").wait_for()
    assert page.locator("[data-receipt]").is_hidden()
    assert page.locator("#main [data-text]").text_content() == content
    page.get_by_role("button", name="Copy text").click()
    assert page.evaluate("window.copied") == content

    # Mixed empty receipt: explains budget omission AND omits placeholder count for not_retrieved while keeping count 2.
    submit.click()
    page.locator("[data-receipt]").wait_for()
    assert "no_fitting_truncation" in page.locator("[data-status]").inner_text()
    omitted_rows = [row.locator("td").all_text_contents() for row in page.locator("[data-omitted] tr").all()]
    assert (
        omitted_rows[0][0] == "atomic-memory"
        and "no_fitting_truncation" in omitted_rows[0][1]
        and omitted_rows[0][2] == "2"
    )
    assert omitted_rows[1][0] == "profile" and "not_retrieved" in omitted_rows[1][1] and omitted_rows[1][2] == "—"

    # Confirmed no matches, unknown empty cause (no receipt), server-side 422 entry limit, 403 denied, 503 failure.
    for expected in ("No matching context", "No context was returned."):
        submit.click()
        page.locator("[data-status]").get_by_text(expected, exact=False).wait_for()
        assert page.locator("[data-copy]").is_disabled()
    submit.click()
    page.locator("#family-limit-error").wait_for()
    assert "Select fewer types" in page.locator("#family-limit-error").inner_text()
    for expected in ("Access denied", "Context preparation failed"):
        submit.click()
        page.locator("[data-status]").get_by_text(expected, exact=False).wait_for()
        assert page.locator("[data-copy]").is_disabled()
    assert len(requests) == 8


def test_preview_guards_first_edit_race_superseded_responses_and_scope_switch(dashboard, browser_page):
    first = create_scope(dashboard, "Release scope")["scope_id"]
    second = create_scope(dashboard, "Another scope")["scope_id"]
    page = browser_page
    pending = []
    page.route(ORIGIN + PREVIEW, lambda route: pending.append(route))
    page.goto(f"{ORIGIN}{PREVIEW}?scope={first}&lang=en")
    question = page.get_by_label("Question")
    submit = page.get_by_role("button", name="Prepare preview")
    budget = page.get_by_label("Byte budget")

    # First-request edit race: editing while the VERY FIRST request is pending invalidates it and re-enables Submit.
    question.fill(QUESTION)
    with page.expect_request(ORIGIN + PREVIEW):
        submit.click()
    assert submit.is_disabled()
    budget.fill("512")
    assert not submit.is_disabled()
    pending.pop().fulfill(
        json={
            "status": "ready",
            "content": "stale first",
            "content_bytes": 11,
            "receipt": None,
            "receipt_invalid": False,
        }
    )
    page.wait_for_timeout(150)
    assert page.locator("#main [data-text]").is_hidden()
    assert page.locator("[data-copy]").is_disabled()

    # Superseded request cannot overwrite a newer result.
    page.get_by_label("Experience", exact=True).check()
    for query in (QUESTION, "rollback"):
        question.fill(query)
        with page.expect_request(ORIGIN + PREVIEW):
            submit.click()
        assert submit.is_disabled()
    receipt = {
        "selected": [
            {
                "family": "experience",
                "scope_id": "reference",
                "artifact_id": "rollback",
                "revision": 17,
                "rendered_bytes": 3,
                "truncated": True,
            }
        ],
        "omitted": [{"family": "atomic-memory", "reason": "below_min_bytes", "count": 3}],
        "budget_omission_reasons": ["below_min_bytes"],
        "no_matches": False,
    }
    pending.pop().fulfill(
        json={"status": "ready", "content": "new", "content_bytes": 3, "receipt": receipt, "receipt_invalid": False}
    )
    page.locator("#main [data-text]").wait_for()
    pending.pop().fulfill(
        json={"status": "ready", "content": "old", "content_bytes": 3, "receipt": None, "receipt_invalid": False}
    )
    page.wait_for_timeout(150)
    assert page.locator("#main [data-text]").text_content() == "new"
    assert page.locator("[data-selected] td").all_text_contents() == [
        "experience",
        "reference",
        "rollback @17",
        "3 B",
        "Truncated",
    ]
    omitted_cells = page.locator("[data-omitted] td").all_text_contents()
    assert omitted_cells[0] == "atomic-memory"
    assert "Insufficient remaining bytes" in omitted_cells[1] and "below_min_bytes" in omitted_cells[1]
    assert omitted_cells[2] == "3"

    # Scope switch resets form and ignores late response from the old Scope.
    question.fill(QUESTION)
    with page.expect_request(ORIGIN + PREVIEW):
        submit.click()
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Another scope")
    page.locator(f'.scope-picker .option[data-value="{second}"]').click()
    page.wait_for_url(f"**scope={second}*")
    pending.pop().fulfill(
        json={
            "status": "ready",
            "content": "other scope",
            "content_bytes": 11,
            "receipt": None,
            "receipt_invalid": False,
        }
    )
    page.wait_for_timeout(150)
    assert question.input_value() == "" and budget.input_value() == "4096"
    assert not page.get_by_label("Experience", exact=True).is_checked()
    assert page.locator("#main [data-text]").text_content() == ""
    assert page.locator("[data-copy]").is_disabled()


def test_preview_guards_delayed_scope_switch_history_races_and_picker_401(dashboard, browser_page):
    scope_a = create_scope(dashboard, "Alpha scope")["scope_id"]
    scope_b = create_scope(dashboard, "Beta scope")["scope_id"]
    scope_c = create_scope(dashboard, "Gamma scope")["scope_id"]
    page = browser_page

    held_gets: list[Any] = []
    preview_requests: list[Any] = []
    pending_previews: list[Any] = []
    fail_scope_options = False
    hold_next_get_for: str | None = None
    fail_next_get_for: str | None = None

    def intercept(route):
        nonlocal hold_next_get_for, fail_next_get_for
        url = route.request.url
        if route.request.method == "POST" and url == ORIGIN + PREVIEW:
            preview_requests.append(route.request.post_data_json)
            pending_previews.append(route)
            return
        if fail_scope_options and "/dashboard/scope-options?" in url:
            route.fulfill(status=401, body="")
            return
        if route.request.method == "GET" and PREVIEW in url:
            if fail_next_get_for and f"scope={fail_next_get_for}" in url:
                fail_next_get_for = None
                route.fulfill(status=503, content_type="text/plain", body="unavailable")
                return
            if hold_next_get_for and f"scope={hold_next_get_for}" in url:
                hold_next_get_for = None
                held_gets.append(route)
                return
        route.fallback()

    page.route(f"{ORIGIN}/**", intercept)
    page.goto(f"{ORIGIN}{PREVIEW}?scope={scope_a}&lang=en")

    # 1. Delayed Scope switch A -> B: typing while B is loading keeps Submit disabled (0 requests to A).
    hold_next_get_for = scope_b
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Beta scope")
    page.locator(f'.scope-picker .option[data-value="{scope_b}"]').click()
    page.wait_for_timeout(150)
    assert len(held_gets) == 1
    page.get_by_label("Question").fill("draft during switch")
    assert page.locator("[data-preview-submit]").is_disabled()
    assert not preview_requests

    # 2. Replace B with C while B is in flight: replacement GET and next preview target C, not A!
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Gamma scope")
    page.locator(f'.scope-picker .option[data-value="{scope_c}"]').click()
    page.wait_for_url(f"**scope={scope_c}*")
    held_gets.pop().fallback()
    page.wait_for_timeout(150)
    assert page.locator("[data-preview-form]").get_attribute("data-scope") == scope_c
    page.get_by_label("Question").fill("gamma question")
    page.locator("[data-preview-submit]").click()
    assert len(preview_requests) == 1 and preview_requests[-1]["scope_id"] == scope_c
    pending_previews.pop().fulfill(
        json={
            "status": "ready",
            "content": "gamma text",
            "content_bytes": 10,
            "receipt": None,
            "receipt_invalid": False,
        }
    )
    page.locator("#main [data-text]").wait_for()

    # 3. Back -> Forward race: hold Back (A), go Forward (C), type draft in C, release A -> C's draft & scope survive!
    hold_next_get_for = scope_a
    page.go_back()
    page.wait_for_timeout(150)
    assert len(held_gets) == 1
    page.go_forward()
    page.wait_for_url(f"**scope={scope_c}*")
    page.locator("[data-preview-form]").wait_for()
    page.get_by_label("Question").fill("keep C draft")
    held_gets.pop().fallback()
    page.wait_for_timeout(200)
    assert page.locator("[data-preview-form]").get_attribute("data-scope") == scope_c
    assert page.get_by_label("Question").input_value() == "keep C draft"

    # 4. Picker-then-Back race: select B (hold B), press Back (loads A), type draft in A, release B -> A survives!
    hold_next_get_for = scope_b
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Beta scope")
    page.locator(f'.scope-picker .option[data-value="{scope_b}"]').click()
    page.wait_for_timeout(150)
    assert len(held_gets) == 1
    page.go_back()
    page.wait_for_url(f"**scope={scope_a}*")
    page.locator("[data-preview-form]").wait_for()
    page.get_by_label("Question").fill("keep A draft")
    held_gets.pop().fallback()
    page.wait_for_timeout(200)
    assert f"scope={scope_a}" in page.url
    assert page.locator("[data-preview-form]").get_attribute("data-scope") == scope_a
    assert page.get_by_label("Question").input_value() == "keep A draft"

    # 5a. Picker 401 clears an ALREADY-DISPLAYED result and disables Copy immediately.
    page.locator("[data-preview-submit]").click()
    assert len(pending_previews) == 1
    assert preview_requests[-1]["scope_id"] == scope_a
    pending_previews.pop().fulfill(
        json={
            "status": "ready",
            "content": "sensitive text",
            "content_bytes": 14,
            "receipt": None,
            "receipt_invalid": False,
        }
    )
    page.locator("#main [data-text]").wait_for()
    assert not page.locator("[data-copy]").is_disabled()
    fail_scope_options = True
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Alpha")
    page.locator("[data-status]").get_by_text("Access denied", exact=False).wait_for()
    assert page.locator("#main [data-text]").is_hidden()
    assert page.locator("[data-copy]").is_disabled()

    # 5b. Picker 401 ALSO invalidates an in-flight pending preview so releasing it cannot leak content.
    fail_scope_options = False
    page.get_by_label("Question").fill("second query")
    page.locator("[data-preview-submit]").click()
    assert len(pending_previews) == 1
    fail_scope_options = True
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Beta")
    page.locator("[data-status]").get_by_text("Access denied", exact=False).wait_for()
    pending_previews.pop().fulfill(
        json={
            "status": "ready",
            "content": "post-401 leak",
            "content_bytes": 13,
            "receipt": None,
            "receipt_invalid": False,
        }
    )
    page.wait_for_timeout(150)
    assert page.locator("#main [data-text]").is_hidden()
    assert page.locator("[data-copy]").is_disabled()

    # 6. Failed Scope switch (503) reverts picker to A and re-enables Submit for A.
    fail_scope_options = False
    page.goto(f"{ORIGIN}{PREVIEW}?scope={scope_a}&lang=en")
    fail_next_get_for = scope_b
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Beta scope")
    page.locator(f'.scope-picker .option[data-value="{scope_b}"]').click()
    page.locator("[data-scope-switch-error]").wait_for()
    assert not page.locator("[data-preview-submit]").is_disabled()

    # 7. Failed Back restore (503): URL shows A while DOM still has B -> Submit stays disabled for B!
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Beta scope")
    page.locator(f'.scope-picker .option[data-value="{scope_b}"]').click()
    page.wait_for_url(f"**scope={scope_b}*")
    fail_next_get_for = scope_a
    page.go_back()
    page.wait_for_url(f"**scope={scope_a}*")
    page.wait_for_timeout(200)
    assert page.locator("[data-preview-submit]").is_disabled()
    page.get_by_label("Question").fill("should not submit to B")
    assert page.locator("[data-preview-submit]").is_disabled()
