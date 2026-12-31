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

"""Measure a real in-process MCP tools/list export without a running service."""

import json
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def test_export_and_preview_largest_tool(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    with path.open("wb") as output:
        subprocess.run([sys.executable, str(SCRIPTS / "mcp_catalog.py")], stdout=output, check=True)
    tools = json.loads(path.read_bytes())["result"]["tools"]
    assert "get_handoff_report" in {tool["name"] for tool in tools}
    assert all("inputSchema" in tool for tool in tools)
    sizes = {tool["name"]: len(json.dumps(tool, ensure_ascii=False, separators=(",", ":")).encode()) for tool in tools}
    largest = min(sizes, key=lambda name: (-sizes[name], name))
    command = [sys.executable, "-IS", str(SCRIPTS / "mcp_catalog_size.py"), str(path), "--json", "--exclude", largest]
    data = json.loads(subprocess.check_output(command))
    assert data["largest"][0] == {"name": largest, "bytes": sizes[largest]}
    assert data["removed"] == [largest]
    assert data["before"]["count"] == len(tools)
    assert data["before"]["bytes"] == sum(sizes.values()) + len(tools) + 1
    assert data["after"]["count"] == len(tools) - 1
    retained = [tool for tool in tools if tool["name"] != largest]
    assert data["after"]["bytes"] == len(json.dumps(retained, ensure_ascii=False, separators=(",", ":")).encode())
