---
title: 离线记忆选择统计
description: 对 Atomic Memory 的重复选择排序，并比较不同观测窗口中的渲染字节占比。
---

# 离线记忆选择统计

使用 Python 3.11 或更高版本分析一个或两个预聚合 JSON 汇总。在仓库根目录执行命令，
无需安装软件包，也无需数据库、服务端、模型凭据或网络连接。工具仅描述上下文准备阶段的
选择集中程度，不能据此判断记忆无关、内容已交付给智能体或节省了 token。

## 示例一：单个观测窗口

`evaluation/memory/selection_stats_examples/w1.json` 的完整输入如下：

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

Markdown 报告分别展示按选择次数和字节占比排列的前十名列表，随后列出精确修订版本明细。
每个排行条目均包含选择次数、去重请求数、渲染字节数和截断次数。JSON 报告包含全部记忆汇总、
修订版本和两份排行榜。并列项按记忆别名排序；修订版本按精确的数字版本号排序。
不足十条时展示实际条数。两份排行均使用整个窗口的数据，包括前十名之外的记忆。

可以手工核对以下数值：

| 记忆 / 修订版本 | 选择次数 | 去重请求数 | 渲染字节数 (B) | 字节占比 (%) | 截断次数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| A | 3 | 3 | 400 | 80 | 1 |
| A / 修订版本 1 | 2 | 未提供 | 200 | 40 | 0 |
| A / 修订版本 2 | 1 | 未提供 | 200 | 40 | 1 |
| B | 1 | 1 | 100 | 20 | 0 |

分母为记忆总量之和 `400 + 100 = 500 B`。这些总量已经包含各修订版本的字节数，不会重复累加。
A 的占比为 `400 / 500 × 100 = 80%`；每个修订版本的占比为 `200 / 500 × 100 = 40%`。
去重请求数按记忆提供，不能推断每个修订版本的去重请求数，也不能跨记忆相加。

## 示例二：比较观测窗口

`evaluation/memory/selection_stats_examples/w2.json` 的完整输入如下：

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

参数顺序定义比较前后的窗口。W2 共计 `180 + 120 = 300 B`：A 占 `180 / 300 × 100 = 60%`，
每个修订版本占 `90 / 300 × 100 = 30%`，B 占 `40%`。A 从 80% 降到 60%，变化为 `-20`
个百分点（pp）；从 400 B 降到 180 B，变化为 `-220 B`。B 的变化为 `+20 pp` 和 `+20 B`。
这些是观测总量；比较不会对请求数进行归一化，也不会推断调整造成的效果。

比较报告分别列出共有记忆的变化、新增记忆和缺失记忆。新增记忆只出现在第二份输入中；
缺失记忆只出现在第一份输入中。对应条目保留所属窗口的字节数和占比，两个列表均不会
虚构缺失窗口的修订版本或去重请求数。这两个示例中的新增和缺失列表均为空。

可创建使用其他作用域的副本，演示跨作用域比较被拒绝：

```bash
python3 -c 'import json; from pathlib import Path; value = json.loads(Path("evaluation/memory/selection_stats_examples/w2.json").read_text()); value["scope"] = "S2"; Path("/tmp/memory-other-scope.json").write_text(json.dumps(value))'
python3 evaluation/memory/selection_stats.py \
  evaluation/memory/selection_stats_examples/w1.json /tmp/memory-other-scope.json \
  --json-output /tmp/rejected.json --markdown-output /tmp/rejected.md
```

第二条命令以状态码 2 退出，并显示 `comparison.scope: windows must have the same scope`，
此时尚未写入报告。修改 `aliases` 同样会产生 `comparison.aliases` 错误。

## 汇总输入约定

只接受示例中的字段，且所有字段都必须提供。每一层都会拒绝未知字段，包括原始查询、
记忆正文和原始回执。请使用稳定别名替代内容或原始标识符。`aliases` 字符串标识别名映射，
而非记忆列表：同一个映射可以包含只在一个窗口出现的记忆。调用者应保证只有在别名含义不变时，
才复用相同的映射标识。

