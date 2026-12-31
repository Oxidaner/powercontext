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

"""Behavior of the standalone, summary-only selection concentration tool."""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from evaluation.memory.selection_stats import SummaryError, build_report, load_summary, main, render_markdown

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "evaluation/memory/selection_stats_examples"
SCRIPT = ROOT / "evaluation/memory/selection_stats.py"


@pytest.fixture
def first():
    return load_summary(EXAMPLES / "w1.json")


@pytest.fixture
def second():
    return load_summary(EXAMPLES / "w2.json")


@pytest.mark.parametrize(
    ("filename", "total", "memory_bytes", "memory_share", "revision_bytes", "revision_share"),
    [("w1.json", 500, 400, 80, 200, 40), ("w2.json", 300, 180, 60, 90, 30)],
)
def test_complete_examples_and_revision_denominator(
    filename, total, memory_bytes, memory_share, revision_bytes, revision_share
):
    summary = load_summary(EXAMPLES / filename)
    report = build_report(summary)
    window = report["windows"][0]
    assert window["requests"] == 3
    assert window["total_bytes"] == total
    assert window["empty"] is False
    assert window["shares_comparable"] is True
    for key in ("top_by_selections", "top_by_byte_share"):
        memory = window[key][0]
        assert memory["id"] == "A"
        assert (memory["selections"], memory["hits"], memory["bytes"], memory["cuts"]) == (3, 3, memory_bytes, 1)
        assert memory["byte_share_pct"] == memory_share
        assert memory["revisions"] == [
            {"revision": 1, "selections": 2, "bytes": revision_bytes, "cuts": 0, "byte_share_pct": revision_share},
            {"revision": 2, "selections": 1, "bytes": revision_bytes, "cuts": 1, "byte_share_pct": revision_share},
        ]
    markdown = render_markdown(report)
    assert f"| A | 3 | 3 | {memory_bytes} | {memory_share} | 1 |" in markdown
    assert f"| A | 1 | 2 | {revision_bytes} | {revision_share} | 0 |" in markdown
    assert f"| A | 2 | 1 | {revision_bytes} | {revision_share} | 1 |" in markdown
    assert report["comparison"] is None
    assert "context preparation only" in report["limitations"]
    assert "irrelevance, delivery to the agent, or token savings" in markdown


def test_comparison_reports_signed_bytes_and_percentage_points(first, second):
    report = build_report(first, second)
    comparison = report["comparison"]
    assert comparison["shares_comparable"] is True
    assert comparison["changes"] == [
        {
            "id": "A",
            "before_bytes": 400,
            "after_bytes": 180,
            "bytes_delta": -220,
            "before_byte_share_pct": 80,
            "after_byte_share_pct": 60,
            "byte_share_delta_pp": -20,
        },
        {
            "id": "B",
            "before_bytes": 100,
            "after_bytes": 120,
            "bytes_delta": 20,
            "before_byte_share_pct": 20,
            "after_byte_share_pct": 40,
            "byte_share_delta_pp": 20,
        },
    ]
    assert comparison["new_memories"] == comparison["missing_memories"] == []
    markdown = render_markdown(report)
    assert "| A | 400 | 180 | -220 | 80 | 60 | -20 |" in markdown
    assert "| B | 100 | 120 | +20 | 20 | 40 | +20 |" in markdown
    reverse = build_report(second, first)["comparison"]["changes"][0]
    assert (reverse["bytes_delta"], reverse["byte_share_delta_pp"]) == (220, 20)


def test_share_changes_are_calculated_before_rounding(first, second):
    template = first["memories"][1]
    for summary, other_bytes in ((first, 5), (second, 2)):
        summary["memories"] = [copy.deepcopy(template), copy.deepcopy(template)]
        summary["memories"][0]["id"] = "A"
        for memory, rendered_bytes in zip(summary["memories"], (1, other_bytes), strict=True):
            memory["bytes"] = rendered_bytes
            memory["revisions"][0]["bytes"] = rendered_bytes
    report = build_report(first, second)
    change = report["comparison"]["changes"][0]
    assert change["before_byte_share_pct"] == 16.666667
    assert change["after_byte_share_pct"] == 33.333333
    assert change["byte_share_delta_pp"] == 16.666667
    assert "| A | 1 | 1 | +0 | 16.666667 | 33.333333 | +16.666667 |" in render_markdown(report)


