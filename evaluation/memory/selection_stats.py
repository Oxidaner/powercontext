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

"""Analyze pre-aggregated Atomic Memory selections using only the Python standard library."""

from __future__ import annotations

import argparse
import html
import json
from pathlib import Path
from typing import Any

LIMITATIONS = (
    "These results describe selection concentration during context preparation only. "
    "They do not establish memory irrelevance, delivery to the agent, or token savings."
)


class SummaryError(ValueError):
    """An input does not satisfy the offline summary contract."""

    def __init__(self, location: str, detail: str):
        super().__init__(f"{location}: {detail}")


def _object(value: Any, fields: set[str], location: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SummaryError(location, "expected an object")
    missing = fields - value.keys()
    extra = value.keys() - fields
    if missing:
        raise SummaryError(location, f"missing fields {', '.join(sorted(missing))}")
    if extra:
        raise SummaryError(location, "unsupported fields; only summary data is accepted")
    return value


def _array(value: Any, location: str) -> list[Any]:
    if not isinstance(value, list):
        raise SummaryError(location, "expected an array")
    return value


def _alias(value: Any, location: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ord(character) < 32 for character in value):
        raise SummaryError(location, "expected a nonempty alias without control characters")
    return value


def _count(value: Any, location: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise SummaryError(location, f"expected an integer >= {minimum}")
    return value


def _counts(row: dict[str, Any], location: str) -> dict[str, int]:
    counts = {field: _count(row[field], f"{location}.{field}") for field in ("selections", "bytes", "cuts")}
    if counts["cuts"] > counts["selections"]:
        raise SummaryError(f"{location}.cuts", "cannot exceed selections")
    if not counts["selections"] and counts["bytes"]:
        raise SummaryError(f"{location}.bytes", "bytes require at least one selection")
    return counts


def _memory(value: Any, location: str, requests: int) -> dict[str, Any]:
    row = _object(value, {"id", "hits", "selections", "bytes", "cuts", "revisions"}, location)
    identity = _alias(row["id"], f"{location}.id")
    counts = _counts(row, location)
    hits = _count(row["hits"], f"{location}.hits")
    if hits > min(requests, counts["selections"]) or (bool(hits) != bool(counts["selections"])):
        raise SummaryError(f"{location}.hits", "must match selection presence and not exceed requests or selections")
    revisions = []
    seen = {}
    for index, item in enumerate(_array(row["revisions"], f"{location}.revisions")):
        revision_location = f"{location}.revisions[{index}]"
        revision = _object(item, {"revision", "selections", "bytes", "cuts"}, revision_location)
        number = _count(revision["revision"], f"{revision_location}.revision", minimum=1)
        if number in seen:
            raise SummaryError(f"{revision_location}.revision", f"duplicate revision; first at {seen[number]}.revision")
        seen[number] = revision_location
        revisions.append({"revision": number, **_counts(revision, revision_location)})
    for field, total in counts.items():
        if sum(revision[field] for revision in revisions) != total:
            raise SummaryError(f"{location}.revisions", f"{field} total disagrees with {location}.{field}")
    return {"id": identity, **counts, "hits": hits, "revisions": sorted(revisions, key=lambda item: item["revision"])}


def validate_summary(value: Any, location: str = "$") -> dict[str, Any]:
    """Validate summary-only inputs, reporting JSON-style locations for invalid data."""
    row = _object(value, {"scope", "aliases", "window", "requests", "memories"}, location)
    labels = {field: _alias(row[field], f"{location}.{field}") for field in ("scope", "aliases", "window")}
    requests = _count(row["requests"], f"{location}.requests")
    memories = []
    seen = {}
    for index, item in enumerate(_array(row["memories"], f"{location}.memories")):
        memory_location = f"{location}.memories[{index}]"
        memory = _memory(item, memory_location, requests)
        if memory["id"] in seen:
            first = seen[memory["id"]]
            raise SummaryError(f"{memory_location}.id", f"duplicate memory identity; first at {first}.id")
        seen[memory["id"]] = memory_location
        memories.append(memory)
    return {**labels, "requests": requests, "memories": sorted(memories, key=lambda item: item["id"])}


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for field, value in pairs:
        if field in result:
            raise SummaryError("$", "duplicate JSON object field")
        result[field] = value
    return result


def load_summary(path: Path) -> dict[str, Any]:
    """Read one UTF-8 JSON summary; empty files and malformed JSON are errors."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    except json.JSONDecodeError as error:
        raise SummaryError(str(path), f"invalid JSON at line {error.lineno}, column {error.colno}") from error
    except (OSError, UnicodeError) as error:
        raise SummaryError(str(path), f"cannot read UTF-8 JSON ({type(error).__name__})") from error
    return validate_summary(value, str(path) + ":$")


def _share(rendered_bytes: int, total: int) -> float | None:
    return round(100 * rendered_bytes / total, 6) if total else None


def _window(summary: dict[str, Any]) -> dict[str, Any]:
    total = sum(memory["bytes"] for memory in summary["memories"])
    memories: list[dict[str, Any]] = [
        {
            **memory,
            "byte_share_pct": _share(memory["bytes"], total),
            "revisions": [
                {**revision, "byte_share_pct": _share(revision["bytes"], total)} for revision in memory["revisions"]
            ],
        }
        for memory in summary["memories"]
    ]
    return {
        **summary,
        "memories": memories,
        "total_bytes": total,
        "empty": not memories,
        "shares_comparable": total > 0,
        "top_by_selections": sorted(memories, key=lambda memory: (-memory["selections"], memory["id"]))[:10],
        "top_by_byte_share": sorted(memories, key=lambda memory: (-memory["bytes"], memory["id"]))[:10],
    }


def _comparison(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    for field in ("scope", "aliases"):
        if before[field] != after[field]:
            raise SummaryError(f"comparison.{field}", f"windows must have the same {field}")
    previous = {memory["id"]: memory for memory in before["memories"]}
    current = {memory["id"]: memory for memory in after["memories"]}
    comparable = before["shares_comparable"] and after["shares_comparable"]
    changes = []
    for identity in sorted(previous.keys() & current.keys()):
        old, new = previous[identity], current[identity]
        changes.append({
            "id": identity,
            "before_bytes": old["bytes"],
            "after_bytes": new["bytes"],
            "bytes_delta": new["bytes"] - old["bytes"],
            "before_byte_share_pct": old["byte_share_pct"],
            "after_byte_share_pct": new["byte_share_pct"],
            "byte_share_delta_pp": _share(
                new["bytes"] * before["total_bytes"] - old["bytes"] * after["total_bytes"],
                before["total_bytes"] * after["total_bytes"],
            )
            if comparable
            else None,
        })
    return {
        "before_window": before["window"],
        "after_window": after["window"],
        "shares_comparable": comparable,
        "changes": changes,
        "new_memories": [current[identity] for identity in sorted(current.keys() - previous.keys())],
        "missing_memories": [previous[identity] for identity in sorted(previous.keys() - current.keys())],
    }


def build_report(first: Any, second: Any = None) -> dict[str, Any]:
    """Rank one window or compare two windows in chronological argument order."""
    windows = [_window(validate_summary(first, "$[0]"))]
    comparison = None
    if second is not None:
        windows.append(_window(validate_summary(second, "$[1]")))
        comparison = _comparison(*windows)
    return {
        "schema": "powercontext.memory-selection-stats.v1",
        "limitations": LIMITATIONS,
        "windows": windows,
        "comparison": comparison,
    }


def _cell(value: Any) -> str:
    escaped = html.escape(str(value))
    for character in ("\\", chr(96), "*", "_", "{", "}", "[", "]", "(", ")", "#", "+", ".", "!", "|", "~", "-"):
        escaped = escaped.replace(character, "\\" + character)
    return escaped


def _percent(value: float | None, signed: bool = False) -> str:
    if value is None:
        return "incomparable"
    number = f"{value:.6f}".rstrip("0").rstrip(".")
    return ("+" if signed and value > 0 else "") + number


def _memory_table(memories: list[dict[str, Any]]) -> list[str]:
    lines = [
        "| Memory | Selections | Distinct requests | Rendered bytes (B) | Byte share (%) | Truncations |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    lines.extend(
        f"| {_cell(memory['id'])} | {memory['selections']} | {memory['hits']} | {memory['bytes']} | "
        f"{_percent(memory['byte_share_pct'])} | {memory['cuts']} |"
        for memory in memories
    )
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    """Render the same numeric report as JSON, with percentages rounded to six decimals."""
    lines = ["# Atomic Memory selection concentration", "", report["limitations"]]
    for window in report["windows"]:
        lines.extend([
            "",
            f"## Window {_cell(window['window'])}",
            "",
            f"Scope: {_cell(window['scope'])}; alias mapping: {_cell(window['aliases'])}.",
            f"Requests: {window['requests']}; total memory rendered bytes: {window['total_bytes']} B.",
        ])
        if window["empty"]:
            lines.extend(["", "Empty data: no memory totals in this window."])
        if not window["shares_comparable"]:
            lines.extend(["", "Byte shares are incomparable: the window denominator is zero."])
        for title, key in (
            ("Top ten by selection count", "top_by_selections"),
            ("Top ten by byte share", "top_by_byte_share"),
        ):
            lines.extend(["", f"### {title}", "", *_memory_table(window[key])])
        lines.extend([
            "",
            "### Exact revision breakdown",
            "",
            "Revision shares use the whole window's memory-byte denominator; revision bytes are not added again.",
            "Distinct request counts are supplied per memory only and cannot be inferred per revision.",
            "",
            "| Memory | Revision | Selections | Rendered bytes (B) | Byte share (%) | Truncations |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ])
        for memory in window["memories"]:
            for revision in memory["revisions"]:
                lines.append(
                    f"| {_cell(memory['id'])} | {revision['revision']} | {revision['selections']} | "
                    f"{revision['bytes']} | {_percent(revision['byte_share_pct'])} | {revision['cuts']} |"
                )
    if comparison := report["comparison"]:
        lines.extend([
            "",
            f"## Comparison: {_cell(comparison['before_window'])} to {_cell(comparison['after_window'])}",
            "",
            "Changes are after minus before; share changes are percentage points (pp).",
            "",
            "| Memory | Before bytes (B) | After bytes (B) | Change (B) | Before share (%) | After share (%) | Change (pp) |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for change in comparison["changes"]:
            lines.append(
                f"| {_cell(change['id'])} | {change['before_bytes']} | {change['after_bytes']} | "
                f"{change['bytes_delta']:+d} | {_percent(change['before_byte_share_pct'])} | "
                f"{_percent(change['after_byte_share_pct'])} | {_percent(change['byte_share_delta_pp'], signed=True)} |"
            )
        for title, key in (("New memories", "new_memories"), ("Missing memories", "missing_memories")):
            lines.extend(["", f"### {title}", ""])
            lines.extend(_memory_table(comparison[key]) if comparison[key] else ["None."])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summaries", type=Path, nargs="+", help="One summary, or before and after summaries")
    parser.add_argument("--json-output", type=Path, required=True)
    parser.add_argument("--markdown-output", type=Path, required=True)
    options = parser.parse_args(argv)
    if len(options.summaries) not in (1, 2):
        parser.error("supply one or two summary files")
    paths = [path.resolve() for path in options.summaries]
    outputs = [options.json_output.resolve(), options.markdown_output.resolve()]
    if len(set(outputs)) != 2 or set(paths) & set(outputs):
        parser.error("output files must be distinct from each other and from input files")
    try:
        report = build_report(*(load_summary(path) for path in options.summaries))
        markdown = render_markdown(report)
        serialized = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        options.json_output.write_text(serialized, encoding="utf-8")
        options.markdown_output.write_text(markdown, encoding="utf-8")
    except (SummaryError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
