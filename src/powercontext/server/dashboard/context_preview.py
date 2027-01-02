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

"""Explicit Dashboard context preparation request validation and receipt projection."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from contextlib import suppress
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from powercontext.server.dashboard.api import DashboardAPI, ReadError

FAMILIES: tuple[Literal["memory", "experience", "profile", "topic-memory"], ...] = (
    "memory",
    "experience",
    "profile",
    "topic-memory",
)
BUDGET_OMISSION_REASONS = frozenset({"no_fitting_truncation", "below_min_bytes"})


class PreviewEntryLimitError(ReadError):
    """Raised when the selected families exceed the Server's assembly entry limit."""

    def __init__(self, max_entries: int | None = None) -> None:
        super().__init__(422, "context-assembly-entry-limit")
        self.max_entries = max_entries


def preview_entry_limit(runtime: Any) -> int:
    """Return the configured assembly entry cap, or the preview's default total when absent."""
    configured = getattr(runtime, "context_assembly_max_entries", None)
    if isinstance(configured, int) and not isinstance(configured, bool) and configured >= 1:
        return configured
    return len(FAMILIES) + 1


class ContextPreviewRequest(BaseModel):
    """Validated same-origin preview submission payload."""

    model_config = ConfigDict(extra="forbid", strict=True)

    scope_id: str = Field(max_length=256, pattern=r"\S")
    query: str = Field(max_length=8192, pattern=r"\S")
    max_bytes: int = Field(ge=512, le=32768)
    families: list[Literal["memory", "experience", "profile", "topic-memory"]] = Field(min_length=1, max_length=4)

    @field_validator("families")
    @classmethod
    def _reject_duplicate_families(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("duplicate family")  # noqa: TRY003
        return values


def build_sections(families: Sequence[str], cap: int) -> list[dict[str, Any]]:
    """Build ordered assembly sections that fit within the configured entry cap."""
    selected = set(families)
    if len(selected) > cap:
        raise PreviewEntryLimitError(cap)
    memory_limit = 2 if len(selected) < cap else 1
    return [
        {"family": family, "limit": memory_limit if family == "memory" else 1}
        for family in FAMILIES
        if family in selected
    ]


def is_assembly_entry_limit_error(source: Any) -> bool:
    """Return whether a Core 422 response or payload reports context-assembly-entry-limit."""
    payload: Any = source
    if hasattr(source, "json") and callable(source.json):
        try:
            payload = source.json()
        except ValueError:
            return False
    if not isinstance(payload, Mapping):
        return False
    error = payload.get("error")
    if isinstance(error, Mapping):
        details = error.get("details")
        if isinstance(details, Mapping) and details.get("reason") == "context-assembly-entry-limit":
            return True
    details = payload.get("details")
    return isinstance(details, Mapping) and details.get("reason") == "context-assembly-entry-limit"


def _expected_receipt_families(families: Sequence[str]) -> set[str]:
    return {"atomic-memory" if family == "memory" else family for family in families}


def _project_selected(raw_selected: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw_selected, list):
        return None
    projected: list[dict[str, Any]] = []
    for item in raw_selected:
        if not isinstance(item, Mapping):
            return None
        truncated = item.get("truncated")
        if not isinstance(truncated, bool):
            return None
        rendered_bytes = item.get("rendered_bytes")
        if rendered_bytes is not None and (
            not isinstance(rendered_bytes, int) or isinstance(rendered_bytes, bool) or rendered_bytes < 0
        ):
            return None
        address = item.get("artifact_address")
        if not isinstance(address, Mapping):
            return None
        scope_id = address.get("scope_id")
        artifact = address.get("artifact")
        if not isinstance(scope_id, str) or not isinstance(artifact, Mapping):
            return None
        family = artifact.get("family")
        artifact_id = artifact.get("artifact_id")
        revision = artifact.get("revision")
        if (
            not isinstance(family, str)
            or not isinstance(artifact_id, str)
            or not isinstance(revision, int)
            or isinstance(revision, bool)
            or revision < 1
        ):
            return None
        projected.append({
            "family": family,
            "scope_id": scope_id,
            "artifact_id": artifact_id,
            "revision": revision,
            "rendered_bytes": rendered_bytes,
            "truncated": truncated,
        })
    return projected


def _project_omitted(raw_omitted: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw_omitted, list):
        return None
    projected: list[dict[str, Any]] = []
    for group in raw_omitted:
        if not isinstance(group, Mapping):
            return None
        family = group.get("family")
        reason = group.get("reason")
        count = group.get("count")
        if (
            not isinstance(family, str)
            or not isinstance(reason, str)
            or not isinstance(count, int)
            or isinstance(count, bool)
            or count < 1
        ):
            return None
        projected.append({"family": family, "reason": reason, "count": count})
    return projected


def _supports_no_matches(
    raw_receipt: Mapping[str, Any],
    selected: Sequence[dict[str, Any]],
    omitted: Sequence[dict[str, Any]],
    requested_families: Sequence[str],
) -> bool:
    if selected or not omitted:
        return False
    expected = _expected_receipt_families(requested_families)
    if {group["family"] for group in omitted} != expected:
        return False
    if not all(group["reason"] == "not_retrieved" for group in omitted):
        return False
    retrieval = raw_receipt.get("retrieval")
    if not isinstance(retrieval, Mapping):
        return False
    searches = retrieval.get("searches")
    if not isinstance(searches, list) or not searches:
        return False
    if any(not isinstance(group, Mapping) for group in searches):
        return False
    return {group.get("family") for group in searches} == expected and all(
        group.get("outcome") == "completed" for group in searches
    )


def _project_receipt(
    raw_receipt: Any,
    *,
    content: str | None,
    content_bytes: int,
    requested_families: Sequence[str],
) -> tuple[dict[str, Any] | None, bool]:
    """Validate and project a receipt without discarding readable prepared text."""
    if raw_receipt is None:
        return None, False
    if not isinstance(raw_receipt, Mapping):
        return None, True
    if "used_bytes" in raw_receipt:
        used_bytes = raw_receipt["used_bytes"]
        if not isinstance(used_bytes, int) or isinstance(used_bytes, bool) or used_bytes != content_bytes:
            return None, True
    if "content_digest" in raw_receipt:
        expected_digest = None if content is None else "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
        if raw_receipt["content_digest"] != expected_digest:
            return None, True
    selected = _project_selected(raw_receipt.get("selected"))
    omitted = _project_omitted(raw_receipt.get("omitted"))
    if selected is None or omitted is None:
        return None, True
    budget_omission_reasons = list(
        dict.fromkeys(group["reason"] for group in omitted if group["reason"] in BUDGET_OMISSION_REASONS)
    )
    return {
        "selected": selected,
        "omitted": omitted,
        "budget_omission_reasons": budget_omission_reasons,
        "no_matches": _supports_no_matches(raw_receipt, selected, omitted, requested_families),
    }, False


async def prepare_preview(api: DashboardAPI, preview: ContextPreviewRequest) -> dict[str, Any]:
    """Run one explicit /v1/context/prepare call and return projected preview data."""
    cap = preview_entry_limit(getattr(api.app.state, "application", None))
    sections = build_sections(preview.families, cap)
    response = await api.send(
        "POST",
        "/v1/context/prepare",
        {
            "scope_id": preview.scope_id,
            "query": preview.query,
            "max_bytes": preview.max_bytes,
            "include_receipt": True,
            "assembly": {"format": "markdown", "sections": sections},
        },
    )
    if response.is_error:
        if response.status_code == 422 and is_assembly_entry_limit_error(response):
            raise PreviewEntryLimitError(None)
        code = "service_unavailable"
        with suppress(ValueError, KeyError, TypeError):
            code = response.json()["error"]["code"]
        raise ReadError(response.status_code, code, response.headers.get("X-PowerContext-Request-ID"))
    try:
        result = response.json()
    except ValueError as error:
        raise ReadError(502, "service_unavailable") from error
    if not isinstance(result, Mapping):
        raise ReadError(502, "service_unavailable")
    status = result.get("status")
    has_content = "content" in result
    content = result.get("content")
    valid_ready = status == "ready" and isinstance(content, str)
    valid_empty = status == "empty" and has_content and content is None
    if not (valid_ready or valid_empty):
        raise ReadError(502, "service_unavailable")
    content_bytes = len(content.encode("utf-8")) if isinstance(content, str) else 0
    receipt, receipt_invalid = _project_receipt(
        result.get("receipt"),
        content=content,
        content_bytes=content_bytes,
        requested_families=preview.families,
    )
    return {
        "status": status,
        "content": content,
        "content_bytes": content_bytes,
        "receipt": receipt,
        "receipt_invalid": receipt_invalid,
    }
