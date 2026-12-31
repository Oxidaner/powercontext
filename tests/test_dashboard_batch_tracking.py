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

"""Exercise Atomic Memory batch tracking with the Dashboard and controlled processing observations."""

from datetime import UTC, datetime, timedelta

import pytest

from powercontext.server.dashboard.api import DashboardAPI
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect
STATUS_URL = "**/dashboard/artifact-processing-status?**"


def _progress(cursor, head):
    return {
        "source_cursor": cursor,
        "source_head": head,
        "pending_inputs": cursor < head,
        "target_source_through": None,
    }


@pytest.fixture
def observation(monkeypatch):
    overrides = {"progress": _progress(40, 60)}
    read = DashboardAPI.read

    async def controlled_read(self, path, payload=None):
        value = await read(self, path, payload)
        if "/processing-status?family=atomic-memory" in path:
            value.update(overrides)
        return value

    monkeypatch.setattr(DashboardAPI, "read", controlled_read)
    return overrides


@pytest.fixture
def page(dashboard):
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        errors = []
        try:
            context = browser.new_context()
            context.on("weberror", lambda error: errors.append(error.error))
            _route_dashboard_browser(context, dashboard)
            yield context.new_page()
            assert not errors
        finally:
            browser.close()


def _open(page, scope, language="en"):
    page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang={language}")
    panel = page.locator("[data-artifact-processing]")
    expect(panel.locator("[data-processing-details]")).to_be_visible()
    return panel


def _refresh(panel):
    button = panel.get_by_role("button", name="Refresh status")
    button.click()
    expect(button).to_be_enabled()


def _positions(batch, cursor, target, head):
    expect(batch).to_be_visible()
    expect(batch.locator("dt")).to_have_text(["Current cursor", "Fixed target", "Latest input position"])
    expect(batch.locator("dd")).to_have_text([str(cursor), str(target), str(head)])


def test_batch_target_stays_fixed_until_reset(dashboard, observation, page):
    scope = create_scope(dashboard, "Imported conversations")["scope_id"]
    panel = _open(page, scope)
    panel.get_by_role("button", name="Track up to here").click()
    batch = panel.locator("[data-batch]")
    _positions(batch, 40, 60, 60)
    expect(batch).to_contain_text("has not reached the fixed target")
    expect(batch).not_to_contain_text("Newer inputs")
    expect(batch).to_contain_text("not counts of memories created")

    observation["progress"] = _progress(50, 70)
    _refresh(panel)
    _positions(batch, 50, 60, 70)
    expect(batch).to_contain_text("has not reached the fixed target")
    expect(batch).to_contain_text("Newer inputs have arrived.")
    observation["progress"] = _progress(60, 70)
    _refresh(panel)
    _positions(batch, 60, 60, 70)
    expect(batch).to_contain_text("The original batch is complete. Newer inputs have arrived.")
    panel.get_by_role("button", name="Reset").click()
    _positions(batch, 60, 70, 70)
    expect(batch).to_contain_text("has not reached the fixed target")
    expect(batch).not_to_contain_text("Newer inputs")

    page.route(STATUS_URL, lambda route: route.fulfill(status=503), times=1)
    _refresh(panel)
    _positions(batch, 60, 70, 70)
    expect(batch).to_contain_text("last known result")
    expect(batch).not_to_contain_text("complete")
    expect(panel).to_contain_text("Showing the previous observation.")
    observation["progress"] = _progress(72, 80)
    _refresh(panel)
    _positions(batch, 72, 70, 80)
    expect(batch).to_contain_text("The original batch is complete. Newer inputs have arrived.")
    expect(panel).not_to_contain_text("last known result")


def test_missing_or_inconsistent_readings_cannot_complete_a_batch(dashboard, observation, page):
    scope = create_scope(dashboard, "Incomplete readings")["scope_id"]
    observation["progress"] = None
    panel = _open(page, scope)
    start = panel.get_by_role("button", name="Track up to here")
    expect(start).to_be_disabled()
    observation["progress"] = _progress(40, 60)
    _refresh(panel)
    start.click()
    batch = panel.locator("[data-batch]")
    observation["progress"] = _progress(50, 80)
    _refresh(panel)
    for progress in [None, _progress(90, 85), _progress(60, 70), _progress(49, 81), _progress(-1, 85)]:
        observation["progress"] = progress
        _refresh(panel)
        _positions(batch, 50, 60, 80)
        expect(batch).to_contain_text("last known result")
        expect(batch).not_to_contain_text("complete")
    observation.update(progress=_progress(80, 80), availability={"progress": "unavailable", "dream": "available"})
    _refresh(panel)
    expect(batch).to_contain_text("last known result")
    panel.get_by_role("button", name="Reset").click()
    _positions(batch, 50, 80, 80)
    expect(batch).not_to_contain_text("complete")
    del observation["availability"]
    for field, foreign in [("scope_id", "another-scope"), ("family", "topic-memory")]:
        observation[field] = foreign
        _refresh(panel)
        _positions(batch, 50, 80, 80)
        expect(batch).to_contain_text("last known result")
        expect(panel).to_contain_text("Showing the previous observation.")
        del observation[field]
    _refresh(panel)
    expect(batch).to_contain_text("The original batch is complete.")


