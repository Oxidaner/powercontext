/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

// Manage explicit Context preview submissions, clipboard fidelity, and navigation races.
(() => {
  const states = new WeakMap();
  const encoder = new TextEncoder();
  let activeNavXhr = null;
  let historyRestorePending = false;
  let historyRestoreFailed = false;

  function stateFor(view) {
    let state = states.get(view);
    if (!state) {
      state = { controller: null, content: null };
      states.set(view, state);
    }
    return state;
  }

  function currentView() {
    return document.querySelector("[data-preview]");
  }

  function scopeMatchesView(view) {
    if (!view || !view.isConnected || historyRestorePending || historyRestoreFailed) return false;
    const form = view.querySelector("[data-preview-form]");
    const picker = document.getElementById("scope");
    if (!form || !picker) return false;
    const scope = form.dataset.scope || "";
    if (!scope || picker.value !== scope) return false;
    const urlScope = new URLSearchParams(window.location.search).get("scope");
    if (urlScope !== null && urlScope !== scope) return false;
    return true;
  }

  function syncSubmit(view) {
    if (!view) return;
    const submit = view.querySelector("[data-preview-submit]");
    if (!submit) return;
    const state = stateFor(view);
    submit.disabled = Boolean(state.controller) || !scopeMatchesView(view);
  }

  function hideAlerts(form) {
    for (const alert of form.querySelectorAll("[role=alert]")) alert.hidden = true;
    for (const field of form.querySelectorAll("[aria-invalid]")) field.removeAttribute("aria-invalid");
  }

  function clear(view, { statusMessage = null, danger = false } = {}) {
    if (!view) return;
    const state = stateFor(view);
    if (state.controller) {
      state.controller.abort();
      state.controller = null;
    }
    state.content = null;
    const form = view.querySelector("[data-preview-form]");
    const status = view.querySelector("[data-status]");
    const size = view.querySelector("[data-size]");
    const text = view.querySelector("[data-text]");
    const copy = view.querySelector("[data-copy]");
    const copyStatus = view.querySelector("[data-copy-status]");
    const receipt = view.querySelector("[data-receipt]");
    const missing = view.querySelector("[data-no-receipt]");
    const invalid = view.querySelector("[data-invalid-receipt]");
    const selected = view.querySelector("[data-selected]");
    const omitted = view.querySelector("[data-omitted]");

    if (form) hideAlerts(form);
    if (status) {
      status.classList.toggle("text-danger", danger);
      status.textContent = statusMessage !== null ? statusMessage : (status.dataset.idle || "");
    }
    if (size) size.textContent = "";
    if (text) {
      text.textContent = "";
      text.hidden = true;
    }
    if (copy) copy.disabled = true;
    if (copyStatus) copyStatus.textContent = "";
    if (receipt) receipt.hidden = true;
    if (missing) missing.hidden = true;
    if (invalid) invalid.hidden = true;
    if (selected) selected.replaceChildren();
    if (omitted) omitted.replaceChildren();
    syncSubmit(view);
  }

  function appendCell(row, value, { code = null, reason = null } = {}) {
    const cell = row.insertCell();
    if (reason) cell.dataset.omissionReason = reason;
    cell.textContent = value;
    if (code && code !== value) {
      const detail = document.createElement("div");
      detail.className = "small text-secondary font-monospace";
      detail.textContent = code;
      cell.append(detail);
    }
  }

  function fillEmptyRow(body, message) {
    const cell = body.insertRow().insertCell();
    cell.colSpan = body.closest("table").tHead.rows[0].cells.length;
    cell.textContent = message;
  }

  function parseReasons(view) {
    const raw = view.dataset.reasons;
    if (!raw) return {};
    try {
      return JSON.parse(raw);
    } catch {
      return {};
    }
  }

  function render(view, result, budget) {
    const empty = result.status === "empty" && result.content === null;
    if (!empty && (result.status !== "ready" || typeof result.content !== "string")) {
      throw new Error("invalid preview payload");
    }
    const state = stateFor(view);
    const status = view.querySelector("[data-status]");
    const size = view.querySelector("[data-size]");
    const text = view.querySelector("[data-text]");
    const copy = view.querySelector("[data-copy]");
    const receiptCard = view.querySelector("[data-receipt]");
    const missing = view.querySelector("[data-no-receipt]");
    const invalid = view.querySelector("[data-invalid-receipt]");
    const selectedBody = view.querySelector("[data-selected]");
    const omittedBody = view.querySelector("[data-omitted]");

    const content = result.content ?? "";
    const bytes = encoder.encode(content).byteLength;
    state.content = empty ? null : content;
    size.textContent = `${bytes} / ${budget} B (UTF-8)`;
    text.textContent = content;
    text.hidden = empty;
    copy.disabled = empty;
    status.classList.remove("text-danger");

    const receipt = result.receipt;
    if (empty) {
      const budgetReasons = Array.isArray(receipt?.budget_omission_reasons) ? receipt.budget_omission_reasons : [];
      if (budgetReasons.length > 0) {
        status.textContent = (status.dataset.emptyBudget || "").replace("{reasons}", budgetReasons.join(", "));
      } else if (receipt?.no_matches) {
        status.textContent = status.dataset.emptyNoMatches || "";
      } else {
        status.textContent = status.dataset.emptyUnknown || "";
      }
    } else {
      status.textContent = "";
    }

    if (result.receipt_invalid) {
      invalid.hidden = false;
      return;
    }
    if (!receipt) {
      missing.hidden = false;
      return;
    }

    const selectedItems = Array.isArray(receipt.selected) ? receipt.selected : [];
    if (!selectedItems.length) {
      fillEmptyRow(selectedBody, selectedBody.dataset.empty || "");
    } else {
      for (const item of selectedItems) {
        const row = selectedBody.insertRow();
        appendCell(row, item.family);
        appendCell(row, item.scope_id);
        appendCell(row, `${item.artifact_id} @${item.revision}`);
        appendCell(row, typeof item.rendered_bytes === "number" ? `${item.rendered_bytes} B` : (selectedBody.dataset.unknown || "—"));
        appendCell(row, item.truncated ? (selectedBody.dataset.truncated || "") : (selectedBody.dataset.full || ""));
      }
    }

    const reasons = parseReasons(view);
    const omittedGroups = Array.isArray(receipt.omitted) ? receipt.omitted : [];
    if (!omittedGroups.length) {
      fillEmptyRow(omittedBody, omittedBody.dataset.empty || "");
    } else {
      const noneMark = omittedBody.dataset.none || "—";
      for (const group of omittedGroups) {
        const row = omittedBody.insertRow();
        const label = reasons[group.reason] || group.reason;
        appendCell(row, group.family);
        appendCell(row, label, { code: group.reason, reason: group.reason });
        appendCell(row, group.reason === "not_retrieved" ? noneMark : String(group.count));
      }
    }
    receiptCard.hidden = false;
  }

  function showEntryLimitError(view, maxEntries) {
    const form = view.querySelector("[data-preview-form]");
    const alert = form?.querySelector("#family-limit-error");
    if (!alert) return;
    const template = maxEntries ? alert.dataset.withLimit : alert.dataset.generic;
    alert.textContent = maxEntries && template ? template.replace("{limit}", String(maxEntries)) : (template || alert.textContent);
    alert.hidden = false;
  }

  function validateForm(view, form) {
    const queryField = form.elements.query;
    const budgetField = form.elements.max_bytes;
    const query = queryField.value;
    const families = new FormData(form).getAll("family");
    const entryLimit = Number(form.dataset.entryLimit || "5");
    const rawBudget = budgetField.value.trim();
    const parsedBudget = /^\d+$/.test(rawBudget) ? Number(rawBudget) : Number.NaN;

    const validQuestion = query.trim().length > 0 && Array.from(query).length <= 8192;
    const hasFamily = families.length > 0;
    const withinLimit = families.length <= entryLimit;
    const validBudget =
      budgetField.validity.valid &&
      Number.isInteger(parsedBudget) &&
      parsedBudget >= 512 &&
      parsedBudget <= 32768;

    const questionError = form.querySelector("#question-error");
    const familyError = form.querySelector("#family-error");
    const limitError = form.querySelector("#family-limit-error");
    const budgetError = form.querySelector("#budget-error");

    questionError.hidden = validQuestion;
    if (!validQuestion) queryField.setAttribute("aria-invalid", "true");

    familyError.hidden = hasFamily;
    if (!withinLimit) {
      showEntryLimitError(view, entryLimit);
    } else if (limitError) {
      limitError.hidden = true;
    }

    budgetError.hidden = validBudget;
    if (!validBudget) budgetField.setAttribute("aria-invalid", "true");

    if (!validQuestion || !hasFamily || !withinLimit || !validBudget) return null;
    return { scope_id: form.dataset.scope, query, families, max_bytes: parsedBudget };
  }

  function abortActiveNavigation(exceptXhr) {
    if (activeNavXhr && activeNavXhr !== exceptXhr) {
      const stale = activeNavXhr;
      activeNavXhr = null;
      stale.abort();
    }
  }

  function handleFormEdit(event) {
    const form = event.target?.closest?.("[data-preview-form]");
    if (!form) return;
    const view = form.closest("[data-preview]");
    if (view) clear(view);
  }

  document.addEventListener("input", handleFormEdit);
  document.addEventListener("change", event => {
    if (event.target?.id === "scope") {
      const view = currentView();
      if (!view) return;
      view.querySelector("[data-preview-form]")?.reset();
      clear(view);
      return;
    }
    handleFormEdit(event);
  }, true);

  document.addEventListener("dashboard:session-expired", () => {
    const view = currentView();
    if (!view) return;
    const status = view.querySelector("[data-status]");
    clear(view, { statusMessage: status?.dataset.denied || "", danger: true });
  });

  document.addEventListener("htmx:beforeRequest", event => {
    if (event.detail?.target?.id !== "workspace") return;
    abortActiveNavigation(event.detail.xhr);
    activeNavXhr = event.detail.xhr;
    historyRestorePending = false;
    historyRestoreFailed = false;
    const view = currentView();
    if (view) {
      const state = stateFor(view);
      if (state.controller) {
        state.controller.abort();
        state.controller = null;
      }
      syncSubmit(view);
    }
  });

  document.addEventListener("htmx:historyCacheMiss", event => {
    const xhr = event.detail?.xhr || null;
    abortActiveNavigation(xhr);
    activeNavXhr = xhr;
    historyRestorePending = true;
    historyRestoreFailed = false;
    const view = currentView();
    if (view) {
      const state = stateFor(view);
      if (state.controller) {
        state.controller.abort();
        state.controller = null;
      }
      syncSubmit(view);
    }
  });

  document.addEventListener("htmx:historyRestore", () => {
    activeNavXhr = null;
    historyRestorePending = false;
    historyRestoreFailed = false;
    const view = currentView();
    if (view) clear(view);
  });

  document.addEventListener("htmx:historyCacheMissLoadError", event => {
    if (event.detail?.xhr && activeNavXhr && event.detail.xhr !== activeNavXhr) return;
    activeNavXhr = null;
    historyRestorePending = false;
    historyRestoreFailed = true;
    const networkError = document.getElementById("network-error");
    if (networkError) networkError.hidden = false;
    const view = currentView();
    if (view) {
      const status = view.querySelector("[data-status]");
      clear(view, { statusMessage: status?.dataset.failed || "", danger: true });
    }
  });

  document.addEventListener("htmx:afterRequest", event => {
    if (event.detail?.xhr && event.detail.xhr === activeNavXhr) {
      activeNavXhr = null;
    }
    const view = currentView();
    if (view) syncSubmit(view);
  });

  document.addEventListener("htmx:beforeCleanupElement", event => {
    const elt = event.detail?.elt;
    if (!elt) return;
    const view = elt.matches?.("[data-preview]") ? elt : elt.querySelector?.("[data-preview]");
    if (view) {
      const state = states.get(view);
      if (state?.controller) {
        state.controller.abort();
        state.controller = null;
      }
      state && (state.content = null);
    }
  });

  document.addEventListener("htmx:load", event => {
    const elt = event.detail?.elt;
    if (!elt || elt === document.body || elt.id === "workspace") {
      historyRestorePending = false;
      historyRestoreFailed = false;
      const view = currentView();
      if (view) syncSubmit(view);
    }
  });

  document.addEventListener("submit", async event => {
    const form = event.target;
    if (!form?.matches?.("[data-preview-form]")) return;
    event.preventDefault();
    const view = form.closest("[data-preview]");
    if (!view || !scopeMatchesView(view)) return;
    const submit = form.querySelector("[data-preview-submit]");
    if (submit.disabled) return;

    clear(view);
    const payload = validateForm(view, form);
    if (!payload) return;

    const state = stateFor(view);
    const controller = new AbortController();
    state.controller = controller;
    const status = view.querySelector("[data-status]");
    status.classList.remove("text-danger");
    status.textContent = status.dataset.pending || "";
    syncSubmit(view);

    try {
      const response = await fetch(form.action, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
      if (state.controller !== controller || controller.signal.aborted || !scopeMatchesView(view)) return;
      if (!response.ok) {
        let errorPayload = null;
        try {
          errorPayload = await response.json();
        } catch {
          errorPayload = null;
        }
        if (state.controller !== controller || controller.signal.aborted || !scopeMatchesView(view)) return;
        state.controller = null;
        if (response.status === 422 && errorPayload?.error === "context_assembly_entry_limit") {
          clear(view, { statusMessage: status.dataset.idle || "", danger: false });
          showEntryLimitError(view, errorPayload.max_entries || null);
          return;
        }
        const message = [401, 403].includes(response.status) ? status.dataset.denied : status.dataset.failed;
        clear(view, { statusMessage: message || "", danger: true });
        return;
      }
      const result = await response.json();
      if (state.controller !== controller || controller.signal.aborted || !scopeMatchesView(view)) return;
      state.controller = null;
      render(view, result, payload.max_bytes);
      syncSubmit(view);
    } catch {
      if (state.controller !== controller || controller.signal.aborted || !view.isConnected) return;
      state.controller = null;
      clear(view, { statusMessage: status.dataset.failed || "", danger: true });
    }
  });

  document.addEventListener("click", async event => {
    const button = event.target?.closest?.("[data-preview] [data-copy]");
    if (!button || button.disabled) return;
    const view = button.closest("[data-preview]");
    const state = stateFor(view);
    const copyStatus = view.querySelector("[data-copy-status]");
    if (typeof state.content !== "string") return;
    const copiedContent = state.content;
    try {
      await navigator.clipboard.writeText(copiedContent);
      if (view.isConnected && state.content === copiedContent && copyStatus) {
        copyStatus.textContent = copyStatus.dataset.copied || "";
      }
    } catch {
      if (view.isConnected && state.content === copiedContent && copyStatus) {
        copyStatus.textContent = copyStatus.dataset.failed || "";
      }
    }
  });

  const initial = currentView();
  if (initial) clear(initial);
})();
