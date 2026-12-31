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

"""Measure a saved MCP tools/list response and preview exclusions offline."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ESTIMATE_NOTE = (
    "Token estimate: one token per 4 UTF-8 bytes, rounded up per array. "
    "Actual context usage depends on host loading, formatting and tokenization. "
    "This is not measured model usage or billing savings."
)


def load_tools(path: Path, parser: argparse.ArgumentParser) -> list[dict[str, Any]]:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            parser.error("Duplicate JSON key; export each field only once.")
        return obj

    try:
        response = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=lambda _: parser.error("Invalid JSON number; use finite numbers only."),
        )
    except OSError as error:
        parser.error(f"Cannot read catalog: {error.strerror}. Check the file path and permissions.")
    except json.JSONDecodeError as error:
        parser.error(f"Invalid JSON at line {error.lineno}, column {error.colno}. Export one tools/list response.")

    if not isinstance(response, dict) or "error" in response or response.get("jsonrpc", "2.0") != "2.0":
        parser.error("Expected a successful JSON-RPC tools/list response with result.tools.")
    result = response.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        parser.error("Expected result.tools to be an array in the tools/list response.")
    if result.get("nextCursor") is not None:
        parser.error("Incomplete catalog: follow nextCursor and merge all pages into one result.tools array.")
    validate_tools(result["tools"], parser)
    return result["tools"]


def validate_tools(tools: list[dict[str, Any]], parser: argparse.ArgumentParser) -> None:
    names = set()
    for index, tool in enumerate(tools):
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"].strip():
            parser.error(f"result.tools[{index}] must be an object with a non-blank string name.")
        if tool["name"] in names:
            parser.error(f"Duplicate tool name at result.tools[{index}]; export each tool only once.")
        names.add(tool["name"])
        if "description" in tool and not isinstance(tool["description"], str):
            parser.error(f"result.tools[{index}].description must be a string.")
        for field in ("inputSchema", "outputSchema"):
            if field in tool and not isinstance(tool[field], dict):
                parser.error(f"result.tools[{index}].{field} must be an object.")


def compact_bytes(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))


def measure(tools: list[dict[str, Any]]) -> dict[str, int]:
    size = compact_bytes(tools)
    return {"count": len(tools), "bytes": size, "estimated_tokens": (size + 3) // 4}


def report(tools: list[dict[str, Any]], exclusions: list[str]) -> dict[str, Any]:
    excluded = set(exclusions)
    retained = [tool for tool in tools if tool["name"] not in excluded]
    before, after = measure(tools), measure(retained)
    difference = before["bytes"] - after["bytes"]
    sizes = {tool["name"]: compact_bytes(tool) for tool in tools}
    largest = sorted(sizes, key=lambda name: (-sizes[name], name))[:10]
    return {
        "before": before,
        "after": after,
        "bytes_removed": difference,
        "reduction_percent": round(100 * difference / before["bytes"], 2),
        "largest": [{"name": name, "bytes": sizes[name]} for name in largest],
        "removed": [name for name in sizes if name in excluded],
        "retained": [tool["name"] for tool in retained],
        "unknown": sorted(excluded.difference(sizes)),
        "token_note": ESTIMATE_NOTE,
    }


def format_text(data: dict[str, Any]) -> str:
    lines = []
    for stage in ("before", "after"):
        totals = data[stage]
        count = totals["count"]
        tokens = totals["estimated_tokens"]
        lines.append(
            f"{stage.title()}: {count} {'tool' if count == 1 else 'tools'}, {totals['bytes']} UTF-8 bytes, "
            f"{tokens} estimated {'token' if tokens == 1 else 'tokens'}"
        )
    lines.append(f"Reduction: {data['bytes_removed']} bytes ({data['reduction_percent']:.2f}%)")
    for group in ("removed", "retained", "unknown"):
        lines.append(f"{group.title()}: {json.dumps(data[group], ensure_ascii=False)}")
    lines.append("Largest original definitions (UTF-8 bytes):")
    lines.extend(f"  {tool['bytes']:>8}  {json.dumps(tool['name'], ensure_ascii=False)}" for tool in data["largest"])
    lines.append(data["token_note"])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path, help="complete tools/list JSON response (UTF-8)")
    parser.add_argument("--exclude", action="append", default=[], metavar="NAME", help="omit exact name (repeatable)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args()
    try:
        data = report(load_tools(args.catalog, parser), args.exclude)
    except (ValueError, RecursionError):
        parser.error("Use valid UTF-8 JSON with finite numbers and supported nesting depth.")
    output = json.dumps(data, ensure_ascii=False, indent=2) if args.json else format_text(data)
    sys.stdout.buffer.write(output.encode("utf-8") + b"\n")


if __name__ == "__main__":
    main()
