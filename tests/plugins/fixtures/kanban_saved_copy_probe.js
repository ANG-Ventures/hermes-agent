// The board's saved copy, its marks, and one request per load (t_1c3c0f20).
// Loads the shipped bundle under node with a small hook runtime. Every ``open()`` is a new page load on
// the same browser storage. Prints "PASS". Run via:
//   node kanban_saved_copy_probe.js <path-to-bundle> <case>
"use strict";
const fs = require("fs");
const assert = require("assert");
const bundle = fs.readFileSync(process.argv[2], "utf8");
const same = (a, b) => a && b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
const tick = () => new Promise((r) => setTimeout(r, 1));

const disk = new Map();
const localStorage = {
  getItem: (k) => (disk.has(k) ? disk.get(k) : null), setItem: (k, v) => { disk.set(k, String(v)); },
  removeItem: (k) => { disk.delete(k); }, key: (i) => [...disk.keys()][i] ?? null, get length() { return disk.size; },
};
const copies = () => [...disk.keys()].filter((k) => k.startsWith("hermes.kanban.savedBoard:"));

const card = (id, status) => ({ id, status, title: "title of " + id, latest_summary: "private summary" });
const board = (cards, more) => Object.assign({
  latest_event_id: 1, tenants: [], assignees: ["bob"],
  columns: ["todo", "ready", "done"].map((name) => ({ name, tasks: cards.filter((c) => c.status === name) })),
}, more);
const server = {
  user: "ann", config: {}, boards: [{ slug: "default", total: 2 }, { slug: "ops", total: 1 }],
  board: () => Promise.resolve(board([card("t_1", "todo"), card("t_2", "ready")])),
};

// One page load. ``render()`` runs the page until nothing changes; ``node(test)`` finds what it shows.
function open(search) {
  let cells = [], at = 0, effects = [], tree = null, Page = null;
  const calls = [], asked = (path) => calls.filter((c) => c.method === "GET" && c.path === path);
  const cell = (init) => { const i = at++; if (!(i in cells)) cells[i] = init(); return cells[i]; };
  const hooks = {
    useState(init) {
      const c = cell(() => {
        const s = { v: typeof init === "function" ? init() : init };
        s.set = (n) => { s.v = typeof n === "function" ? n(s.v) : n; };
        return s;
      });
      return [c.v, c.set];
    },
    useRef: (v) => cell(() => ({ current: v })),
    useMemo(fn, deps) { const c = cell(() => ({})); if (!same(c.deps, deps)) { c.v = fn(); c.deps = deps; } return c.v; },
    useCallback: (fn, deps) => hooks.useMemo(() => fn, deps),
    useEffect(fn, deps) {
      const c = cell(() => ({}));
      if (!same(c.deps, deps)) { c.deps = deps; effects.push(() => { if (c.off) c.off(); c.off = fn(); }); }
    },
  };
  class Component {}
  const React = Object.assign({ Component, createElement: (type, props, ...kids) => ({ type, props: props || {}, kids }) }, hooks);
  function fetchJSON(url, init) {
    const u = new URL(url, "http://x"), path = u.pathname.replace("/api/plugins/kanban", "");
    const method = (init && init.method) || "GET";
    calls.push({ method, path, url, body: init && init.body });
    if (method !== "GET") return Promise.resolve({ results: [] });
    if (path === "/api/auth/me") {
      return server.user ? Promise.resolve({ provider: "basic", org_id: "", user_id: server.user })
        : Promise.reject(Object.assign(new Error("401"), { status: 401 }));
    }
    if (path === "/config") return Promise.resolve(server.config);
    if (path === "/boards") return Promise.resolve({ boards: server.boards });
    if (path === "/board") return server.board(u.searchParams);
    if (path.startsWith("/tasks/")) {
      return u.searchParams.get("board") === "ops" ? Promise.resolve({ task: { id: "t_9" } })
        : Promise.reject(Object.assign(new Error("404"), { status: 404 }));
    }
    return Promise.resolve({});
  }
  const listeners = {};
  const api = { logout: () => { calls.push({ method: "POST", path: "/auth/logout" }); return Promise.resolve(); } };
  global.PopStateEvent = class {};
  global.window = {
    location: { search: search || "", href: "http://x/kanban" + (search || "") }, innerWidth: 1440, localStorage,
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); }, removeEventListener() {},
    dispatchEvent() {}, history: { state: null, replaceState() {} },
    __HERMES_PLUGIN_SDK__: {
      React, hooks, fetchJSON, api, buildWsUrl: () => new Promise(() => {}),
      components: Object.fromEntries(["Card", "CardContent", "Badge", "Button", "Input", "Label", "Select", "SelectOption",
        "Checkbox"].map((n) => [n, n])),
      utils: { cn: (...a) => a.filter(Boolean).join(" "), timeAgo: String },
    },
    __HERMES_PLUGINS__: { register: (_name, page) => { Page = page; } },
  };
  new Function(bundle)();
  const page = {
    api, calls, asked, listeners,
    async render(turns = 12) {
      for (let i = 0; i < turns; i++) {
        at = 0; effects = [];
        tree = Page({});
        if (tree.type.name === "KanbanPage") tree = tree.type(tree.props);
        effects.forEach((run) => run());
        await tick();
      }
      return page;
    },
    node(test, from) {
      const walk = (n) => {
        if (Array.isArray(n)) { for (const k of n) { const hit = walk(k); if (hit) return hit; } return null; }
        if (!n || typeof n !== "object") return null;
        return test(n) ? n : walk(n.kids);
      };
      return walk(from || tree);
    },
    text: (n) => (Array.isArray(n) ? n.map(page.text).join("") : n && typeof n === "object" ? page.text(n.kids) : n == null || n === false ? "" : String(n)),
    // What one component shows on its own at its first render (the page is done with after this).
    first(n) { cells = []; at = 0; return n.type(n.props); },
    columns() { const n = page.node((x) => x.type && x.type.name === "BoardColumns"); return n && n.props; },
    ids() { const c = page.columns(); return c && c.board.columns.flatMap((col) => col.tasks.map((t) => t.id)); },
    mark() { const n = page.node((x) => x.props["data-kanban-old"]); return n && n.props["data-kanban-old"]; },
    notDone() { const n = page.node((x) => "data-kanban-not-done" in x.props); return n && page.text(n); },
  };
  return page;
}

