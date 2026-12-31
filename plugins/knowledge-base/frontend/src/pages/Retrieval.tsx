/*
Copyright (c) 2026 OceanBase.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/
import { useState } from "react";
import { Alert, Button, Card, Empty, Flex, Input, Select, Typography } from "@oceanbase/design";
import { SearchOutlined } from "@oceanbase/icons";
import { useDocumentChanges, useRetrieve } from "../hooks";
import { ApiError } from "../services";
import type { Hit, KB, Location } from "../types";
import { hitLocation, SearchHit } from "../components/SearchHit";
import { Failure } from "../components/Feedback";

const comparisonLimit = 5;
const hitKey = (hit: Hit) => JSON.stringify(hitLocation(hit));
type Column = { mode: string; label: string; search: ReturnType<typeof useRetrieve> };

function Comparison({
  columns,
  libraries,
  onOpen,
}: {
  columns: Column[];
  libraries: KB[];
  onOpen(location: Location): void;
}) {
  if (columns.some(({ search }) => search.error instanceof ApiError && [401, 403].includes(search.error.status))) {
    return <Alert type="warning" showIcon message="无权访问所选知识库，已清除对比结果。" />;
  }
  const complete = columns.every(({ search }) => search.isSuccess);
  const ranks = new Map<string, string[]>();
  const results = columns.map(({ search, ...column }) => {
    const hits = search.data?.hits.slice(0, comparisonLimit) ?? [];
    hits.forEach((hit, index) => {
      const key = hitKey(hit);
      ranks.set(key, [...(ranks.get(key) ?? []), `${column.label} #${index + 1}`]);
    });
    return { ...column, search, hits };
  });
  return (
    <div className="comparison-grid">
      {results.map(({ mode, label, search, hits }) => (
        <section key={mode} aria-label={label + "检索"} aria-busy={search.isPending}>
          <Flex vertical gap="small">
            <Typography.Text strong>{label}检索</Typography.Text>
            {search.isPending && <Typography.Text type="secondary">检索中…</Typography.Text>}
            {search.isError && (
              <>
                <Failure error={search.error} />
                <Button onClick={() => search.mutate(search.variables)}>重试{label}检索</Button>
              </>
            )}
            {search.isSuccess && !hits.length && <Typography.Text type="secondary">没有匹配结果</Typography.Text>}
            {hits.map((hit, index) => {
              const key = hitKey(hit);
              const matches = ranks.get(key)!;
              const name = hit.relative_path?.split("/").at(-1) || hit.document.artifact_id;
              return (
                <button key={key} className="comparison-hit" type="button" onClick={() => onOpen(hitLocation(hit))}>
                  <strong className="document-title" title={hit.relative_path ?? name}>#{index + 1} · {name}</strong>
                  <span>
                    {libraries.find((library) => library.scope_id === hit.scope_id)?.value.title} · v{hit.document.revision}
                  </span>
                  <span className="comparison-snippet">{hit.text}</span>
                  {matches.length > 1 ? (
                    <span className="comparison-ranks">{matches.join(" · ")}</span>
                  ) : complete && <span className="comparison-ranks">仅{label}检索</span>}
                </button>
              );
            })}
          </Flex>
        </section>
      ))}
    </div>
  );
}

export function Retrieval({
  space,
  libraries,
  initialScope,
  onOpen,
}: {
  space: string;
  libraries: KB[];
  initialScope?: string;
  onOpen(location: Location): void;
}) {
  const [scopes, setScopes] = useState<string[]>(initialScope ? [initialScope] : libraries.map((k) => k.scope_id));
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [submitted, setSubmitted] = useState<{ signature: string; compare: boolean }>();
  const mutation = useRetrieve();
  const columns = [
    { mode: "fts", label: "全文", search: useRetrieve(comparisonLimit) },
    { mode: "vector", label: "向量", search: useRetrieve(comparisonLimit) },
    { mode: "hybrid", label: "混合", search: useRetrieve(comparisonLimit) },
  ];
  const changes = useDocumentChanges(scopes);
  const signature = JSON.stringify({ space, scopes, query, mode, changes });
  const current = submitted?.signature === signature;
  const hits = current && !submitted.compare ? mutation.data?.hits : undefined;
  const valid = !!query.trim() && scopes.length > 0 && scopes.length <= 20;
  const invalidate = () => {
    setSubmitted((previous) => previous && { ...previous, signature: "" });
    mutation.reset();
    columns.forEach(({ search }) => search.reset());
  };
  const submit = (compare: boolean) => {
    if (!valid) return;
    setSubmitted({ signature, compare });
    if (compare) {
      mutation.reset();
      columns.forEach((column) => column.search.mutate({ space, scopes, query, mode: column.mode }));
    } else {
      columns.forEach(({ search }) => search.reset());
      mutation.mutate({ space, scopes, query, mode });
    }
  };
  return (
    <Flex vertical gap="middle">
      <Card title="检索测试">
        <Flex vertical gap="middle">
          <Typography.Text type="secondary">
            选择当前空间内的知识库，检查哪些分块能回答你的问题。仅展示检索结果，不生成回答。
          </Typography.Text>
          <Select
            aria-label="检索知识库"
            mode="multiple"
            value={scopes}
            onChange={(value) => {
              setScopes(value);
              invalidate();
            }}
            placeholder="选择知识库"
            options={libraries.map((k) => ({ value: k.scope_id, label: k.value.title }))}
          />
          <Flex gap="small" wrap>
            <Input
              style={{ flex: "1 1 220px" }}
              aria-label="检索问题"
              placeholder="例如：重启数据库前需要检查什么？"
              maxLength={2000}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                invalidate();
              }}
              onPressEnter={() => {
                if (!mutation.isPending) submit(false);
              }}
            />
            <Select
              aria-label="检索方式"
              value={mode}
              style={{ minWidth: 130 }}
              onChange={(value) => {
                setMode(value);
                invalidate();
              }}
              options={[
                { value: "hybrid", label: "混合检索" },
                { value: "fts", label: "全文检索" },
                { value: "vector", label: "向量检索" },
              ]}
            />
            <Button
              type="primary"
              icon={<SearchOutlined aria-hidden />}
              loading={mutation.isPending}
              disabled={!valid}
              onClick={() => submit(false)}
            >
              检索
            </Button>
            <Button disabled={!valid} onClick={() => submit(true)}>对比检索</Button>
          </Flex>
          <Typography.Text type="secondary">
            请选择 1–20 个知识库。对比检索展示三种方式各自的前 5 个分块，点击结果可定位原文。
          </Typography.Text>
        </Flex>
      </Card>
      {current && (submitted.compare ? (
        <Comparison columns={columns} libraries={libraries} onOpen={onOpen} />
      ) : <Failure error={mutation.error} />)}
      {submitted && !current && (
        <Alert type="info" showIcon message="内容或检索条件已变化，请重新检索。" />
      )}
      {hits && <Typography.Text type="secondary">找到 {hits.length} 个相关分块</Typography.Text>}
      {hits?.map((hit) => (
        <SearchHit
          key={hitKey(hit)}
          hit={hit}
          library={libraries.find((k) => k.scope_id === hit.scope_id)?.value.title}
          onOpen={onOpen}
        />
      ))}
      {hits?.length === 0 && <Empty description="没有匹配结果，请调整关键词或知识库范围" />}
      {!submitted && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="输入问题，验证知识库的召回效果" />}
    </Flex>
  );
}