@pytest.mark.parametrize("locale", ["en", "zh"])
def test_usage_guides_include_both_complete_examples(locale):
    guide = (ROOT / f"docs/{locale}/development/memory-selection-stats.md").read_text(encoding="utf-8")
    examples = re.findall(r"```json\n(.*?)\n```", guide, flags=re.DOTALL)
    assert [json.loads(example) for example in examples] == [
        json.loads((EXAMPLES / filename).read_text(encoding="utf-8")) for filename in ("w1.json", "w2.json")
    ]


def test_new_and_missing_memories_remain_separate_from_shared_changes(first, second):
    second["memories"][1]["id"] = "C"
    report = build_report(first, second)
    comparison = report["comparison"]
    assert [memory["id"] for memory in comparison["changes"]] == ["A"]
    assert [(memory["id"], memory["byte_share_pct"]) for memory in comparison["new_memories"]] == [("C", 40)]
    assert [(memory["id"], memory["byte_share_pct"]) for memory in comparison["missing_memories"]] == [("B", 20)]
    markdown = render_markdown(report)
    assert "| C | 1 | 1 | 120 | 40 | 0 |" in markdown.split("### New memories")[1].split("### Missing")[0]
    assert "| B | 1 | 1 | 100 | 20 | 0 |" in markdown.split("### Missing memories")[1]


@pytest.mark.parametrize("field", ["scope", "aliases"])
def test_incompatible_comparisons_are_rejected(first, second, field):
    second[field] = "different"
    with pytest.raises(SummaryError, match=rf"comparison\.{field}"):
        build_report(first, second)


def test_rankings_limit_to_ten_independently_and_use_all_bytes(first):
    first["requests"] = 20
    first["memories"] = [
        {
            "id": f"M{index:02d}",
            "selections": index + 1,
            "hits": 1,
            "bytes": 12 - index,
            "cuts": 0,
            "revisions": [{"revision": 1, "selections": index + 1, "bytes": 12 - index, "cuts": 0}],
        }
        for index in range(12)
    ]
    window = build_report(first)["windows"][0]
    assert window["total_bytes"] == 78
    assert [memory["id"] for memory in window["top_by_selections"]] == [f"M{index:02d}" for index in range(11, 1, -1)]
    assert [memory["id"] for memory in window["top_by_byte_share"]] == [f"M{index:02d}" for index in range(10)]
    assert window["top_by_byte_share"][0]["byte_share_pct"] == 15.384615
    assert "| M00 | 1 | 1 | 12 | 15.384615 | 0 |" in render_markdown(build_report(first))


def test_ties_and_revision_order_are_deterministic(first):
    first["memories"] = [copy.deepcopy(first["memories"][0]) for _ in range(2)]
    first["memories"][0]["id"] = "Z"
    first["memories"][1]["revisions"].reverse()
    report = build_report(first)
    for key in ("top_by_selections", "top_by_byte_share"):
        assert [memory["id"] for memory in report["windows"][0][key]] == ["A", "Z"]
    first["memories"].reverse()
    assert build_report(first) == report


@pytest.mark.parametrize("requests", [0, 3])
def test_empty_summary_is_valid_and_is_not_a_zero_percent_result(first, requests):
    first.update(requests=requests, memories=[])
    report = build_report(first)
    window = report["windows"][0]
    assert window["empty"] is True
    assert window["shares_comparable"] is False
    assert window["total_bytes"] == 0
    assert window["top_by_selections"] == window["top_by_byte_share"] == []
    assert "Empty data" in render_markdown(report)
    assert "denominator is zero" in render_markdown(report)


def test_zero_byte_selections_have_incomparable_shares_but_keep_counts(first, second):
    for memory in first["memories"]:
        memory["bytes"] = 0
        for revision in memory["revisions"]:
            revision["bytes"] = 0
    for before, after in ((first, second), (second, first), (first, first)):
        report = build_report(before, after)
        assert report["comparison"]["shares_comparable"] is False
        assert all(change["byte_share_delta_pp"] is None for change in report["comparison"]["changes"])
        assert "incomparable" in render_markdown(report)
        assert "NaN" not in json.dumps(report, allow_nan=False)
    window = build_report(first)["windows"][0]
    assert window["empty"] is False
    assert window["memories"][0]["selections"] == 3
    assert window["memories"][0]["byte_share_pct"] is None
    assert all(revision["byte_share_pct"] is None for revision in window["memories"][0]["revisions"])