const later = () => { let done; const p = new Promise((res, rej) => { done = { res, rej }; }); return Object.assign(p, done); };
async function opened() { const p = await open().render(); assert.strictEqual(p.mark(), null); return p; }

const cases = {
  async one_request_per_load() {
    server.config = { default_tenant: "alpha", include_archived_by_default: true };
    let p = await open().render(20);
    assert.deepStrictEqual([p.asked("/board").length, p.asked("/boards").length], [1, 1]);
    assert.match(p.asked("/board")[0].url, /tenant=alpha/);
    // A card link that names no board looks through the list of boards: the page's own.
    p = await open("?task=t_9").render(30);
    assert.deepStrictEqual([p.asked("/board").length, p.asked("/boards").length], [1, 1]);
    assert.match(p.asked("/board")[0].url, /board=ops/);
  },

  async saved_copy_shows_at_once_and_is_marked() {
    await opened();
    const answer = later();
    server.board = () => answer;
    const p = await open().render();
    assert.deepStrictEqual(p.ids(), ["t_1", "t_2"], "the saved copy shows while the board loads");
    assert.strictEqual(p.mark(), "updating");
    answer.res(board([card("t_3", "todo")]));
    await p.render();
    assert.deepStrictEqual(p.ids(), ["t_3"]);
    assert.strictEqual(p.mark(), null, "the mark goes with the copy");
    assert.ok(![...disk.values()].some((v) => v.includes("private summary")), "a copy holds only what a card draws");
  },

  async copy_is_of_one_user_and_one_board() {
    await opened();
    assert.strictEqual(copies().length, 1);
    server.board = () => new Promise(() => {});
    disk.set("hermes.kanban.selectedBoard", "ops");
    assert.strictEqual((await open().render()).columns(), null, "another board has no copy yet");
    disk.delete("hermes.kanban.selectedBoard");
    server.user = "eve";
    assert.strictEqual((await open().render()).columns(), null, "another user never sees it");
    assert.deepStrictEqual(copies(), [], "and it is deleted");
    server.user = "ann";
    assert.strictEqual((await open().render()).columns(), null);
  },

  async failed_refresh_keeps_the_mark() {
    await opened();
    server.board = () => Promise.reject(new Error("502"));
    let p = await open().render();
    assert.deepStrictEqual(p.ids(), ["t_1", "t_2"]);
    assert.strictEqual(p.mark(), "failed");
    assert.match(p.text(p.node((x) => x.props["data-kanban-old"])), /not the current board/);
    // The same for a board that was current until its refresh failed.
    server.board = () => Promise.resolve(board([card("t_1", "todo")]));
    const retry = p.node((x) => x.type === "button" && p.text(x) === "Try again");
    retry.props.onClick();
    await p.render();
    assert.strictEqual(p.mark(), null);
    server.board = () => Promise.reject(new Error("502"));
    p.node((x) => x.type && x.type.name === "BoardToolbar").props.onRefresh();
    await p.render();
    assert.strictEqual(p.mark(), "failed");
    assert.deepStrictEqual(p.ids(), ["t_1"]);
  },

  async sign_out_wipes_the_copy() {
    const p = await opened();
    assert.strictEqual(copies().length, 1, "a load leaves one copy");
    const other = open();              // a second tab, whose board answers after the sign-out
    const answer = later();
    server.board = () => answer;
    await other.render();
    await p.api.logout();
    assert.deepStrictEqual(copies(), [], "sign-out deletes it");
    assert.ok(p.calls.some((c) => c.path === "/auth/logout"), "and still signs out");
    other.listeners.storage.forEach((fn) => fn({ key: "hermes.kanban.signedOut" }));
    answer.res(board([card("t_1", "todo")]));
    await other.render();
    assert.deepStrictEqual(copies(), [], "an answer that lands later writes none");
  },

  async actions_wait_for_the_server_board() {
    const writes = (p) => p.calls.filter((c) => c.method !== "GET");
    await opened();
    let answer = later();
    server.board = () => answer;
    let p = await open().render();
    p.columns().onMove("t_1", "ready");
    await p.render();
    assert.deepStrictEqual(writes(p), [], "nothing is sent from the saved copy");
    answer.res(board([card("t_1", "todo"), card("t_2", "ready")]));
    await p.render();
    assert.deepStrictEqual(writes(p).map((c) => [c.method, c.path, JSON.parse(c.body).status]), [["PATCH", "/tasks/t_1", "ready"]]);

    // The card moved since the copy: the move the person saw is not the move it would be.
    answer = later();
    p = await open().render();
    p.columns().onMove("t_1", "ready");
    p.columns().onDelete("t_2");
    answer.res(board([card("t_1", "done")]));
    await p.render();
    assert.deepStrictEqual(writes(p), []);
    assert.match(p.notDone(), /Nothing was changed/);

    // No current board to be had, on a copy and on a board whose refresh failed.
    server.board = () => Promise.reject(new Error("502"));
    p = await open().render();
    p.columns().onMove("t_1", "ready");
    await p.render();
    assert.deepStrictEqual(writes(p), []);
    assert.match(p.notDone(), /could not be loaded/);
  },

  // A card away from the screen has no inner elements, and still everything a person or a script finds it by.
  async undrawn_card_can_be_found_focused_and_dragged() {
    global.IntersectionObserver = class {};
    const many = Array.from({ length: 60 }, (_, i) => card("t_" + i, "todo"));
    server.board = () => Promise.resolve(board(many));
    const p = await opened();
    const columns = p.node((x) => x.type && x.type.name === "BoardColumns");
    assert.strictEqual(p.ids().length, 60, "counts, filters and select-all see every card");
    const TaskCard = p.node((x) => x.type && x.type.name === "TaskCard",
      p.first(p.node((x) => x.type && x.type.name === "Column", p.first(columns)))).type;
    const shown = (first) => p.first({ type: TaskCard, props: { task: many[59], first, toggleSelected() {}, onOpen() {} } });
    const full = shown(true), undrawn = shown(false);
    assert.ok(p.node((x) => x.type === "Card", full.kids));
    assert.strictEqual(p.node(() => true, undrawn.kids), null, "no elements inside");
    assert.strictEqual(p.text(undrawn), "t_59\ntitle of t_59");
    for (const same of ["data-task-id", "draggable", "tabIndex", "role"]) {
      assert.strictEqual(undrawn.props[same], full.props[same], same);
    }
    assert.strictEqual(undrawn.props["data-task-id"], "t_59");
    assert.strictEqual(typeof undrawn.props.onKeyDown, "function");
  },
};

const watchdog = setTimeout(() => { console.error("timeout"); process.exit(1); }, 20000);
cases[process.argv[3]]().then(() => { clearTimeout(watchdog); console.log("PASS"); process.exit(0); },
  (e) => { console.error(e); process.exit(1); });