def test_unchanged_cursor_preserves_retry_and_failure_evidence(dashboard, observation, page):
    scope = create_scope(dashboard, "Retry observation")["scope_id"]
    panel = _open(page, scope)
    panel.get_by_role("button", name="Track up to here").click()
    _refresh(panel)
    expect(panel.locator("[data-batch]")).to_contain_text("has not reached the fixed target")
    assert "blocked" not in panel.inner_text()
    now = datetime.now(UTC)
    observation.update(
        executor={
            "state": "retry_wait",
            "reason": "retry_backoff",
            "observed_at": now.isoformat(),
            "last_error_code": "storage_lock_contention",
            "last_error_at": now.isoformat(),
            "last_error_stage": "worker",
        },
        executor_expires_at=(now + timedelta(seconds=30)).isoformat(),
        evidence={
            "executor": {
                "origin": "processing_schedule",
                "freshness": "fresh",
                "read_at": now.isoformat(),
                "observed_at": now.isoformat(),
            },
        },
    )
    _refresh(panel)
    expect(panel.get_by_text("Waiting for retry backoff when observed.").first).to_be_visible()
    panel.get_by_role("button", name="View artifact processing details").click()
    drawer = panel.locator("[data-processing-drawer]")
    expect(drawer).to_be_visible()
    expect(drawer).to_contain_text("Last observed failed attempt · Database lock contention")


def test_access_loss_forgets_all_batch_positions(dashboard, observation, page):
    scope = create_scope(dashboard, "Access changes")["scope_id"]
    panel = _open(page, scope)
    for code in (401, 403, 404):
        start = panel.get_by_role("button", name="Track up to here")
        start.click()
        page.route(STATUS_URL, lambda route, _request, status=code: route.fulfill(status=status), times=1)
        _refresh(panel)
        expect(panel).to_contain_text("You cannot read processing status")
        expect(panel.locator("[data-batch]")).to_be_hidden()
        expect(panel.locator("[data-batch] dd")).to_have_text(["", "", ""])
        expect(panel.locator("[data-processing-result]")).to_be_empty()
        expect(start).to_be_disabled()
        observation["progress"] = _progress(0, 0)
        _refresh(panel)
        expect(start).to_be_enabled()
        expect(panel.locator("[data-batch]")).to_be_hidden()


def test_cancel_and_navigation_ignore_late_results(dashboard, observation, page):
    first = create_scope(dashboard, "Batch Alpha")["scope_id"]
    second = create_scope(dashboard, "Batch Beta")["scope_id"]
    panel = _open(page, first)
    start = panel.get_by_role("button", name="Track up to here")
    batch = panel.locator("[data-batch]")
    for action in ("cancel", "switch"):
        start.click()
        observation["progress"] = _progress(65, 75)
        delayed = []
        page.route(STATUS_URL, lambda route, _request, pending=delayed: pending.append(route), times=1)
        with page.expect_request(STATUS_URL):
            panel.get_by_role("button", name="Refresh status").click()
        expect(panel.get_by_role("button", name="Refresh status")).to_be_disabled()
        response = dashboard.get(delayed[0].request.url)
        if action == "cancel":
            panel.get_by_role("button", name="Cancel").click()
        else:
            observation["progress"] = _progress(1, 3)
            page.locator(".scope-picker .ts-control").click()
            page.locator(".scope-picker .dropdown-input").fill("Batch Beta")
            page.locator(f'.scope-picker .option[data-value="{second}"]').click()
            expect(panel).to_have_attribute("data-scope", second)
            expect(start).to_be_enabled()
        delayed[0].fulfill(body=response.content, content_type="text/html")
        expect(panel.get_by_role("button", name="Refresh status")).to_be_enabled()
        expect(batch).to_be_hidden()
        expect(start).to_be_enabled()
        expected = (
            "Consumed through 65; input head is 75." if action == "cancel" else "Consumed through 1; input head is 3."
        )
        expect(panel.get_by_text(expected).first).to_be_visible()
    start.click()
    _positions(batch, 1, 3, 3)
    page.locator('a.nav-link[href*="/dashboard/topics"]').click()
    page.wait_for_url("**/dashboard/topics**")
    expect(start).to_have_count(0)
    page.go_back()
    expect(start).to_be_enabled()
    expect(batch).to_be_hidden()


def test_tabs_track_independent_targets_and_caught_up_completes_immediately(dashboard, page):
    scope = create_scope(dashboard, "Independent tabs")["scope_id"]
    first = _open(page, scope)
    first.get_by_role("button", name="Track up to here").click()
    batch = first.locator("[data-batch]")
    _positions(batch, 0, 0, 0)
    expect(batch).to_contain_text("The original batch is complete.")
    source = dashboard.post(f"/v1/scopes/{scope}/sources", json={"content": "A newly imported conversation."})
    assert source.status_code == 201
    second = _open(page.context.new_page(), scope, "zh")
    second.get_by_role("button", name="跟踪到这里").click()
    expect(second.locator("[data-batch]")).to_contain_text("游标尚未达到固定目标。")
    expect(second.locator("[data-batch] dd")).to_have_text(["0", "1", "1"])
    _refresh(first)
    _positions(batch, 0, 0, 1)
    expect(batch).to_contain_text("The original batch is complete. Newer inputs have arrived.")
    second.get_by_role("button", name="取消").click()
    _positions(batch, 0, 0, 1)