def test_zero_selection_memory_and_empty_comparisons(first, second):
    first["memories"] = [{"id": "Z", "selections": 0, "hits": 0, "bytes": 0, "cuts": 0, "revisions": []}]
    assert build_report(first)["windows"][0]["empty"] is False
    first["memories"] = []
    report = build_report(first, second)
    assert report["comparison"]["changes"] == []
    assert len(report["comparison"]["new_memories"]) == 2
    assert report["comparison"]["missing_memories"] == []
    assert len(build_report(second, first)["comparison"]["missing_memories"]) == 2


def test_duplicate_memory_identity_has_both_locations(first):
    first["memories"].append(copy.deepcopy(first["memories"][0]))
    with pytest.raises(SummaryError) as raised:
        build_report(first)
    assert "$[0].memories[2].id" in str(raised.value)
    assert "first at $[0].memories[0].id" in str(raised.value)


def test_duplicate_revision_has_both_locations(first):
    first["memories"][0]["revisions"].append(copy.deepcopy(first["memories"][0]["revisions"][0]))
    with pytest.raises(SummaryError) as raised:
        build_report(first)
    assert "memories[0].revisions[2].revision" in str(raised.value)
    assert "first at $[0].memories[0].revisions[0].revision" in str(raised.value)


COUNT_PATHS = [
    ("requests",),
    *(("memories", 0, field) for field in ("selections", "hits", "bytes", "cuts")),
    *(("memories", 0, "revisions", 0, field) for field in ("revision", "selections", "bytes", "cuts")),
]


def replace_at(summary, path, value):
    target = summary
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value


@pytest.mark.parametrize("path", COUNT_PATHS)
@pytest.mark.parametrize("value", [-1, True, 1.5, "1", None])
def test_invalid_counts_have_precise_locations(first, path, value):
    replace_at(first, path, value)
    location = "$[0]" + "".join(f"[{key}]" if isinstance(key, int) else f".{key}" for key in path)
    with pytest.raises(SummaryError, match=re.escape(location) + ": expected an integer"):
        build_report(first)


@pytest.mark.parametrize("field", ["selections", "bytes", "cuts"])
def test_revision_totals_must_match_memory_totals(first, field):
    first["memories"][0]["revisions"][0][field] += 1
    with pytest.raises(SummaryError, match=rf"memories\[0\]\.revisions: {field} total disagrees"):
        build_report(first)


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("memories", 0, "hits"), 4, ".hits:"),
        (("memories", 0, "hits"), 0, ".hits:"),
        (("memories", 1, "hits"), 2, ".hits:"),
        (("requests",), 0, ".hits:"),
        (("memories", 0, "cuts"), 4, ".cuts:"),
        (("memories", 0, "revisions", 0, "cuts"), 3, ".cuts:"),
        (("memories", 1, "selections"), 0, ".bytes:"),
        (("memories", 0, "revisions", 0, "selections"), 0, ".bytes:"),
        (("memories", 0, "revisions", 0, "revision"), 0, ".revision:"),
    ],
)
def test_inconsistent_summary_counts_are_rejected(first, path, value, message):
    replace_at(first, path, value)
    with pytest.raises(SummaryError, match=re.escape(message)):
        build_report(first)


@pytest.mark.parametrize("path", [("scope",), ("aliases",), ("window",), ("memories", 0, "id")])
@pytest.mark.parametrize("value", ["", " ", "line\nbreak", 1])
def test_invalid_aliases_are_rejected(first, path, value):
    replace_at(first, path, value)
    with pytest.raises(SummaryError, match="expected a nonempty alias"):
        build_report(first)


@pytest.mark.parametrize("path", [(), ("memories", 0), ("memories", 0, "revisions", 0)])
@pytest.mark.parametrize("field", ["query", "text", "receipts"])
def test_raw_content_fields_are_rejected_at_every_level(first, path, field):
    target = first
    for key in path:
        target = target[key]
    target[field] = "raw content must not appear in diagnostics"
    with pytest.raises(SummaryError, match="only summary data is accepted") as raised:
        build_report(first)
    assert "raw content" not in str(raised.value)


@pytest.mark.parametrize("value", [None, [], {}, {"receipts": []}])
def test_malformed_root_is_not_empty_data(value):
    with pytest.raises(SummaryError):
        build_report(value)


