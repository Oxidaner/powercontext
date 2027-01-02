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
from urllib.parse import urlsplit

from powercontext.builtin.runtime.bootstrap_context import BOOTSTRAP_TAG, bootstrap_excludes_kind
from powercontext.builtin.tags import normalize_tags
from powercontext.limits import MAX_TARGET_TAGS_CEILING
from powercontext.server.dashboard.api import DashboardAPI, ReadError, segment

STARTUP_TAG = BOOTSTRAP_TAG
STARTUP_MAX_BODY_BYTES = 16 * 1024
STARTUP_ERRORS = frozenset({"read", "conflict", "write", "forbidden", "stale", "excluded", "tag_limit"})


def valid_startup_target(scope: str, artifact: str) -> bool:
    """Return whether scope and artifact identifiers are safe single path segments."""

    if not scope.strip() or len(scope) > 256 or not 1 <= len(artifact) <= 128:
        return False
    if any(value in {".", ".."} or "/" in value or "\\" in value for value in (scope, artifact)):
        return False
    return not any(not 33 <= ord(char) <= 126 for char in artifact)


def _artifact_path(scope: str, artifact: str) -> str:
    return f"/v1/scopes/{segment(scope)}/artifacts/atomic-memory/{segment(artifact)}"


async def _read_tags(api: DashboardAPI, path: str) -> tuple[dict[str, str], str]:
    response = await api.send("GET", path + "/tags")
    if response.status_code == 401:
        raise ReadError(401, "unauthorized")
    etag = response.headers.get("ETag")
    if response.status_code != 200 or not etag:
        raise ReadError(response.status_code if response.is_error else 503, "tags_unavailable")
    try:
        raw = response.json()["tags"]
    except (ValueError, KeyError, TypeError) as error:
        raise ReadError(503, "tags_unavailable") from error
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ReadError(503, "tags_unavailable")
    try:
        labels = normalize_tags(tuple(raw), maximum=MAX_TARGET_TAGS_CEILING)
    except ValueError as error:
        raise ReadError(503, "tags_unavailable") from error
    return labels, etag


async def load_startup_selection(api: DashboardAPI, ctx: dict[str, Any]) -> None:
    note = ctx["selected_note"]
    if not note or not note["is_current"] or note["state"] != "active":
        return
    path = _artifact_path(ctx["scope"], note["artifact_id"])
    try:
        labels, etag = await _read_tags(api, path)
    except ReadError as error:
        if error.status == 401:
            raise
        ctx["startup_read_error"] = "forbidden" if error.status == 403 else "read"
    else:
        ctx["startup_selected"] = STARTUP_TAG in labels
        ctx["startup_etag"] = etag
        ctx["startup_excluded"] = bootstrap_excludes_kind(note["kind"])
        ctx["startup_ordinary_tags"] = [label for key, label in labels.items() if key != STARTUP_TAG]
        notes_url = ctx["link"]("notes", artifact=note["artifact_id"], revision=note["revision"])
        ctx["startup_action_url"] = "/dashboard/notes/startup?" + urlsplit(notes_url).query


async def _verify_written_tags(api: DashboardAPI, path: str, revision: int, desired: dict[str, str]) -> str | None:
    try:
        saved_labels, _ = await _read_tags(api, path)
        saved_state = await api.read(path + "/state")
    except ReadError as error:
        if error.status == 401:
            raise
        return "write"
    if saved_state["state"] != "active" or saved_state["artifact"]["revision"] != revision:
        return "stale"
    if saved_labels != desired:
        return "conflict"
    return None


async def update_startup_selection(
    api: DashboardAPI, scope: str, artifact: str, revision: int, expected_etag: str, *, add: bool
) -> str | None:
    path = _artifact_path(scope, artifact)
    try:
        labels, etag = await _read_tags(api, path)
        note = await api.atomic_memory_get(scope, artifact, revision)
    except ReadError as error:
        if error.status == 401:
            raise
        return "forbidden" if error.status == 403 else "read"
    if note["state"] != "active" or not note["is_current"]:
        return "stale"
    if add and bootstrap_excludes_kind(note["kind"]):
        return "excluded"
    if etag != expected_etag or (STARTUP_TAG in labels) == add:
        return "conflict"
    desired = dict(labels)
    if add:
        desired[STARTUP_TAG] = STARTUP_TAG
    else:
        del desired[STARTUP_TAG]
    try:
        response = await api.send("PUT", path + "/tags", {"tags": list(desired.values())}, headers={"If-Match": etag})
    except ReadError:
        return "write"
    if response.status_code == 401:
        raise ReadError(401, "unauthorized")
    if response.status_code != 200:
        return {403: "forbidden", 412: "conflict", 422: "tag_limit"}.get(response.status_code, "write")
    return await _verify_written_tags(api, path, revision, desired)
