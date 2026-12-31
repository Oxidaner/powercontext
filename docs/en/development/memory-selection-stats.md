---
title: Offline memory selection statistics
description: Rank repeated Atomic Memory selections and compare their rendered byte shares across observation windows.
---

# Offline memory selection statistics

Use Python 3.11 or newer to analyze one or two pre-aggregated JSON summaries. Run the commands
from the repository root; no package installation, database, server, model credentials or network
access is needed. The tool describes selection concentration during context preparation only.
It does not establish memory irrelevance, delivery to the agent or token savings.

## Example 1: one observation window

The complete input at `evaluation/memory/selection_stats_examples/w1.json` is:

```json
{
  "scope": "S1", "aliases": "demo", "window": "W1", "requests": 3,
  "memories": [
    {
      "id": "A", "selections": 3, "hits": 3, "bytes": 400, "cuts": 1,
      "revisions": [
        {"revision": 1, "selections": 2, "bytes": 200, "cuts": 0},
        {"revision": 2, "selections": 1, "bytes": 200, "cuts": 1}
      ]
    },
    {
      "id": "B", "selections": 1, "hits": 1, "bytes": 100, "cuts": 0,
      "revisions": [
        {"revision": 1, "selections": 1, "bytes": 100, "cuts": 0}
      ]
    }
  ]
}
```

```bash
python3 evaluation/memory/selection_stats.py \
  evaluation/memory/selection_stats_examples/w1.json \
  --json-output /tmp/memory-w1.json --markdown-output /tmp/memory-w1.md
```

The Markdown report has separate top-ten lists ranked by selection count and byte share, followed
by an exact revision breakdown. Every ranking row includes selections, distinct requests, rendered
bytes and truncations. The JSON report includes all memory totals, revisions and both rankings.
Ties sort by memory alias; revisions sort by their exact numeric revision. Smaller inputs produce
fewer than ten rows. Both rankings use the entire window, including memories outside the top ten.

Check these numbers by hand:

| Memory / revision | Selections | Distinct requests | Rendered bytes (B) | Byte share (%) | Truncations |
| --- | ---: | ---: | ---: | ---: | ---: |
| A | 3 | 3 | 400 | 80 | 1 |
| A / revision 1 | 2 | Not supplied | 200 | 40 | 0 |
| A / revision 2 | 1 | Not supplied | 200 | 40 | 1 |
| B | 1 | 1 | 100 | 20 | 0 |

The denominator is `400 + 100 = 500 B`, the sum of memory totals. Revision bytes are already
included in these totals and are never added again. A contributes `400 / 500 × 100 = 80%`;
each revision contributes `200 / 500 × 100 = 40%`. Distinct request counts are supplied per
memory and cannot be inferred per revision or summed across memories.

## Example 2: compare observation windows

The complete input at `evaluation/memory/selection_stats_examples/w2.json` is:

```json
{
  "scope": "S1", "aliases": "demo", "window": "W2", "requests": 3,
  "memories": [
    {
      "id": "A", "selections": 3, "hits": 3, "bytes": 180, "cuts": 1,
      "revisions": [
        {"revision": 1, "selections": 2, "bytes": 90, "cuts": 0},
        {"revision": 2, "selections": 1, "bytes": 90, "cuts": 1}
      ]
    },
    {
      "id": "B", "selections": 1, "hits": 1, "bytes": 120, "cuts": 0,
      "revisions": [
        {"revision": 1, "selections": 1, "bytes": 120, "cuts": 0}
      ]
    }
  ]
}
```

```bash
python3 evaluation/memory/selection_stats.py \
  evaluation/memory/selection_stats_examples/w2.json \
  --json-output /tmp/memory-w2.json --markdown-output /tmp/memory-w2.md
python3 evaluation/memory/selection_stats.py \
  evaluation/memory/selection_stats_examples/w1.json \
  evaluation/memory/selection_stats_examples/w2.json \
  --json-output /tmp/memory-comparison.json --markdown-output /tmp/memory-comparison.md
```

Arguments define the before/after order. W2 has `180 + 120 = 300 B`: A contributes
`180 / 300 × 100 = 60%`, each revision contributes `90 / 300 × 100 = 30%`, and B contributes
`40%`. A drops from 80% to 60%, a change of `-20` percentage points (pp), and from 400 B to
180 B, a change of `-220 B`. B changes by `+20 pp` and `+20 B`. These are observed totals;
the comparison does not normalize request counts or infer the effect of an adjustment.

The comparison lists shared memory changes, new memories and missing memories separately.
New memories appear only in the second input; missing memories appear only in the first.
Their rows retain the bytes and shares from their own window. Neither list invents a missing
window's revision or distinct request counts. Both lists are empty for these two examples.

