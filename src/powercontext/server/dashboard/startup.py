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


"""Manage the startup selection through the authenticated Atomic Memory tag API."""

from typing import Any

from powercontext.builtin.tags import normalize_tags
from powercontext.limits import MAX_TARGET_TAGS_CEILING
from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment

STARTUP_TAG = "bootstrap-context"


async def _read_tags(api: DashboardAPI, path: str) -> tuple[dict[str, str], str]:
    response = await api.send("GET", path + "/tags")
    etag = response.headers.get("ETag")
    if response.status_code != 200 or not etag:
        raise ReadError(response.status_code if response.is_error else 503, "tags_unavailable")
    labels = normalize_tags(tuple(response.json()["tags"]), maximum=MAX_TARGET_TAGS_CEILING)
    return labels, etag


async def load_startup_selection(api: DashboardAPI, ctx: dict[str, Any]) -> None:
    note = ctx["selected_note"]
    if not note or not note["is_current"] or note["state"] != "active":
        return
    path = f"/v1/scopes/{segment(ctx['scope'])}/artifacts/atomic-memory/{segment(note['artifact_id'])}"
    try:
        labels, etag = await _read_tags(api, path)
    except ReadError:
        ctx["startup_error"] = "read"
    else:
        ctx["startup_selected"] = STARTUP_TAG in labels
        ctx["startup_etag"] = etag


async def update_startup_selection(
    api: DashboardAPI, scope: str, artifact: str, revision: int, expected_etag: str, *, add: bool
) -> str | None:
    path = f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact)}"
    try:
        labels, etag = await _read_tags(api, path)
        state = await api.read(path + "/state")
    except ReadError:
        return "read"
    if state["state"] != "active" or state["artifact"]["revision"] != revision:
        return "stale"
    if etag != expected_etag or (STARTUP_TAG in labels) == add:
        return "conflict"
    if add:
        labels[STARTUP_TAG] = STARTUP_TAG
    else:
        del labels[STARTUP_TAG]
    try:
        response = await api.send("PUT", path + "/tags", {"tags": list(labels.values())}, headers={"If-Match": etag})
    except ReadError:
        return "write"
    if response.status_code == 200:
        return None
    return {403: "forbidden", 412: "conflict"}.get(response.status_code, "write")
