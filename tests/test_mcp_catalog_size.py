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

"""Behavior of the offline MCP catalog report with user-supplied exports."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/mcp_catalog_size.py"
TOOLS = [
    {"name": "查找", "description": "雪❄", "inputSchema": {"type": "object"}, "_meta": {"private": "hidden"}},
    {"name": "read", "inputSchema": {"type": "object"}},
]


def export(path: Path, tools: list[dict[str, Any]]) -> Path:
    response = {"jsonrpc": "2.0", "id": 7, "result": {"tools": tools, "_meta": {"extra": "hidden"}}}
    path.write_text(json.dumps(response, indent=4), encoding="utf-8")
    return path


def run_report(path: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-IS", str(SCRIPT), str(path), *args],
        cwd=path.parent,
        capture_output=True,
        encoding="utf-8",
        check=check,
    )


def test_preview_matches_compact_utf8_and_discloses_only_names_and_measurements(tmp_path: Path) -> None:
    path = export(tmp_path / "catalog.json", TOOLS)
    original = path.read_bytes()
    args = ("--exclude", "查找", "--exclude", "READ") * 2
    output = run_report(path, *args, "--json")
    text = run_report(path, *args)
    assert path.read_bytes() == original
    assert not output.stderr and not text.stderr
    for private in ("雪❄", "description", "inputSchema", "object", "hidden", "_meta"):
        assert private not in output.stdout + text.stdout

    data = json.loads(output.stdout)
    assert data["before"] == {"count": 2, "bytes": 151, "estimated_tokens": 38}
    assert data["after"] == {"count": 1, "bytes": 49, "estimated_tokens": 13}
    assert data["bytes_removed"] == 102
    assert data["reduction_percent"] == 67.55
    assert data["removed"] == ["查找"]
    assert data["retained"] == ["read"]
    assert data["unknown"] == ["READ"]
    assert data["largest"] == [{"name": "查找", "bytes": 101}, {"name": "read", "bytes": 47}]
    assert "one token per 4 UTF-8 bytes, rounded up" in data["token_note"]
    assert "host loading, formatting and tokenization" in data["token_note"]
    assert "not measured model usage or billing savings" in data["token_note"]
    assert data["token_note"] in text.stdout
    assert "Before: 2 tools, 151 UTF-8 bytes, 38 estimated tokens" in text.stdout
    assert "After: 1 tool, 49 UTF-8 bytes, 13 estimated tokens" in text.stdout
    assert "Reduction: 102 bytes (67.55%)" in text.stdout
    for group in ("removed", "retained", "unknown"):
        assert f"{group.title()}: {json.dumps(data[group], ensure_ascii=False)}" in text.stdout
    assert text.stdout.index('101  "查找"') < text.stdout.index('47  "read"')


def test_top_ten_breaks_equal_size_ties_by_name_without_reordering_catalog(tmp_path: Path) -> None:
    names = list("lkjihgfedcba")
    path = export(tmp_path / "catalog.json", [{"name": name, "inputSchema": {"type": "object"}} for name in names])
    data = json.loads(run_report(path, "--json").stdout)
    assert data["largest"] == [{"name": name, "bytes": 44} for name in "abcdefghij"]
    assert data["before"] == data["after"]
    assert data["before"]["count"] == len(names)
    assert data["retained"] == names
    assert data["removed"] == data["unknown"] == []
    assert data["reduction_percent"] == data["bytes_removed"] == 0


def test_empty_and_fully_excluded_arrays_still_have_brackets(tmp_path: Path) -> None:
    path = export(tmp_path / "catalog.json", TOOLS)
    removed = json.loads(run_report(path, "--json", "--exclude", "read", "--exclude", "查找").stdout)
    assert removed["removed"] == ["查找", "read"]
    assert removed["retained"] == []
    assert removed["after"] == {"count": 0, "bytes": 2, "estimated_tokens": 1}
    assert removed["bytes_removed"] == 149
    assert removed["reduction_percent"] == 98.68

    empty = json.loads(run_report(export(path, []), "--json", "--exclude", "unknown").stdout)
    assert empty["before"] == empty["after"] == removed["after"]
    assert empty["bytes_removed"] == empty["reduction_percent"] == 0
    assert empty["largest"] == empty["removed"] == empty["retained"] == []
    assert empty["unknown"] == ["unknown"]


@pytest.mark.parametrize(
    ("source", "diagnostic"),
    [
        (b"\xff", "UTF-8"),
        (b'{"hidden":', "Invalid JSON"),
        (b"[]", "result.tools"),
        (b'{"error":{"message":"hidden"},"result":{"tools":[]}}', "successful"),
        (b'{"tools":[]}', "result.tools"),
        (b'{"result":{"tools":{}}}', "array"),
        (b'{"result":{"tools":[],"nextCursor":"hidden"}}', "follow nextCursor"),
        (b'{"result":{"tools":[null]}}', "object"),
        (b'{"result":{"tools":[{}]}}', "name"),
        (b'{"result":{"tools":[{"name":42}]}}', "string"),
        (b'{"result":{"tools":[{"name":" "}]}}', "non-blank"),
        (b'{"result":{"tools":[{"name":"a"},{"name":"a"}]}}', "Duplicate tool name"),
        (b'{"result":{"tools":[{"name":"a","name":"b"}]}}', "Duplicate JSON key"),
        (b'{"result":{"tools":[{"name":"a","inputSchema":"hidden"}]}}', "inputSchema"),
        (b'{"result":{"tools":[{"name":"a","description":["hidden"]}]}}', "description"),
        (b'{"result":{"tools":[{"name":"a","extra":NaN}]}}', "finite numbers"),
        (rb'{"result":{"tools":[{"name":"a","extra":"\ud800"}]}}', "UTF-8"),
    ],
)
def test_bad_export_fails_without_echoing_source(tmp_path: Path, source: bytes, diagnostic: str) -> None:
    path = tmp_path / "catalog.json"
    path.write_bytes(source)
    result = run_report(path, "--json", check=False)
    assert result.returncode != 0
    assert result.stdout == ""
    assert diagnostic in result.stderr
    assert "hidden" not in result.stderr and "Traceback" not in result.stderr


def test_missing_file_explains_how_to_fix_input(tmp_path: Path) -> None:
    result = run_report(tmp_path / "absent.json", check=False)
    assert result.returncode != 0
    assert "Check the file path" in result.stderr
