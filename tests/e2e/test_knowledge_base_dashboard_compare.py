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

"""Compare retrieval modes through the sandboxed Dashboard and the revisioned reader."""

import asyncio

from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE
from tests.e2e.test_knowledge_base_dashboard import dashboard, library, select_library, upload


async def open_retrieval(page, frame, origin, title):
    await page.goto(origin + "/dashboard/plugins/knowledge-base")
    await select_library(frame, title)
    await frame.get_by_role("tab", name="检索测试", exact=True).click()
    return frame.get_by_role("textbox", name="检索问题"), frame.get_by_role("button", name="对比检索", exact=True)


def test_compare_retries_only_the_timed_out_mode_and_keeps_real_hits(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            first = await library(call, "Exact", space)
            second = await library(call, "Synonyms", space)
            await upload(call, tmp_path, first, "restart.md", "Check the backup timestamp before restarting.")
            await upload(call, tmp_path, second, "reboot.md", "Verify the snapshot time before a reboot.")
            question, compare = await open_retrieval(page, frame, origin, "Exact")
            picker = frame.get_by_role("combobox", name="检索知识库")
            await picker.press("ArrowDown")
            await frame.get_by_text("Synonyms", exact=True).last.click()
            await picker.press("Escape")
            requests = []

            async def timeout_once(route):
                body = route.request.post_data_json
                requests.append(body)
                if body["mode"] == "vector" and sum(item["mode"] == "vector" for item in requests) == 1:
                    await route.fulfill(status=504, json={"error": {"message": "Search timeout"}})
                else:
                    await route.continue_()

            await page.route("**/retrieve", timeout_once)
            await question.fill("backup timestamp")
            await question.press("Enter")
            await expect(frame.get_by_role("button", name="定位分块").first).to_be_visible()
            args = {
                "space_scope_id": space,
                "scope_ids": [first["scope_id"], second["scope_id"]],
                "query": "backup timestamp",
            }
            assert requests == [{**args, "mode": "hybrid", "limit": 10}]
            await compare.click()
            full_text = frame.get_by_role("region", name="全文检索")
            hybrid = frame.get_by_role("region", name="混合检索")
            vector = frame.get_by_role("region", name="向量检索")
            await expect(full_text).to_contain_text("Check the backup timestamp")
            await expect(hybrid).to_contain_text("Verify the snapshot time")
            await expect(vector).to_contain_text("Search timeout")
            await expect(hybrid).not_to_contain_text("仅混合检索")
            assert sorted(requests[1:], key=lambda item: item["mode"]) == [
                {**args, "mode": mode, "limit": 5} for mode in ("fts", "hybrid", "vector")
            ]
            await vector.get_by_role("button", name="重试向量检索").click()
            await expect(vector).to_contain_text("reboot.md")
            await expect(full_text).to_contain_text("restart.md")
            await expect(hybrid).to_contain_text("Verify the snapshot time")
            assert requests[4:] == [{**args, "mode": "vector", "limit": 5}]
            await vector.get_by_role("button").filter(has_text="reboot.md").click()
            await expect(frame.locator(".reader-content .markdown-body")).to_contain_text("Verify the snapshot time")

    asyncio.run(scenario())


def test_compare_orders_by_mode_matches_exact_chunks_and_pins_reader_revision(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Ranks", space)
            scope = kb["scope_id"]
            receipt = await upload(call, tmp_path, kb, "guide.md", "# First\n\nPassage A\n\n# Second\n\nPassage B")
            document = receipt["document_id"]
            path = f"/scopes/{scope}/documents/{document}/revisions/1/chunks"
            first, second = (await call("GET", path))["items"]
            ref = {"artifact_id": document, "revision": 1, "scope_id": scope}
            base = {"scope_id": scope, "document": ref, "relative_path": "guide.md", "score": 0.87654}
            hit_a = {**base, "chunk_id": first["chunk_id"], "text": "Passage A"}
            hit_b = {**base, "chunk_id": second["chunk_id"], "text": "Passage B"}
            hit_c = {**hit_b, "document": {**ref, "revision": 99}, "text": "Passage C"}
            ranked = {"fts": [hit_a, hit_b], "vector": [hit_b, hit_c], "hybrid": [hit_b, hit_a]}

            async def ranks(route):
                await route.fulfill(json={"hits": ranked[route.request.post_data_json["mode"]]})

            await page.route("**/retrieve", ranks)
            question, compare = await open_retrieval(page, frame, origin, "Ranks")
            await question.fill("Passage")
            await compare.click()
            for label, order in (("全文", "AB"), ("向量", "BC"), ("混合", "BA")):
                results = frame.get_by_role("region", name=label + "检索").get_by_role("button")
                await expect(results).to_have_count(2)
                for index, passage in enumerate(order):
                    result = results.nth(index)
                    await expect(result).to_contain_text(f"#{index + 1} · guide.md")
                    await expect(result).to_contain_text(f"Passage {passage}")
                    await expect(result).not_to_contain_text("0.87654")
                    await expect(result).to_contain_text(
                        {
                            "A": "全文 #1 · 混合 #2",
                            "B": "全文 #2 · 向量 #1 · 混合 #1",
                            "C": "仅向量检索",
                        }[passage]
                    )
            edited = await page.context.request.put(
                origin + f"/v1/scopes/{scope}/artifacts/document/{document}",
                headers={"Authorization": f"Bearer {ADMIN_AUTHORIZATION_VALUE}", "If-Match": '"revision:1"'},
                data={"content": {"operation": "edit_chunk", "chunk_id": second["chunk_id"], "text": "New text"}},
            )
            assert edited.ok, await edited.text()
            await frame.get_by_role("region", name="全文检索").get_by_role("button").nth(1).click()
            await expect(frame.get_by_text("v1 · 历史版本", exact=True)).to_be_visible()
            await expect(frame.locator(".reader-content .markdown-body")).to_contain_text("Passage B")
            await frame.get_by_role("button", name="back", exact=True).click()
            async with page.expect_response(
                lambda response: response.url.endswith("/revisions/99/chunks/" + second["chunk_id"])
            ) as missing:
                await frame.get_by_role("button").filter(has_text="Passage C").click()
            assert (await missing.value).status == 404
            await expect(frame.get_by_text("文档版本 v99 或命中的分块已不可用", exact=False)).to_be_visible()
            await expect(frame.locator(".reader-content .markdown-body")).to_have_count(0)

    asyncio.run(scenario())


def test_compare_matches_only_the_same_document_in_the_same_scope_within_top_five(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            first = await library(call, "First", space)
            second = await library(call, "Second", space)
            question, compare = await open_retrieval(page, frame, origin, "First")
            picker = frame.get_by_role("combobox", name="检索知识库")
            await picker.press("ArrowDown")
            await frame.get_by_text("Second", exact=True).last.click()
            await picker.press("Escape")

            def hit(kb, document):
                return {
                    "scope_id": kb["scope_id"],
                    "document": {"artifact_id": document, "revision": 1, "scope_id": kb["scope_id"]},
                    "chunk_id": "chunk",
                    "relative_path": "same.md",
                    "text": "Same text",
                }

            ranked = {
                "fts": [hit(first, "common")],
                "vector": [hit(second, "common")],
                "hybrid": [hit(first, f"doc-{index}") for index in range(5)] + [hit(first, "common")],
            }

            async def ranks(route):
                await route.fulfill(json={"hits": ranked[route.request.post_data_json["mode"]]})

            await page.route("**/retrieve", ranks)
            await question.fill("Same text")
            await compare.click()
            for label, count in (("全文", 1), ("向量", 1), ("混合", 5)):
                results = frame.get_by_role("region", name=label + "检索").get_by_role("button")
                await expect(results).to_have_count(count)
                await expect(results.filter(has_text=f"仅{label}检索")).to_have_count(count)

    asyncio.run(scenario())


def test_compare_requires_a_question_and_one_to_twenty_selected_libraries(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            libraries = [await library(call, f"Library {index:02}", space) for index in range(21)]
            requests = []

            async def empty(route):
                requests.append(route.request.post_data_json)
                await route.fulfill(json={"hits": []})

            await page.route("**/retrieve", empty)
            question, compare = await open_retrieval(page, frame, origin, "Library 00")
            picker = frame.get_by_role("combobox", name="检索知识库")
            await question.fill("   ")
            await expect(compare).to_be_disabled()
            await question.press("Enter")
            await picker.press("Backspace")
            await question.fill("archive")
            await expect(compare).to_be_disabled()
            await question.press("Enter")
            for _ in libraries:
                await picker.press("ArrowDown")
                await picker.press("Enter")
            await picker.press("Escape")
            await expect(compare).to_be_disabled()
            await question.press("Enter")
            await picker.press("Backspace")
            await expect(compare).to_be_enabled()
            await compare.click()
            await expect(frame.get_by_text("没有匹配结果", exact=True)).to_have_count(3)
            assert len(requests) == 3
            selected = requests[0]["scope_ids"]
            assert len(set(selected)) == 20
            assert set(selected) < {kb["scope_id"] for kb in libraries}
            assert all(request["scope_ids"] == selected for request in requests)
            await picker.press("Backspace")
            await expect(frame.get_by_text("没有匹配结果", exact=True)).to_have_count(0)
            await expect(frame.get_by_text("请重新检索", exact=False)).to_be_visible()

    asyncio.run(scenario())


def test_compare_ignores_superseded_results_and_clears_all_on_access_denial(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Scope", space)
            question, compare = await open_retrieval(page, frame, origin, "Scope")
            hit = {
                "scope_id": kb["scope_id"],
                "document": {"artifact_id": "document", "revision": 1},
                "chunk_id": "chunk",
                "relative_path": "guide.md",
                "text": "Visible passage",
            }
            pending = asyncio.Queue()

            async def intercept(route):
                mode = route.request.post_data_json["mode"]
                if mode == "fts":
                    await route.fulfill(json={"hits": [hit]})
                elif mode == "hybrid":
                    await route.fulfill(json={"hits": []})
                else:
                    await pending.put(route)

            await page.route("**/retrieve", intercept)
            await question.fill("first")
            await compare.click()
            stale = await asyncio.wait_for(pending.get(), 5)
            visible = frame.get_by_role("button").filter(has_text="Visible passage")
            await expect(visible).to_be_visible()
            await expect(visible).not_to_contain_text("仅全文检索")
            await question.fill("second")
            await expect(visible).to_have_count(0)
            await compare.click()
            current = await asyncio.wait_for(pending.get(), 5)
            await current.fulfill(status=504, json={"error": {"message": "Timeout"}})
            retry = frame.get_by_role("button", name="重试向量检索")
            await expect(retry).to_be_visible()
            await expect(visible).not_to_contain_text("仅全文检索")
            await expect(frame.get_by_text("没有匹配结果", exact=True)).to_have_count(1)
            await retry.click()
            retry_request = await asyncio.wait_for(pending.get(), 5)
            await stale.fulfill(json={"hits": [{**hit, "text": "Late passage"}]})
            await retry_request.fulfill(json={"hits": []})
            await expect(visible).to_contain_text("仅全文检索")
            await expect(frame.get_by_text("Late passage")).to_have_count(0)
            await compare.click()
            denied = await asyncio.wait_for(pending.get(), 5)
            await expect(visible).to_be_visible()
            await denied.fulfill(status=403, json={"error": {"message": "Access denied"}})
            await expect(frame.get_by_text("已清除对比结果", exact=False)).to_be_visible()
            await expect(visible).to_have_count(0)
            await expect(retry).to_have_count(0)

    asyncio.run(scenario())
