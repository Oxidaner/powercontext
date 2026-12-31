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
(() => {
  const instances = new Map();

  function mount() {
    for (const [root, state] of instances) {
      if (root.isConnected) continue;
      state.clear();
      instances.delete(root);
    }
    document.querySelectorAll("[data-memory-compare]").forEach(root => {
      if (instances.has(root)) return;
      const labels = JSON.parse(root.dataset.labels);
      const status = root.querySelector("[data-similar-status]");
      const results = root.querySelector("[data-similar-results]");
      const comparison = root.querySelector("[data-similar-comparison]");
      const query = root.querySelector("[data-similar-query]");
      const search = root.querySelector("[data-similar-search]");
      const close = root.querySelector("[data-similar-close]");
      const state = {controller: null, sequence: 0, suspended: false, navigation: null, clear, search};
      instances.set(root, state);

      function clear() {
        state.sequence++;
        state.controller?.abort();
        results.replaceChildren();
        comparison.replaceChildren();
        comparison.hidden = true;
        query.querySelector("pre").textContent = "";
        query.hidden = true;
        status.textContent = "";
        close.hidden = true;
        search.disabled = false;
        root.removeAttribute("aria-busy");
      }

      async function read(action, extra = {}) {
        state.controller?.abort();
        const controller = new AbortController();
        state.controller = controller;
        const sequence = ++state.sequence;
        const params = new URLSearchParams({scope: root.dataset.scope, artifact: root.dataset.startId,
          revision: root.dataset.startRevision, ...extra});
        root.setAttribute("aria-busy", "true");
        try {
          const response = await fetch(`/dashboard/notes/${action}?${params}`, {
            method: action === "similar" ? "POST" : "GET", credentials: "same-origin",
            cache: "no-store", signal: controller.signal, headers: {Accept: "application/json"},
          });
          if (sequence !== state.sequence || !root.isConnected || state.suspended) return null;
          if ([401, 403].includes(response.status)) {
            for (const instance of instances.values()) instance.clear();
            status.textContent = labels.similar_memory_denied;
            return null;
          }
          if (!response.ok) throw new Error(response.status === 404 ? "unavailable" : "failed");
          const value = await response.json();
          if (sequence !== state.sequence || !root.isConnected || state.suspended) return null;
          if (value.scope !== root.dataset.scope) throw new Error("failed");
          return value;
        } catch (error) {
          if (sequence !== state.sequence || !root.isConnected || state.suspended) return null;
          throw error;
        } finally {
          if (sequence === state.sequence) root.removeAttribute("aria-busy");
        }
      }

      function revisionLink(entry) {
        const link = document.createElement("a");
        link.href = "/dashboard/notes?" + new URLSearchParams({scope: root.dataset.scope,
          artifact: entry.artifact_id, revision: entry.revision, lang: root.dataset.language});
        link.textContent = `${entry.kind} · ${entry.artifact_id} · ${labels.revision} ${entry.revision}`;
        return link;
      }

      async function compare(candidate) {
        comparison.hidden = false;
        comparison.textContent = labels.similar_memory_comparing;
        try {
          const value = await read("compare", {other: candidate.artifact_id, other_revision: candidate.revision});
          if (!value) return;
          comparison.replaceChildren();
          const message = document.createElement("p");
          message.textContent = value.identical ? labels.similar_memory_identical : labels.similar_memory_diff;
          comparison.append(message);
          const columns = document.createElement("div");
          columns.className = "row g-3";
          for (const [entry, tag, label] of [[value.left, "del", labels.similar_memory_removed],
            [value.right, "ins", labels.similar_memory_added]]) {
            const column = document.createElement("section");
            column.className = "col-md-6";
            const heading = document.createElement("h3");
            heading.className = "h4";
            heading.append(revisionLink(entry));
            const legend = document.createElement("p");
            legend.textContent = label;
            const text = document.createElement("pre");
            text.className = "note-text";
            for (const part of entry.parts) {
              const span = document.createElement(part.changed ? tag : "span");
              span.textContent = part.text;
              text.append(span);
            }
            column.append(heading, legend, text);
            columns.append(column);
          }
          comparison.append(columns);
        } catch (error) {
          comparison.textContent = error.message === "unavailable"
            ? labels.similar_memory_revision_missing : labels.similar_memory_compare_failed;
        }
      }

      search.addEventListener("click", async () => {
        clear();
        close.hidden = false;
        status.textContent = labels.similar_memory_searching;
        try {
          const value = await read("similar");
          if (!value) return;
          query.hidden = false;
          query.querySelector("pre").textContent = value.query;
          status.textContent = [value.shortened ? labels.similar_memory_shortened : "",
            value.candidates.length ? "" : labels.similar_memory_empty].filter(Boolean).join(" ");
          for (const candidate of value.candidates) {
            const row = document.createElement("li");
            row.className = "list-group-item";
            row.dataset.candidateId = candidate.artifact_id;
            row.append(revisionLink(candidate));
            const preview = document.createElement("p");
            preview.className = "note-text small my-2";
            preview.textContent = candidate.text;
            const button = document.createElement("button");
            button.type = "button";
            button.className = "btn btn-sm btn-outline-secondary";
            button.textContent = labels.similar_memory_compare;
            button.addEventListener("click", () => compare(candidate));
            row.append(preview, button);
            results.append(row);
          }
        } catch {
          status.textContent = labels.similar_memory_search_failed;
          const retry = document.createElement("button");
          retry.type = "button";
          retry.className = "btn btn-sm btn-outline-secondary mt-2";
          retry.textContent = labels.retry;
          retry.addEventListener("click", () => search.click());
          const row = document.createElement("li");
          row.className = "list-group-item";
          row.append(retry);
          results.append(row);
        }
      });
      close.addEventListener("click", () => {clear(); search.focus();});
    });
  }

  document.addEventListener("htmx:beforeRequest", event => {
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      state.clear();
      state.suspended = true;
      state.navigation = event.detail.xhr;
      state.search.disabled = true;
    }
  });
  document.addEventListener("htmx:afterRequest", event => {
    for (const [root, state] of instances) {
      if (!root.isConnected || state.navigation !== event.detail.xhr) continue;
      state.suspended = false;
      state.navigation = null;
      state.search.disabled = false;
    }
    if (![401, 403].includes(event.detail.xhr.status)) return;
    for (const state of instances.values()) state.clear();
  });
  document.addEventListener("htmx:beforeCleanupElement", event => {
    for (const [root, state] of instances) {
      if (!event.detail.elt.contains(root)) continue;
      state.clear();
      instances.delete(root);
    }
  });
  document.addEventListener("htmx:beforeHistorySave", () => {
    for (const state of instances.values()) state.clear();
  });
  document.addEventListener("htmx:load", mount);
  document.addEventListener("DOMContentLoaded", mount);
})();
