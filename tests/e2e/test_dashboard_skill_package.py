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

from __future__ import annotations

import base64
import hashlib
import io
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient
from lxml import html

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import DashboardConfig, McpConfig, ServerSettings
from tests.e2e.test_standard_skill_lifecycle import _approve, _propose_package
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

ORIGIN = {"Origin": "http://testserver"}
REFERENCE = "references/发布/检查表.md"
SCRIPT = "scripts/发布/检查.sh"


def _publish(client: TestClient, scope: str, marker: Path, target: dict[str, Any] | None = None) -> dict[str, Any]:
    files = {
        "SKILL.md": b"---\nname: release-check\ndescription: Check a release.\n---\n\nReview the checklist.\n",
        REFERENCE: "核对清单。".encode(),
    }
    if target:
        files[SCRIPT] = f"#!/bin/sh\ntouch '{marker}'\n".encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, content in files.items():
            entry = zipfile.ZipInfo(path)
            entry.external_attr = (0o100755 if path == SCRIPT else 0o100644) << 16
            archive.writestr(entry, content)
    candidate = _propose_package(client, scope, buffer.getvalue(), target=target)
    return _approve(client, scope, candidate)["result_artifact"]


def _detail(scope: str, ref: dict[str, Any], language: str = "en") -> str:
    query = {"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": language}
    return "/dashboard/skill?" + urlencode(query)


def test_package_preview_and_exact_download_with_dashboard_cookie(dashboard: TestClient, tmp_path: Path) -> None:
    scope = create_scope(dashboard, "Release checks")["scope_id"]
    marker = tmp_path / "executed"
    first = _publish(dashboard, scope, marker)
    second = _publish(dashboard, scope, marker, first)
    expected = []
    for ref in (second, first):
        payload = {"scope_id": scope, "artifact": ref}
        manifest = dashboard.post("/v1/skill/package/manifest", json=payload).json()
        stored = dashboard.post("/v1/skill/package/download", json=payload).json()
        expected.append((ref, manifest, base64.b64decode(stored["archive_base64"])))

    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    dashboard.post("/dashboard/session", data={"token": token}, headers=ORIGIN)
    for ref, manifest, stored_bytes in expected:
        page = dashboard.get(_detail(scope, ref))
        assert page.status_code == 200
        assert token not in page.text and "touch '" not in page.text and "核对清单。" not in page.text
        document: Any = html.fromstring(page.text)
        panel = document.get_element_by_id("skill-package")
        package = manifest["package"]
        assert f"Package files · Revision {ref['revision']}" in panel.text_content()
        assert f"Files: {package['file_count']}" in panel.text_content()
        assert f"ZIP: {package['archive_size']} B" in panel.text_content()
        assert f"Unpacked: {package['uncompressed_size']} B" in panel.text_content()
        assert "References ·" in panel.text_content()
        assert ("Scripts ·" in panel.text_content()) == (ref == second)
        rows = {row.xpath("string(code)"): row.text_content() for row in panel.iter("li")}
        assert set(rows) == {"SKILL.md", REFERENCE} | ({SCRIPT} if ref == second else set())
        for entry in manifest["files"]:
            assert f"{entry['size']} B" in rows[entry["path"]]
            assert ("Executable" if entry["executable"] else "Not executable") in rows[entry["path"]]
        url = panel.xpath(".//button/@data-download")[0]
        response = dashboard.post(url, headers=ORIGIN)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert f"skill-r{ref['revision']}.zip" in response.headers["content-disposition"]
        assert response.content == stored_bytes
        assert len(response.content) == package["archive_size"]
        assert hashlib.sha256(response.content).hexdigest() == package["archive_digest"]
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert set(archive.namelist()) == set(rows)
        assert dashboard.post(url, headers={"Origin": "https://other.test"}).status_code == 403
        assert dashboard.post(url + "&revision=2", headers=ORIGIN).status_code == 422
        assert dashboard.post(url.replace("revision=", "missing="), headers=ORIGIN).status_code == 422
    assert "下载 ZIP" in dashboard.get(_detail(scope, second, "zh")).text
    missing = dashboard.get(_detail(scope, {**second, "revision": 99}))
    assert missing.status_code == 404 and REFERENCE not in missing.text
    assert not marker.exists()


