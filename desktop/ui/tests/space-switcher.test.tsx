/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { TopBar } from "../src/app/TopBar";
import {
  previewDesktopState,
  previewRemoteConnectionId,
} from "../src/app/preview-data";
import type { ScopePage } from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

vi.unmock("radix-ui");

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function connection(generation = 1, connectionId?: string) {
  const state = previewDesktopState(null, "en", connectionId);
  state.generation = state.active!.generation = generation;
  state.active!.report.supportedOperations.push("list_scopes", "get_scope");
  return state;
}

function space(scope_id: string, title = "Release Assistant") {
  return { ...connection().active!.scope!, scope_id, title };
}

async function openPicker() {
  const user = userEvent.setup();
  const onSelectScope = vi.fn(async () => undefined);
  const props = {
    language: "en" as const,
    onManageConnections: vi.fn(),
    onSelectScope,
  };
  const { rerender } = render(<TopBar {...props} state={connection()} />);
  const trigger = screen.getByRole("button", { name: /Current memory space/ });
  trigger.focus();
  await user.keyboard("{Enter}");
  const search = await screen.findByRole("textbox", {
    name: "Search spaces by name",
  });
  expect(document.activeElement).toBe(search);
  return {
    user,
    trigger,
    search,
    onSelectScope,
    switchServer: () =>
      rerender(
        <TopBar {...props} state={connection(2, previewRemoteConnectionId)} />,
      ),
  };
}

test("Radix keeps spaces in the query, navigates namesakes, cancels and selects by keyboard", async () => {
  const title = "Release Assistant " + "LongTitle".repeat(20);
  const prefix = "team-".repeat(30);
  const east = space(prefix + "east", title);
  const west = space(prefix + "west", title);
  vi.spyOn(desktopApi, "scopes").mockImplementation(async (_, query) => ({
    items: query === "lease Assist" ? [east, west] : [],
  }));
  const { user, trigger, search, onSelectScope } = await openPicker();
  await user.hover(screen.getByRole("menuitemradio", { checked: true }));
  await user.hover(search);
  expect(document.activeElement).toBe(search);
  await user.keyboard("lease Assist");
  const first = await screen.findByRole("menuitemradio", {
    name: title + " " + east.scope_id,
  });
  const second = screen.getByRole("menuitemradio", {
    name: title + " " + west.scope_id,
  });
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(first);
  await user.keyboard("{ArrowUp}");
  expect(document.activeElement).toBe(search);
  await user.keyboard("{ArrowUp}");
  expect(document.activeElement).toBe(second);
  await user.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(trigger));
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(second.isConnected).toBe(false);
  await user.keyboard("{Enter}lease Assist");
  const target = await screen.findByRole("menuitemradio", { name: /west$/ });
  await user.keyboard("{ArrowDown}{ArrowDown}");
  await waitFor(() => expect(document.activeElement).toBe(target));
  await user.keyboard("{Enter}");
  expect(onSelectScope).toHaveBeenCalledWith(1, west.scope_id);
  expect(screen.queryByRole("menu")).toBeNull();
});

test("deduplicates search pages, resets cursors and restores the initial list when cleared", async () => {
  const first = space("east");
  const second = space("west");
  const scopes = vi
    .spyOn(desktopApi, "scopes")
    .mockImplementation(async (_, query, cursor) => {
      if (!query)
        return { items: [space("other", "Other")], next_cursor: "browse" };
      if (query === "Release")
        return cursor
          ? { items: [first, second, second] }
          : { items: [first], next_cursor: "release" };
      return { items: [second], next_cursor: "assistant" };
    });
  const { user, search } = await openPicker();
  await screen.findByText("Other");
  await user.keyboard("Release");
  expect(screen.queryByText("Other")).toBeNull();
  const more = await screen.findByRole("menuitem", {
    name: "Load more spaces",
  });
  await user.keyboard("{ArrowDown}{ArrowDown}");
  await waitFor(() => expect(document.activeElement).toBe(more));
  await user.keyboard("{Enter}");
  expect(scopes).toHaveBeenLastCalledWith(1, "Release", "release");
  expect(await screen.findByText("west")).toBeTruthy();
  expect(document.activeElement).toBe(
    screen.getByRole("menuitemradio", { name: /west/ }),
  );
  expect(screen.getAllByRole("menuitemradio")).toHaveLength(2);
  await user.type(search, " Assist");
  await screen.findByText("west");
  expect(scopes).toHaveBeenLastCalledWith(1, "Release Assist", null);
  expect(screen.queryByText("east")).toBeNull();
  await user.clear(search);
  await screen.findByText("Other");
  expect(scopes).toHaveBeenLastCalledWith(1, "", null);
  expect(screen.queryByText("west")).toBeNull();
  expect(screen.getByRole("menuitemradio", { checked: true })).toBeTruthy();
});