@pytest.mark.parametrize("path", [("memories",), ("memories", 0, "revisions")])
@pytest.mark.parametrize("value", [{}, None, ""])
def test_lists_are_required(first, path, value):
    replace_at(first, path, value)
    with pytest.raises(SummaryError, match="expected an array"):
        build_report(first)


@pytest.mark.parametrize("path", [("memories", 0), ("memories", 0, "revisions", 0)])
def test_rows_are_objects(first, path):
    replace_at(first, path, [])
    with pytest.raises(SummaryError, match="expected an object"):
        build_report(first)


@pytest.mark.parametrize("path", [("window",), ("memories", 0, "hits"), ("memories", 0, "revisions", 0, "bytes")])
def test_missing_fields_are_malformed(first, path):
    target = first
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    with pytest.raises(SummaryError, match=f"missing fields {path[-1]}"):
        build_report(first)


@pytest.mark.parametrize("payload", [b"", b"{", b"null", b"\xff", b'{"scope":"one","scope":"two"}'])
def test_bad_files_are_rejected(tmp_path, payload):
    path = tmp_path / "bad.json"
    path.write_bytes(payload)
    with pytest.raises(SummaryError):
        load_summary(path)


def test_missing_file_has_a_read_error(tmp_path):
    with pytest.raises(SummaryError, match="cannot read UTF-8 JSON"):
        load_summary(tmp_path / "absent.json")


def test_aliases_remain_exact_in_json_and_are_safe_in_markdown(first):
    identity = "示例|<script>*[link](url)"
    first["memories"][0]["id"] = identity
    report = build_report(first)
    assert identity in json.dumps(report, ensure_ascii=False)
    markdown = render_markdown(report)
    assert "示例\\|&lt;script&gt;\\*\\[link\\]\\(url\\)" in markdown
    assert "<script>" not in markdown


@pytest.mark.parametrize("filenames", [("w1.json",), ("w2.json",), ("w1.json", "w2.json")])
def test_real_cli_without_site_packages_writes_matching_reports(tmp_path, filenames):
    json_output, markdown_output = tmp_path / "report.json", tmp_path / "report.md"
    environment = {
        key: value
        for key, value in os.environ.items()
        if not any(term in key for term in ("KEY", "TOKEN", "POWERCONTEXT"))
    }
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(SCRIPT),
            *(str(EXAMPLES / name) for name in filenames),
            "--json-output",
            str(json_output),
            "--markdown-output",
            str(markdown_output),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(json_output.read_text(encoding="utf-8"))
    assert report == build_report(*(load_summary(EXAMPLES / name) for name in filenames))
    assert markdown_output.read_text(encoding="utf-8") == render_markdown(report)


def test_cli_rejects_scope_mismatch_before_writing_reports(first, second, tmp_path, capsys):
    second["scope"] = "S2"
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    before.write_text(json.dumps(first), encoding="utf-8")
    after.write_text(json.dumps(second), encoding="utf-8")
    json_output, markdown_output = tmp_path / "report.json", tmp_path / "report.md"
    with pytest.raises(SystemExit) as raised:
        main([str(before), str(after), "--json-output", str(json_output), "--markdown-output", str(markdown_output)])
    assert raised.value.code == 2
    assert "comparison.scope" in capsys.readouterr().err
    assert not json_output.exists() and not markdown_output.exists()


@pytest.mark.parametrize("count", [0, 3])
def test_cli_accepts_only_one_or_two_summaries(tmp_path, count):
    with pytest.raises(SystemExit) as raised:
        main([
            *([str(EXAMPLES / "w1.json")] * count),
            "--json-output",
            str(tmp_path / "report.json"),
            "--markdown-output",
            str(tmp_path / "report.md"),
        ])
    assert raised.value.code == 2


@pytest.mark.parametrize("overwrite_input", [False, True])
def test_cli_rejects_output_path_collisions(tmp_path, overwrite_input):
    original = (EXAMPLES / "w1.json").read_bytes()
    summary = tmp_path / "summary.json"
    summary.write_bytes(original)
    output = tmp_path / "output"
    with pytest.raises(SystemExit) as raised:
        main([
            str(summary),
            "--json-output",
            str(summary if overwrite_input else output),
            "--markdown-output",
            str(output),
        ])
    assert raised.value.code == 2
    assert summary.read_bytes() == original