To demonstrate scope rejection, create a copy with another scope and compare it:

```bash
python3 -c 'import json; from pathlib import Path; value = json.loads(Path("evaluation/memory/selection_stats_examples/w2.json").read_text()); value["scope"] = "S2"; Path("/tmp/memory-other-scope.json").write_text(json.dumps(value))'
python3 evaluation/memory/selection_stats.py \
  evaluation/memory/selection_stats_examples/w1.json /tmp/memory-other-scope.json \
  --json-output /tmp/rejected.json --markdown-output /tmp/rejected.md
```

The second command exits with status 2 and `comparison.scope: windows must have the same scope`,
before writing reports. Changing `aliases` similarly produces `comparison.aliases`.

## Summary input contract

Only the fields in the examples are accepted; every field is required. Unknown fields, including
raw queries, memory text and raw receipts, are rejected at every level. Use stable aliases instead
of content or original identifiers. The `aliases` string identifies the mapping, not a list of
memories: the same mapping can contain memories appearing in only one window. The caller is
responsible for assigning the same mapping identity only when alias meanings are unchanged.

| Field | Meaning |
| --- | --- |
| `scope` | Nonempty scope alias; comparisons require exact equality. |
| `aliases` | Nonempty alias mapping identity; comparisons require exact equality. |
| `window` | Nonempty observation window label. |
| `requests` | Total requests observed in this scope and window. |
| `memories` | Array of unique memory aliases and their totals; an empty array is valid. |
| `id` | Stable memory alias, unique within a window. |
| `selections` | Total selections; multiple selections can belong to one request. |
| `hits` | Distinct requests selecting this memory, no greater than `requests` or `selections`. |
| `bytes` | Total rendered context bytes, including all supplied revisions. |
| `cuts` | Number of selections truncated, no greater than `selections`. |
| `revisions` | Complete array of exact revision totals for this memory. |
| `revision` | Positive integer revision identity, unique within the memory. |

All counts must be nonnegative JSON integers; booleans, strings and fractions are rejected.
Aliases must have no control characters. Revision selections, bytes and truncations must each
sum to the matching memory total. Bytes require selections; nonzero memory selections require
at least one hit. Zero selections require zero hits, bytes and cuts; an empty revision array is
valid in that case. Selected memories can have zero rendered bytes.

Malformed inputs exit with status 2. Diagnostics locate problems such as
`memories[2].id` (duplicate identity, with its first location), `memories[0].bytes`
(invalid count) or `memories[0].revisions` (inconsistent totals). Empty files, missing fields,
duplicate JSON object fields, invalid JSON and invalid UTF-8 are errors rather than empty data.
Output files must differ from each other and from inputs; their parent directories must exist.

## Output interpretation

The JSON schema label is `powercontext.memory-selection-stats.v1`. Percentages are percentage
values, not fractions: `80` means 80%. Shares and share deltas are rounded to six decimal places
in both outputs; deltas are computed before rounding. Byte counts remain exact integers.

| JSON field | Meaning |
| --- | --- |
| `windows[].total_bytes` | Sum of memory totals, the byte-share denominator. |
| `windows[].empty` | Whether the memory array is empty. |
| `windows[].shares_comparable` | Whether this window has a positive denominator. |
| `byte_share_pct` | Memory or revision bytes divided by its window denominator, multiplied by 100. |
| `comparison.changes[].bytes_delta` | Second window minus first window, in bytes. |
| `comparison.changes[].byte_share_delta_pp` | Second share minus first share, in percentage points. |
| `comparison.new_memories` / `comparison.missing_memories` | Separate complete memory rows for additions and removals. |

With a zero denominator, shares are `null` in JSON and `incomparable` in Markdown. A comparison
share delta is `null` if either window has zero bytes; its byte delta remains available. No-memory
data is labeled empty separately from nonempty data whose rendered byte total is zero. When there
is only one input, `comparison` is `null`.

## Verify the demo

```bash
uv run --no-project --with pytest --with ruff python -m pytest \
  --confcutdir=tests/evaluation tests/evaluation/test_memory_selection_stats.py -q
uv run --no-project --with pytest --with ruff ruff check --no-fix \
  evaluation/memory/selection_stats.py tests/evaluation/test_memory_selection_stats.py
```

The tests use the complete synthetic examples, validate the calculations above, and compare
Markdown with JSON. They execute the actual CLI with Python site packages disabled and without
model credentials; no live database, provider or agent client is used. The pytest configuration
boundary keeps unrelated server fixtures out of this standalone tool's tests. The first `uv` run
may download test tools; running the analyzer itself requires only Python's standard library.
