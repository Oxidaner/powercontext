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

"""Read bounded text suggestions and compare immutable Atomic Memory revisions."""

from difflib import SequenceMatcher

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.session import same_origin

router = APIRouter()
QUERY_LIMIT = 8192


@router.post("/notes/similar")
async def similar_memories(
    request: Request,
    scope: str = Query(min_length=1, max_length=256),
    artifact: str = Query(min_length=1, max_length=128),
    revision: int = Query(ge=1),
) -> JSONResponse:
    if not same_origin(request):
        return JSONResponse(
            {"error": {"code": "cross_origin_request"}}, status_code=403, headers={"Cache-Control": "no-store"}
        )
    api = DashboardAPI(request)
    try:
        await api.authorize_scope(scope, "dashboard_similar_memories")
        selected = await api.atomic_memory_get(scope, artifact, revision)
        if selected["state"] != "active":
            return JSONResponse(
                {"error": {"code": "invalid_memory_state"}}, status_code=409, headers={"Cache-Control": "no-store"}
            )
        text = selected["text"]
        query = text[:QUERY_LIMIT]
        result = await api.read(
            "/v1/atomic-memory/search", {"scope_id": scope, "query": query, "mode": "text", "limit": 6}
        )
        seen = {artifact}
        candidates = []
        for hit in result["hits"]:
            memory = hit["memory"]
            ref = memory["artifact"]
            if memory["state"] != "active" or ref["artifact_id"] in seen:
                continue
            seen.add(ref["artifact_id"])
            candidates.append({
                "artifact_id": ref["artifact_id"],
                "revision": ref["revision"],
                "kind": memory["kind"],
                "text": memory["text"],
            })
            if len(candidates) == 5:
                break
        return JSONResponse(
            {"scope": scope, "query": query, "shortened": len(text) > QUERY_LIMIT, "candidates": candidates},
            headers={"Cache-Control": "no-store"},
        )
    except ReadError as error:
        return JSONResponse(
            {"error": {"code": error.code}}, status_code=error.status, headers={"Cache-Control": "no-store"}
        )
    finally:
        await api.client.aclose()


@router.get("/notes/compare")
async def compare_memories(
    request: Request,
    scope: str = Query(min_length=1, max_length=256),
    artifact: str = Query(min_length=1, max_length=128),
    revision: int = Query(ge=1),
    other: str = Query(min_length=1, max_length=128),
    other_revision: int = Query(ge=1),
) -> JSONResponse:
    if artifact == other:
        return JSONResponse(
            {"error": {"code": "different_memories_required"}}, status_code=422, headers={"Cache-Control": "no-store"}
        )
    api = DashboardAPI(request)
    try:
        await api.authorize_scope(scope, "dashboard_compare_memories")
        left = await api.record(scope, "atomic-memory", artifact, revision)
        right = await api.record(scope, "atomic-memory", other, other_revision)
        before, after = left["text"].splitlines(keepends=True), right["text"].splitlines(keepends=True)
        left_parts, right_parts = [], []
        for operation, left_start, left_end, right_start, right_end in SequenceMatcher(
            None, before, after
        ).get_opcodes():
            if left_start != left_end:
                left_parts.append({"text": "".join(before[left_start:left_end]), "changed": operation != "equal"})
            if right_start != right_end:
                right_parts.append({"text": "".join(after[right_start:right_end]), "changed": operation != "equal"})
        await api.authorize_scope(scope, "dashboard_compare_memories")
        return JSONResponse(
            {
                "scope": scope,
                "identical": left["text"] == right["text"],
                "left": {**{key: left[key] for key in ("artifact_id", "revision", "kind")}, "parts": left_parts},
                "right": {**{key: right[key] for key in ("artifact_id", "revision", "kind")}, "parts": right_parts},
            },
            headers={"Cache-Control": "no-store"},
        )
    except ReadError as error:
        return JSONResponse(
            {"error": {"code": error.code}}, status_code=error.status, headers={"Cache-Control": "no-store"}
        )
    finally:
        await api.client.aclose()
