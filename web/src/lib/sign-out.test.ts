// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "./api";

// Vitest's handle on the page: under Node 26 the global localStorage is Node's own, which is off.
declare const jsdom: { window: Window };

const fetchMock = vi.fn(() => new Promise<Response>(() => {}));

beforeEach(() => {
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

// The Kanban bundle is not loaded here, as in a tab that was never on a page with it.
it("signing out deletes the saved boards and signals the other tabs", () => {
  const storage = jsdom.window.localStorage;
  vi.stubGlobal("localStorage", storage);
  storage.setItem("hermes.kanban.savedBoard:u|default", "{}");
  storage.setItem("hermes.kanban.savedBoard:u|ops", "{}");
  storage.setItem("hermes.kanban.selectedBoard", "ops");

  void api.logout();

  expect(Object.keys(storage).sort()).toEqual([
    "hermes.kanban.selectedBoard",
    "hermes.kanban.signedOut",
  ]);
  expect(fetchMock).toHaveBeenCalledOnce();
});

it("signs out when storage is off", () => {
  vi.stubGlobal("localStorage", undefined);

  void api.logout();

  expect(fetchMock).toHaveBeenCalledOnce();
});