test("ignores late results from a superseded query and a previous service", async () => {
  let resolveOld!: (page: ScopePage) => void;
  let resolveServer!: (page: ScopePage) => void;
  const scopes = vi
    .spyOn(desktopApi, "scopes")
    .mockImplementation(async (generation, query) => {
      if (generation === 2) return { items: [space("new-server")] };
      if (query === "Re")
        return new Promise((resolve) => {
          resolveOld = resolve;
        });
      if (query === "Release")
        return new Promise((resolve) => {
          resolveServer = resolve;
        });
      return { items: query ? [space("current")] : [] };
    });
  const { user, switchServer, onSelectScope } = await openPicker();
  await user.keyboard("Re");
  await waitFor(() => expect(scopes).toHaveBeenCalledWith(1, "Re", null));
  await user.keyboard("le");
  await screen.findByText("current");
  await act(async () =>
    resolveOld({ items: [space("stale")], next_cursor: "stale" }),
  );
  expect(screen.getByText("current")).toBeTruthy();
  expect(screen.queryByText("stale")).toBeNull();
  expect(screen.queryByText("Load more spaces")).toBeNull();
  await user.keyboard("ase");
  await waitFor(() => expect(scopes).toHaveBeenCalledWith(1, "Release", null));
  switchServer();
  await screen.findByText("new-server");
  await act(async () => resolveServer({ items: [space("old-server")] }));
  expect(screen.getByText("new-server")).toBeTruthy();
  expect(screen.queryByText("old-server")).toBeNull();
  expect(onSelectScope).not.toHaveBeenCalled();
});

test("clearing while loading another page ignores its late failure and restores keyboard access", async () => {
  let failPage!: (error: unknown) => void;
  const pendingPage = new Promise<ScopePage>((_, reject) => {
    failPage = reject;
  });
  vi.spyOn(desktopApi, "scopes").mockImplementation(
    async (_, query, cursor) => {
      if (cursor) return pendingPage;
      if (!query) return { items: [space("original", "Other")] };
      return { items: [space("target")], next_cursor: "next" };
    },
  );
  const { user, search, onSelectScope } = await openPicker();
  await user.keyboard("Release");
  await user.click(
    await screen.findByRole("menuitem", { name: "Load more spaces" }),
  );
  await user.clear(search);
  await screen.findByText("Other");
  await act(async () => failPage({ code: "network" }));
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
  expect(screen.queryByText("Load more spaces")).toBeNull();
  expect(onSelectScope).not.toHaveBeenCalled();
  await user.keyboard("Release");
  await screen.findByText("target");
  await user.keyboard("{Enter}");
  expect(onSelectScope).toHaveBeenCalledWith(1, "target");
});

test("empty results, transient failure and retry never select the unrelated active space", async () => {
  const scopes = vi
    .spyOn(desktopApi, "scopes")
    .mockResolvedValueOnce({ items: [] })
    .mockResolvedValueOnce({ items: [] })
    .mockRejectedValueOnce({ code: "network" })
    .mockResolvedValueOnce({ items: [space("target")] });
  const { user, search, trigger, onSelectScope } = await openPicker();
  await user.keyboard("absent");
  await screen.findByText("No spaces match this name.");
  expect(screen.queryByRole("menuitemradio")).toBeNull();
  await user.keyboard("{Enter}");
  await user.type(search, "{Control>}a{/Control}Release");
  await screen.findByText("Unable to reach the Server.");
  expect(screen.queryByText("No spaces match this name.")).toBeNull();
  expect(search).toHaveProperty("value", "Release");
  await user.click(screen.getByRole("menuitem", { name: "Retry" }));
  await screen.findByText("target");
  expect(document.activeElement).toBe(search);
  expect(scopes).toHaveBeenLastCalledWith(1, "Release", null);
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
  expect(onSelectScope).not.toHaveBeenCalled();
  await user.click(search);
  await user.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(trigger));
  expect(trigger.textContent).toBe("Default space");
});