| 字段 | 含义 |
| --- | --- |
| `scope` | 非空作用域别名；比较要求完全相同。 |
| `aliases` | 非空别名映射标识；比较要求完全相同。 |
| `window` | 非空观测窗口标签。 |
| `requests` | 该作用域、该窗口内观测到的请求总数。 |
| `memories` | 记忆别名及总量的数组，别名不能重复；空数组有效。 |
| `id` | 稳定的记忆别名，在一个窗口内唯一。 |
| `selections` | 选择总次数；同一请求可以发生多次选择。 |
| `hits` | 选择该记忆的去重请求数，不超过 `requests` 或 `selections`。 |
| `bytes` | 渲染上下文的总字节数，包含所有已提供的修订版本。 |
| `cuts` | 被截断的选择次数，不超过 `selections`。 |
| `revisions` | 该记忆各精确修订版本总量的完整数组。 |
| `revision` | 正整数修订版本标识，在该记忆内唯一。 |

所有计数都必须是非负 JSON 整数，不接受布尔值、字符串或小数。别名不能包含控制字符。
修订版本的选择次数、字节数和截断次数分别求和后，必须与记忆总量中的对应字段一致。
有字节数就必须有选择；记忆选择次数非零时，至少有一个命中请求。选择次数为零时，
命中请求数、字节数和截断次数也必须为零，此时可以使用空修订版本数组。已选择的记忆可以具有零渲染字节。

无效输入以状态码 2 退出。诊断会定位问题，例如 `memories[2].id`（重复标识，同时给出首次位置）、
`memories[0].bytes`（无效计数）或 `memories[0].revisions`（总量不一致）。空文件、缺失字段、
重复 JSON 对象字段、无效 JSON 和无效 UTF-8 都属于错误，不会被视为空数据。
两个输出文件必须彼此不同，且不能与输入文件相同；输出文件的父目录必须已存在。

## 输出解读

JSON 模式标签为 `powercontext.memory-selection-stats.v1`。百分比字段使用百分数数值，
而非比例小数：`80` 表示 80%。两种输出的占比及占比变化均保留六位小数，变化先计算再舍入。
字节数始终保留为精确整数。

| JSON 字段 | 含义 |
| --- | --- |
| `windows[].total_bytes` | 记忆总量之和，即字节占比的分母。 |
| `windows[].empty` | 记忆数组是否为空。 |
| `windows[].shares_comparable` | 当前窗口是否具有正分母。 |
| `byte_share_pct` | 记忆或修订版本的字节数除以所属窗口的分母，再乘以 100。 |
| `comparison.changes[].bytes_delta` | 第二个窗口减去第一个窗口，单位为字节。 |
| `comparison.changes[].byte_share_delta_pp` | 第二个占比减去第一个占比，单位为百分点。 |
| `comparison.new_memories` / `comparison.missing_memories` | 新增和缺失记忆的独立完整条目。 |

分母为零时，JSON 中的占比为 `null`，Markdown 中显示 `incomparable`。任一窗口的字节数为零时，
比较中的占比变化为 `null`，字节变化仍可查看。没有记忆的数据会单独标为空，与记忆非空但渲染
总字节数为零的情况区分。只有一份输入时，`comparison` 为 `null`。

## 验证演示

```bash
uv run --no-project --with pytest --with ruff python -m pytest \
  --confcutdir=tests/evaluation tests/evaluation/test_memory_selection_stats.py -q
uv run --no-project --with pytest --with ruff ruff check --no-fix \
  evaluation/memory/selection_stats.py tests/evaluation/test_memory_selection_stats.py
```

测试使用完整合成示例，核对上述计算，并比较 Markdown 和 JSON。测试会禁用 Python 的 site packages，
在没有模型凭据的情况下执行真实 CLI；不使用在线数据库、提供方或智能体客户端。
pytest 配置边界将无关的服务端测试夹具排除在独立工具测试之外。首次执行 `uv` 时可能需要下载测试工具；
运行分析器本身只依赖 Python 标准库。
