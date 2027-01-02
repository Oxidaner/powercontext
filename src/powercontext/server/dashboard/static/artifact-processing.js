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
  const closing = new WeakMap();
  const swapHandoffs = new WeakMap();
  const deniedStatuses = [401, 403, 404];
  const positionPattern = /^(0|[1-9]\d*)$/;
  let historyHandoff = null;

  function parsePositions(snapshot) {
    const {sourceCursor, sourceHead} = snapshot?.dataset ?? {};
    if (typeof sourceCursor !== 'string' || typeof sourceHead !== 'string') return null;
    if (!positionPattern.test(sourceCursor) || !positionPattern.test(sourceHead)) return null;
    // Compare exact journal positions, including values beyond Number.MAX_SAFE_INTEGER.
    const cursor = BigInt(sourceCursor);
    const head = BigInt(sourceHead);
    return cursor <= head ? {cursor, head} : null;
  }

  function batchTracker(root, state, saved = null) {
    const panel = root.querySelector('[data-batch]');
    if (!panel) return null;
    const track = root.querySelector('[data-batch-track]');
    const cancel = root.querySelector('[data-batch-cancel]');
    let target = saved?.target ?? null;
    let latest = saved?.latest ?? null;
    let current = false;
    let suspended = false;

    function render(displayTarget = target) {
      const active = displayTarget !== null;
      track.textContent = active ? track.dataset.reset : track.dataset.start;
      track.disabled = suspended || !current;
      cancel.hidden = panel.hidden = !active;
      cancel.disabled = suspended;
      const positions = root.querySelector('[data-processing-positions]');
      if (positions) positions.hidden = active;
      panel.querySelector('[data-batch-cursor]').textContent = active && latest ? latest.cursor : '';
      panel.querySelector('[data-batch-target]').textContent = active ? displayTarget : '';
      panel.querySelector('[data-batch-head]').textContent = active && latest ? latest.head : '';
      let message = '';
      if (active && current && latest) {
        message = latest.cursor >= displayTarget ? panel.dataset.complete : panel.dataset.pending;
        if (latest.head > displayTarget) message += ' ' + panel.dataset.newer;
      } else if (active) {
        message = panel.dataset.previous;
      }
      panel.querySelector('[data-batch-status]').textContent = message;
    }

    track.addEventListener('click', () => {
      if (suspended || !current || !latest) return;
      target = latest.head;
      render();
    });
    cancel.addEventListener('click', () => {
      if (suspended) return;
      target = null;
      render();
      const refresh = root.querySelector('[data-processing-refresh]');
      if (!track.disabled) {
        track.focus();
      } else if (refresh && !refresh.disabled) {
        refresh.focus();
      } else {
        state.refocus = true;
      }
    });

    render();

    return {
      observe(snapshot) {
        const reading = parsePositions(snapshot);
        current = reading !== null && (!latest || (reading.cursor >= latest.cursor && reading.head >= latest.head));
        if (current) latest = reading;
        render();
      },
      snapshot() {
        return target === null ? null : {target, latest};
      },
      setSuspended(flag) {
        suspended = flag;
        render();
      },
      hideForHistory() {
        // Omit tracked UI from history snapshots without discarding an active target before same-page swaps.
        current = false;
        render(null);
      },
      clear() {
        target = latest = null;
        current = false;
        suspended = false;
        render();
      },
    };
  }

  function closeDrawer(root) {
    const drawer = root.querySelector('[data-processing-drawer]');
    if (drawer && closing.has(drawer)) return closing.get(drawer);
    const instance = drawer && tabler.Offcanvas.getInstance(drawer);
    if (!instance) return Promise.resolve();
    if (!drawer.hasAttribute('aria-modal')) {
      instance.dispose();
      return Promise.resolve();
    }
    const closed = new Promise(resolve => {
      drawer.addEventListener('hidden.bs.offcanvas', () => {
        instance.dispose();
        closing.delete(drawer);
        resolve();
      }, {once: true});
      instance.hide();
    });
    closing.set(drawer, closed);
    return closed;
  }

  function clearForAccessLoss(root, state) {
    historyHandoff = null;
    state.controller?.abort();
    state.controller = null;
    clearTimeout(state.timer);
    state.navigation = null;
    state.suspended = false;
    state.refocus = false;
    state.batch?.clear();
    const feedback = root.querySelector('[data-processing-feedback]');
    const result = root.querySelector('[data-processing-result]');
    const refresh = root.querySelector('[data-processing-refresh]');
    if (feedback) feedback.textContent = root.dataset.denied;
    const drawer = root.querySelector('[data-processing-drawer]');
    const drawerOpen = Boolean(
      drawer && (closing.has(drawer) || (tabler.Offcanvas.getInstance(drawer) && drawer.hasAttribute('aria-modal'))),
    );
    if (!drawerOpen) {
      void closeDrawer(root);
      result?.replaceChildren();
      if (refresh) refresh.disabled = false;
      root.removeAttribute('aria-busy');
      return;
    }
    if (refresh) refresh.disabled = true;
    void closeDrawer(root).then(() => {
      if (!root.isConnected || state.suspended || state.controller) return;
      result?.replaceChildren();
      if (refresh) refresh.disabled = false;
      root.removeAttribute('aria-busy');
    });
  }

  function expire(root, state, expiresAt = 0) {
    clearTimeout(state.timer);
    const snapshot = root.querySelector('[data-processing-snapshot]');
    if (!snapshot?.dataset.expires) return;
    const remaining = expiresAt - performance.now();
    if (remaining > 0) {
      state.timer = setTimeout(() => expire(root, state, expiresAt), remaining);
      return;
    }
    root.querySelectorAll('[data-processing-executor]').forEach(node => {
      node.textContent = root.dataset.stale;
    });
  }

  async function load(root, state) {
    state.controller?.abort();
    const controller = new AbortController();
    state.controller = controller;
    const feedback = root.querySelector('[data-processing-feedback]');
    const result = root.querySelector('[data-processing-result]');
    const refresh = root.querySelector('[data-processing-refresh]');
    refresh.disabled = true;
    root.setAttribute('aria-busy', 'true');
    const requestedAt = performance.now();
    const deadline = setTimeout(() => controller.abort(), 3500);
    try {
      const response = await fetch(root.dataset.url, {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if (deniedStatuses.includes(response.status)) {
        await closeDrawer(root);
        if (!root.isConnected || state.controller !== controller || state.suspended) return;
        result.replaceChildren();
        state.batch?.clear();
        feedback.textContent = root.dataset.denied;
        return;
      }
      if (!response.ok) throw new Error('unavailable');
      const content = document.createElement('template');
      content.innerHTML = await response.text();
      const snapshot = content.content.querySelector('[data-processing-snapshot]');
      if (!snapshot || snapshot.dataset.scope !== root.dataset.scope || snapshot.dataset.family !== root.dataset.family) {
        throw new Error('foreign_snapshot');
      }
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      await closeDrawer(root);
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      result.replaceChildren(content.content);
      feedback.textContent = '';
      const button = root.querySelector('[data-processing-details]');
      const drawer = root.querySelector('[data-processing-drawer]');
      button.addEventListener('click', () => {
        button.setAttribute('aria-expanded', 'true');
        tabler.Offcanvas.getOrCreateInstance(drawer).show();
      });
      drawer.addEventListener('hidden.bs.offcanvas', () => {
        button.setAttribute('aria-expanded', 'false');
        if (button.isConnected && !state.suspended) button.focus();
      });
      // Using request start conservatively includes time spent fetching and rendering the snapshot.
      const lifetime = Date.parse(snapshot.dataset.expires) - Date.parse(snapshot.dataset.queried);
      expire(root, state, requestedAt + lifetime);
      state.batch?.observe(snapshot);
    } catch {
      if (!root.isConnected || state.controller !== controller || state.suspended) return;
      state.batch?.observe(null);
      feedback.textContent = root.dataset.error + (result.childElementCount ? ' ' + root.dataset.previous : '');
    } finally {
      clearTimeout(deadline);
      if (root.isConnected && state.controller === controller && !state.suspended) {
        refresh.disabled = false;
        root.removeAttribute('aria-busy');
        if (state.refocus) {
          state.refocus = false;
          if (document.activeElement === document.body) {
            const track = root.querySelector('[data-batch-track]');
            (track && !track.disabled ? track : refresh).focus();
          }
        }
      }
    }
  }

  function mount(saved = null) {
    const handoff = saved && typeof saved === 'object' && 'batch' in saved ? saved : historyHandoff;
    historyHandoff = null;
    for (const [root, state] of instances) {
      if (!root.isConnected) {
        state.controller?.abort();
        clearTimeout(state.timer);
        void closeDrawer(root);
        instances.delete(root);
      }
    }
    document.querySelectorAll('[data-artifact-processing]').forEach(root => {
      if (instances.has(root)) return;
      const sameTarget = handoff && root.dataset.scope === handoff.scope && root.dataset.family === handoff.family;
      const state = {
        controller: null,
        timer: null,
        suspended: false,
        navigation: null,
        refocus: false,
        pathname: location.pathname,
        batch: null,
      };
      state.batch = batchTracker(root, state, sameTarget ? handoff.batch : null);
      instances.set(root, state);
      root.querySelector('[data-processing-refresh]').addEventListener('click', () => load(root, state));
      expire(root, state);
      void load(root, state);
    });
  }

  // Scope discovery can detect an expired session without replacing the workspace.
  document.addEventListener('powercontext:access-denied', () => {
    for (const [root, state] of instances) {
      if (!root.isConnected) continue;
      clearForAccessLoss(root, state);
    }
  });

  document.addEventListener('htmx:beforeRequest', event => {
    const path = event.detail.pathInfo?.finalRequestPath || event.detail.pathInfo?.requestPath;
    if (!path) return;
    const url = new URL(path, location.href);
    for (const [root, state] of instances) {
      if (!event.detail.target?.contains(root)) continue;
      const scope = url.searchParams.get('scope');
      const family = url.pathname === '/dashboard/methods' ? url.searchParams.get('kind') || 'experience' : null;
      const scopeChanged = url.searchParams.has('scope') && scope !== root.dataset.scope;
      if (url.pathname !== location.pathname || scopeChanged || (family && family !== root.dataset.family)) {
        state.suspended = true;
        state.batch?.setSuspended(true);
        root.querySelector('[data-processing-refresh]').disabled = true;
        const navigation = event.detail.xhr;
        state.navigation = navigation;
        state.controller?.abort();
        state.controller = null;
        void closeDrawer(root).then(() => {
          if (state.suspended && state.navigation === navigation) {
            root.querySelector('[data-processing-result]')?.replaceChildren();
          }
        });
      }
    }
  });

  // In-place note selection swaps #notes-browser, while search and state filters swap #workspace.
  // Carry the fixed target only across matching same-Scope/same-family swaps bound to that request.
  document.addEventListener('htmx:beforeSwap', event => {
    const {target, xhr, shouldSwap} = event.detail;
    if (!shouldSwap || !xhr || !['notes-browser', 'workspace'].includes(target?.id)) return;
    if (deniedStatuses.includes(xhr.status)) return;
    for (const [root, state] of instances) {
      if (state.suspended || !target.contains(root)) continue;
      const batch = state.batch?.snapshot();
      if (batch) {
        swapHandoffs.set(xhr, {
          scope: root.dataset.scope,
          family: root.dataset.family,
          container: target.id,
          batch,
        });
        break;
      }
    }
  });

  document.addEventListener('htmx:afterSwap', event => {
    const {xhr, elt} = event.detail;
    const saved = swapHandoffs.get(xhr);
    if (!saved || elt?.id !== saved.container) return;
    swapHandoffs.delete(xhr);
    mount(saved);
  });

  document.addEventListener('htmx:afterRequest', event => {
    const {xhr} = event.detail;
    // If navigation ended without replacing this component (error, disconnect, 204, or cancelled swap), resume or deny.
    for (const [root, state] of instances) {
      if (!root.isConnected || !state.suspended || state.navigation !== xhr) continue;
      if (deniedStatuses.includes(xhr.status)) {
        clearForAccessLoss(root, state);
        continue;
      }
      state.navigation = null;
      state.suspended = false;
      state.batch?.setSuspended(false);
      void load(root, state);
    }
  });

  document.addEventListener('htmx:responseError', event => {
    const {xhr, target} = event.detail;
    if (!xhr || !deniedStatuses.includes(xhr.status)) return;
    for (const [root, state] of instances) {
      if (root.isConnected && target?.contains(root)) {
        clearForAccessLoss(root, state);
      }
    }
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    for (const [root, state] of instances) {
      if (event.detail.elt !== root && !event.detail.elt.contains(root)) continue;
      state.suspended = true;
      state.controller?.abort();
      state.controller = null;
      clearTimeout(state.timer);
      void closeDrawer(root);
      instances.delete(root);
    }
  });

  document.addEventListener('htmx:beforeHistorySave', () => {
    // Cached pages must not restore an open drawer, tracked UI, or a process-local execution claim.
    for (const [root, state] of instances) {
      state.suspended = true;
      state.controller?.abort();
      state.controller = null;
      clearTimeout(state.timer);
      void closeDrawer(root);
      state.batch?.hideForHistory();
      root.querySelector('[data-processing-result]')?.replaceChildren();
    }
  });

  document.addEventListener('htmx:historyCacheMiss', event => {
    // History requests skip htmx:afterRequest, including on access loss or network disconnect.
    const {xhr} = event.detail;
    if (!xhr) return;
    for (const [root, state] of instances) {
      if (!root.isConnected) continue;
      state.navigation = xhr;
      xhr.addEventListener('loadend', () => {
        if (!root.isConnected || state.navigation !== xhr) return;
        if (deniedStatuses.includes(xhr.status)) {
          clearForAccessLoss(root, state);
          return;
        }
        state.navigation = null;
        state.suspended = false;
        state.batch?.setSuspended(false);
        void load(root, state);
      }, {once: true});
    }
  });

  document.addEventListener('htmx:historyCacheMissLoad', event => {
    const {path, xhr} = event.detail;
    if (!path || !xhr) return;
    const url = new URL(path, location.href);
    for (const [root, state] of instances) {
      if (state.navigation !== xhr) continue;
      const batch = state.batch?.snapshot();
      const scope = url.searchParams.get('scope');
      const sameScope = !url.searchParams.has('scope') || scope === root.dataset.scope;
      if (batch && url.pathname === state.pathname && sameScope) {
        historyHandoff = {scope: root.dataset.scope, family: root.dataset.family, batch};
        break;
      }
    }
  });

  window.addEventListener('pagehide', () => {
    historyHandoff = null;
    for (const [root, state] of instances) {
      state.suspended = true;
      state.controller?.abort();
      state.controller = null;
      clearTimeout(state.timer);
      state.batch?.clear();
      root.querySelector('[data-processing-result]')?.replaceChildren();
    }
  });

  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    for (const [root, state] of instances) {
      if (!root.isConnected) continue;
      state.suspended = false;
      state.batch?.setSuspended(false);
      void load(root, state);
    }
  });

  document.addEventListener('htmx:load', () => mount());
  document.addEventListener('DOMContentLoaded', () => mount());
})();