def test_manifest_failure_and_corrupt_download_never_return_an_attachment(tmp_path: Path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'packages.db'}"),
            dashboard=DashboardConfig(enabled=True),
            mcp=McpConfig(enabled=False),
        )
    )
    faults: dict[str, Response] = {}

    @app.middleware("http")
    async def package_responses(request: Request, call_next):
        if request.url.path in faults:
            return faults[request.url.path]
        return await call_next(request)

    with TestClient(app) as client:
        scope = create_scope(client, "Verify ZIP")["scope_id"]
        ref = _publish(client, scope, tmp_path / "executed")
        payload = {"scope_id": scope, "artifact": ref}
        manifest_path = "/v1/skill/package/manifest"
        download_path = "/v1/skill/package/download"
        manifest = client.post(manifest_path, json=payload).json()
        stored = client.post(download_path, json=payload).json()
        wrong = {**stored["package"], "archive_digest": "0" * 64}
        for status, message in [(403, "do not have access"), (404, "unavailable"), (503, "transferred or verified")]:
            faults[manifest_path] = JSONResponse({}, status_code=status)
            page = client.get(_detail(scope, ref))
            assert message in page.text and "Reload" in page.text and "Review the checklist." in page.text
            assert REFERENCE not in page.text and "/dashboard/skill-download" not in page.text
        faults[manifest_path] = JSONResponse({**manifest, "package": wrong})
        assert REFERENCE not in client.get(_detail(scope, ref)).text
        faults.clear()
        page: Any = html.fromstring(client.get(_detail(scope, ref)).text)
        url = page.xpath("//button/@data-download")[0]
        archive = base64.b64decode(stored["archive_base64"])
        for bad in (
            {**stored, "package": wrong},
            {**stored, "archive_base64": base64.b64encode(archive[:-1]).decode()},
            {**stored, "archive_base64": base64.b64encode(b"X" + archive[1:]).decode()},
            {**stored, "archive_base64": "!"},
            {**stored, "archive_base64": ""},
        ):
            faults[download_path] = JSONResponse(bad)
            response = client.post(url, headers=ORIGIN)
            assert response.status_code == 502
            assert not response.content and "content-disposition" not in response.headers
        faults.clear()
        assert client.post(url, headers=ORIGIN).content == archive


def test_browser_switches_packages_and_cancels_stale_transfers(dashboard: TestClient, tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Release checks")["scope_id"]
    other = create_scope(dashboard, "Other scope")["scope_id"]
    marker = tmp_path / "executed"
    first = _publish(dashboard, scope, marker)
    second = _publish(dashboard, scope, marker, first)
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            errors: list[Any] = []
            downloads: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))
            page.on("download", lambda download: downloads.append(download))
            _route_dashboard_browser(page, dashboard)
            page.goto("http://testserver" + _detail(scope, second))
            panel = page.locator("#skill-package")
            button = panel.get_by_role("button", name="Download ZIP")
            history = page.locator("#revision-history")
            playwright.expect(panel).to_contain_text(SCRIPT)
            history.locator("summary").click()
            history.get_by_role("link", name="Revision 1 · Package files").click()
            playwright.expect(panel).to_contain_text("Package files · Revision 1")
            playwright.expect(panel).not_to_contain_text(SCRIPT)
            with page.expect_download() as saved:
                button.click()
            assert saved.value.suggested_filename == "skill-r1.zip"
            with zipfile.ZipFile(saved.value.path()) as archive:
                assert set(archive.namelist()) == {"SKILL.md", REFERENCE}

            download_route = "**/dashboard/skill-download?*"
            for status, message in [
                (502, "transferred or verified"),
                (404, "unavailable"),
                (403, "do not have access"),
            ]:
                page.route(download_route, lambda route, request, code=status: route.fulfill(status=code), times=1)
                button.click()
                playwright.expect(panel).to_contain_text(message)
                playwright.expect(panel).not_to_contain_text(REFERENCE)
                playwright.expect(button).to_have_count(0)
                panel.get_by_role("link", name="Reload").click()
                playwright.expect(panel).to_contain_text(REFERENCE)
                playwright.expect(panel).not_to_contain_text(SCRIPT)

            delayed: list[Any] = []
            page.route(download_route, lambda route: delayed.append(route), times=1)
            with page.expect_request(download_route):
                button.click()
            history.locator("summary").click()
            history.get_by_role("link", name="Revision 2 · Package files").click()
            playwright.expect(panel).to_contain_text(SCRIPT)
            late = delayed.pop()
            response = dashboard.post(late.request.url, headers=ORIGIN)
            assert response.status_code == 200
            late.fulfill(body=response.content, content_type="application/zip")

            page.route("**/dashboard/skill?*", lambda route: delayed.append(route), times=1)
            history.locator("summary").click()
            with page.expect_request("**/dashboard/skill?*"):
                history.get_by_role("link", name="Revision 1 · Package files").click()
            playwright.expect(panel).not_to_contain_text(SCRIPT)
            page.locator(".scope-picker .ts-control").click()
            page.locator(".scope-picker .dropdown-input").fill("Other scope")
            page.locator(f'.scope-picker .option[data-value="{other}"]').click()
            page.wait_for_url(f"**/dashboard/methods?*scope={other}*")
            late = delayed.pop()
            response = dashboard.get(late.request.url, headers={"HX-Request": "true"})
            assert REFERENCE in response.text
            late.fulfill(body=response.content, content_type="text/html")
            playwright.expect(panel).to_have_count(0)
            playwright.expect(page.locator("body")).not_to_contain_text(REFERENCE)
            assert len(downloads) == 1
            assert not marker.exists()
            assert not errors
        finally:
            browser.close()
