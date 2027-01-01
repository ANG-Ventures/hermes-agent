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
  user: "ann", provider: "basic", base: "", config: {}, lists: () => Promise.resolve({ boards: server.boards }), boards: [{ slug: "default", total: 2 }, { slug: "ops", total: 1 }],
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
    if (method === "DELETE" && server.refuseDelete) {
      return Promise.reject(Object.assign(new Error("409"), { body: '{"detail":"archive it instead","code":"linear_no_hard_delete"}' }));
    }
    if (method !== "GET") return server.write ? server.write() : Promise.resolve({ results: [] });
    if (path === "/api/auth/me") {
      return server.user ? Promise.resolve({ provider: server.provider, org_id: "", user_id: server.user })
        : Promise.reject(Object.assign(new Error("401"), { status: 401 }));
    }
    if (path === "/config") return Promise.resolve(server.config);
    if (path === "/boards") return server.lists();
    if (path === "/board") return server.board(u.searchParams);
    if (path.startsWith("/tasks/") && server.task) return Promise.resolve({ task: server.task });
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
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); }, 
    removeEventListener(name, fn) { listeners[name] = (listeners[name] || []).filter((x) => x !== fn); },
    dispatchEvent() {}, history: { state: null, replaceState() {} }, __HERMES_BASE_PATH__: server.base,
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
    first(n) { cells = []; return page.again(n); },
    again(n) { at = 0; return n.type(n.props); },
    named(name, from) { return page.node((x) => x.type && x.type.name === name, from); },
    // The open card's panel, as a page of its own. ``press`` is one of its buttons.
    async panel(id) {
      page.columns().onOpen(id);
      await page.render();
      let { type, props } = page.named("TaskDrawer");
      const pageCells = cells, own = [], editors = {};
      const draw = async () => {
        cells = own;
        for (let i = 0; i < 4; i++) { at = 0; effects = []; panel.tree = type(props); effects.forEach((run) => run()); await tick(); }
        cells = pageCells;
      };
      const panel = { async press(label) {
        await draw();
        const detail = page.named("TaskDetail", panel.tree), actions = page.named("StatusActions", detail.type(detail.props));
        cells = [];
        const row = page.again(actions);
        cells = pageCells;
        page.node((x) => x.type === "Button" && page.text(x) === label, row).props.onClick();
        await page.render();
      },
      // The refusal the open card shows beside its buttons, or null. ``more`` changes the panel's props.
      async refused(more) {
        props = Object.assign({}, props, more);
        await draw();
        const detail = page.named("TaskDetail", panel.tree);
        cells = [];
        const note = page.node((x) => "data-kanban-refused" in x.props, page.again(detail));
        cells = pageCells;
        return note;
      },
      // One editor of the open card, as last drawn; null when it is not on the screen (and then its state is gone).
      async editor(name) {
        for (let i = 0; i < 3; i++) {
          await draw();
          const detail = page.named("TaskDetail", panel.tree), n = detail && page.named(name, detail.type(detail.props));
          if (!n) { delete editors[name]; return null; }
          cells = editors[name] = editors[name] || [];
          effects = [];
          panel[name] = page.again(n);
          effects.forEach((run) => run());
          cells = pageCells;
          await tick();
        }
        return panel[name];
      },
      async reload(eventTick) { props = Object.assign({}, props, { eventTick }); await draw(); },
      draw };
      return panel;
    },
    writes: () => calls.filter((c) => c.method !== "GET"),
    // Answers the open question with yes.
    async yes() { page.named("KanbanDialogs").props.dialogProps.onConfirm(); await page.render(); },
    columns() { const n = page.node((x) => x.type && x.type.name === "BoardColumns"); return n && n.props; },
    ids() { const c = page.columns(); return c && c.board.columns.flatMap((col) => col.tasks.map((t) => t.id)); },
    mark() { const n = page.node((x) => x.props["data-kanban-old"]); return n && n.props["data-kanban-old"]; },
    notDone() { const n = page.node((x) => "data-kanban-not-done" in x.props); return n && page.text(n); },
  };
  return page;
}

const later = () => { let done; const p = new Promise((res, rej) => { done = { res, rej }; }); return Object.assign(p, done); };
async function opened() { const p = await open().render(); assert.strictEqual(p.mark(), null); return p; }

// An open card that takes key presses (t_60604770). ``escape`` goes as in the browser: the field's own
// handler, then React draws, then the window's listener.
async function openCard() {
  server.task = Object.assign(card("t_2", "ready"), { body: "old", assignee: "bob", priority: 1 });
  const p = await opened(), panel = await p.panel("t_2"), e = { p, panel, closed: 0 };
  let shown = null;
  global.document = { querySelector: (css) => {
    assert.strictEqual(css, ".hermes-kanban-drawer [data-kanban-editing]");
    return p.node((x) => x.props["data-kanban-editing"] !== undefined, [panel.tree, shown]);
  } };
  e.draw = async (name) => {
    await panel.draw();
    shown = name ? await panel.editor(name) : null;
    return shown && p.node((x) => x.type === "textarea" || x.type === "Input", shown);
  };
  e.edit = async (name) => {
    const detail = p.named("TaskDetail", panel.tree), from = name === "TitleEditor" ? detail.type(detail.props) : await panel.editor(name);
    p.node((x) => x.props.onClick && /edit|drawer-title-text/.test(x.props.className || "") && x.type !== "Button", from).props.onClick();
  };
  e.beside = () => e.panel.tree.props.onClick();  // a click on the shade
  e.escape = async (on, name, repeat = false) => {
    const key = { key: "Escape", repeat, defaultPrevented: false, preventDefault() { key.defaultPrevented = true; } };
    if (on && on.props.onKeyDown) on.props.onKeyDown(key);
    const left = await e.draw(name);
    p.listeners.keydown.forEach((fn) => fn(key));
    return left;
  };
  await panel.refused({ onClose: () => { e.closed++; } });
  return e;
}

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
    assert.deepStrictEqual(other.ids(), ["t_1", "t_2"]);
    assert.ok(p.calls.some((c) => c.path === "/auth/logout"), "and still signs out");
    other.listeners.storage.forEach((fn) => fn({ key: "hermes.kanban.signedOut" }));
    await other.render();
    assert.strictEqual(other.columns(), null, "the other tab takes its copy off the screen");
    answer.res(board([card("t_1", "todo")]));
    await other.render();
    assert.deepStrictEqual(copies(), [], "an answer that lands later writes none");
  },

  async actions_wait_for_the_server_board() {
    const writes = (p) => p.writes();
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

  async no_copy_without_a_sign_in() {
    await opened();
    server.user = "local";
    server.provider = "loopback";  // what the server answers for a dashboard nobody signs in to
    await opened();
    assert.deepStrictEqual(copies(), []);
  },

  async copy_is_of_one_dashboard() {
    server.base = "/team-a";
    await opened();
    server.base = "/team-b";
    server.board = () => new Promise(() => {});
    assert.strictEqual((await open().render()).columns(), null, "same name, same origin, another dashboard");
  },

  async copy_that_never_fits_leaves_the_others() {
    await opened();
    disk.set("hermes.kanban.selectedBoard", "ops");
    server.board = () => Promise.resolve(board([Object.assign(card("t_1", "todo"), { title: "x".repeat(2000001) })]));
    await opened();
    assert.deepStrictEqual(copies().map((k) => k.split("|")[1]), ["default"]);
  },

  async selection_from_an_old_board_is_checked() {
    await opened();
    let answer = later();
    server.board = () => answer;
    let p = await open().render();
    p.columns().toggleSelected("t_1", true);
    p.columns().toggleSelected("t_2", true);
    answer.res(board([card("t_2", "ready")]));  // t_1 was archived since the copy
    await p.render();
    assert.deepStrictEqual([...p.columns().selectedIds], ["t_2"]);

    // Picked, then hidden by a filter, then the refresh fails: nothing is known about the card.
    server.board = () => Promise.resolve(board([card("t_1", "todo"), card("t_2", "ready")]));
    p = await opened();
    p.columns().toggleSelected("t_1", true);
    server.board = () => Promise.resolve(board([card("t_2", "ready")]));
    p.named("BoardToolbar").props.setAssigneeFilter("bob");
    await p.render();
    assert.deepStrictEqual([...p.columns().selectedIds], ["t_1"], "a filter keeps the selection");
    server.board = () => Promise.reject(new Error("502"));
    p.named("BoardToolbar").props.onRefresh();
    await p.render();
    server.board = () => Promise.resolve(board([card("t_2", "ready")]));
    p.named("BulkActionBar").props.onDelete(1);
    await p.render();
    assert.strictEqual(p.named("KanbanDialogs").props.dialogState, null, "it does not even ask");
    assert.match(p.notDone(), /Nothing was changed/);
  },

  async card_is_checked_again_after_the_question() {
    const ask = async (start) => {
      server.board = () => Promise.resolve(board([card("t_1", "todo"), card("t_2", "ready")]));
      const p = await opened();
      p.columns().toggleSelected("t_1", true);
      await p.render();
      start(p);
      await p.render();
      assert.ok(p.named("KanbanDialogs").props.dialogState, "it asks");
      return p;
    };
    for (const start of [(p) => p.columns().onDelete("t_1"), (p) => p.columns().onDeleteSelected(1),
      (p) => p.columns().onMove("t_1", "archived"), (p) => p.named("BulkActionBar").props.onApply({ archive: true }, "Archive?")]) {
      let p = await ask(start);
      server.board = () => Promise.resolve(board([card("t_1", "done"), card("t_2", "ready")]));  // no event told the page
      await p.yes();
      assert.deepStrictEqual(p.writes(), [], "it was finished while the question was open");
      assert.match(p.notDone(), /t_1/);
      p = await ask(start);
      await p.yes();
      assert.strictEqual(p.writes().length, 1, "and unchanged it goes through");
    }
  },

  // t_a7ce49f5: "Archive instead?" is a question of its own, asked after the delete was confirmed.
  async card_is_checked_again_after_archive_instead() {
    server.refuseDelete = true;
    const posts = (p) => p.writes().filter((c) => c.method === "POST").map((c) => JSON.parse(c.body));
    for (const [ids, start] of [[["t_1"], (p) => p.columns().onDelete("t_1")],
      [["t_1", "t_2"], (p) => p.columns().onDeleteSelected(2)]]) {
      for (const changes of [true, false]) {
        server.board = () => Promise.resolve(board([card("t_1", "todo"), card("t_2", "ready")]));
        const p = await opened();
        ids.forEach((id) => p.columns().toggleSelected(id, true));
        await p.render();
        start(p);
        await p.render();
        await p.yes();
        assert.strictEqual(p.named("KanbanDialogs").props.dialogProps.title, "Archive instead?");
        if (changes) server.board = () => Promise.resolve(board([card("t_1", "running"), card("t_2", "ready")]));  // no event told the page
        await p.yes();
        assert.deepStrictEqual(posts(p), changes ? [] : [{ ids, archive: true }]);
        if (changes) assert.match(p.notDone(), /t_1/);
      }
    }
  },

  // window.prompt stops the page, so what changed behind it is only known to the server.
  async card_is_checked_again_after_the_prompt() {
    const one = (to) => (p) => p.columns().onMove("t_1", to), many = (to) => (p) => p.columns().onMoveSelected(to);
    for (const [start, asks, typed, field] of [[one("done"), true, "shipped", "summary"], [many("done"), true, "shipped", "summary"],
      [one("scheduled"), false, "2030-01-01T00:00:00Z", "wake_at"], [many("scheduled"), false, "2030-01-01T00:00:00Z", "wake_at"]]) {
      for (const changes of [true, false]) {
        server.board = () => Promise.resolve(board([card("t_1", "todo"), card("t_2", "ready")]));
        const p = await opened();
        ["t_1", "t_2"].forEach((id) => p.columns().toggleSelected(id, true));
        await p.render();
        let prompts = 0;
        window.prompt = () => {
          prompts++;
          if (changes) server.board = () => Promise.resolve(board([card("t_1", "running"), card("t_2", "ready")]));
          return typed;
        };
        start(p);
        await p.render();
        if (asks) await p.yes();
        assert.strictEqual(prompts, 1);
        assert.strictEqual(p.writes().length, changes ? 0 : 1);
        if (changes) assert.match(p.notDone(), /t_1/);
        else assert.ok(JSON.parse(p.writes()[0].body)[field], "what was typed is sent");
      }
    }
    // The bulk bar asks one question and prompts for nothing: its check is after that question.
    server.board = () => Promise.resolve(board([card("t_1", "todo")]));
    const p = await opened();
    p.columns().toggleSelected("t_1", true);
    await p.render();
    p.named("BulkActionBar").props.onApply({ status: "done" }, "Mark 1 task(s) as done?");
    await p.render();
    server.board = () => Promise.resolve(board([card("t_1", "ready")]));
    await p.yes();
    assert.deepStrictEqual(p.writes(), []);
  },

  async open_card_is_checked_again_after_its_questions() {
    for (const [label, status] of [["Archive", "archived"], ["Complete", "done"], ["Block", "blocked"]]) {
      for (const behind of ["dialog", "prompt", null]) {
        if (behind === "prompt" && status !== "done") continue;
        server.task = card("t_2", "ready");
        server.board = () => Promise.resolve(board([card("t_1", "todo"), card("t_2", "ready")]));
        const p = await opened(), panel = await p.panel("t_2");
        const move = () => { server.board = () => Promise.resolve(board([card("t_1", "todo"), card("t_2", "running")])); };  // no event told the page
        window.prompt = () => { if (behind === "prompt") move(); return "shipped"; };
        await panel.press(label);
        assert.ok(p.named("KanbanDialogs").props.dialogState, "it asks");
        if (behind === "dialog") move();
        const before = p.named("TaskDrawer").props.eventTick;
        await p.yes();
        assert.deepStrictEqual(p.writes().map((c) => [c.path, JSON.parse(c.body).status]), behind ? [] : [["/tasks/t_2", status]]);
        const drawer = p.named("TaskDrawer").props;
        if (behind) {
          assert.match(p.notDone(), /t_2/);
          assert.match(p.text(drawer.notDoneNote), /t_2/, "the panel says so too");
          assert.ok(drawer.eventTick > before, "and loads the card again");
        } else if (status === "done") assert.strictEqual(JSON.parse(p.writes()[0].body).summary, "shipped");
      }
    }
    // A button that asks nothing sends at once.
    server.board = () => Promise.resolve(board([card("t_2", "ready")]));
    const p = await opened(), panel = await p.panel("t_2");
    server.board = () => Promise.reject(new Error("502"));
    await panel.press("→ triage");
    assert.strictEqual(p.writes().length, 1);
  },

  async open_card_shows_why_a_save_was_refused() {
    server.task = card("t_2", "ready");
    server.board = () => Promise.resolve(board([card("t_1", "todo"), card("t_2", "ready")]));
    const says = "Parent t_1 is not done";
    const refuse = () => Promise.reject(new Error('409: {"detail":"' + says + '"}'));
    const p = await opened(), panel = await p.panel("t_2");
    server.write = refuse;
    await panel.press("→ triage");
    let note = await panel.refused();
    assert.ok(note, "the panel says the save was refused");
    assert.ok(p.text(note).includes(says), "in the server's words");
    assert.strictEqual(note.props.role, "alert");
    assert.ok(await panel.refused({ eventTick: 7 }), "a reload of the card keeps it");
    assert.strictEqual(await panel.refused({ taskId: "t_1" }), null, "another card does not show it");
    assert.ok(await panel.refused({ taskId: "t_2" }));

    server.write = null;
    await panel.press("→ triage");
    assert.strictEqual(await panel.refused(), null, "the next save that works clears it");

    server.write = refuse;
    await panel.press("→ triage");
    note = await panel.refused();
    p.node((x) => x.type === "button", note).props.onClick();
    assert.strictEqual(await panel.refused(), null, "and it can be dismissed");
  },

  async editor_closes_only_after_a_save_that_worked() {
    const refuse = () => Promise.reject(new Error('409: {"detail":"not now"}'));
    const field = (p, tree) => p.node((x) => x.type === "textarea" || x.type === "Input", tree);
    const opens = (p, tree) => p.node((x) => x.props.onClick && /edit/.test(x.props.className || "") && x.type !== "Button", tree);
    for (const [name, typed, sent] of [["BodyEditor", "a long text", { body: "a long text" }], ["AssigneeEditor", "eve", { assignee: "eve" }],
      ["PriorityEditor", "7", { priority: 7 }], ["ModelEditor", "some-model", { model_override: "some-model" }],
      ["TitleEditor", "new title", { title: "new title" }]]) {
      server.task = Object.assign(card("t_2", "ready"), { body: "old", assignee: "bob", priority: 1 });
      const p = await opened(), panel = await p.panel("t_2");
      const start = async () => {
        if (name !== "TitleEditor") { opens(p, await panel.editor(name)).props.onClick(); return; }
        await panel.draw();
        const detail = p.named("TaskDetail", panel.tree);
        p.node((x) => x.props.className === "hermes-kanban-drawer-title-text", detail.type(detail.props)).props.onClick();
      };
      const shown = async () => { const tree = await panel.editor(name), f = tree && field(p, tree); return f ? f.props.value : null; };
      const save = async () => {
        const tree = await panel.editor(name), button = p.node((x) => x.type === "Button" && p.text(x) === "Save", tree);
        if (button) button.props.onClick();
        else field(p, tree).props.onKeyDown({ key: "Enter", preventDefault() {} });
        await p.render();
      };
      await start();
      field(p, await panel.editor(name)).props.onChange({ target: { value: typed } });
      assert.strictEqual(await shown(), typed);

      server.write = refuse;
      await save();
      assert.strictEqual(await shown(), typed, name + " keeps what was typed after a refusal");
      assert.match(p.text(await panel.refused()), /not now/);

      // The card changes behind the editor, and then a reload of it fails.
      server.task = Object.assign({}, server.task, { title: "t", body: "theirs", assignee: "zoe", priority: 3, model_override: "other" });
      await panel.reload(8);
      assert.strictEqual(await shown(), typed, name + " keeps it through a reload");
      const answer = server.task;
      server.task = null;
      await panel.reload(9);
      assert.strictEqual(await shown(), typed, name + " keeps it when a reload fails");
      server.task = answer;
      await panel.reload(10);

      server.write = null;
      await save();
      assert.deepStrictEqual(JSON.parse(p.writes().pop().body), sent);
      assert.strictEqual(await shown(), null, name + " closes after a save that worked");
      if (name === "BodyEditor") {
        await start();
        assert.strictEqual(await shown(), "theirs", "opened again, it starts from the card");
      }
    }
  },

  async escape_cancels_a_one_line_editor_only() {
    for (const name of ["TitleEditor", "AssigneeEditor", "PriorityEditor", "ModelEditor"]) {
      const e = await openCard();
      await e.edit(name);
      (await e.draw(name)).props.onChange({ target: { value: "7" } });
      assert.ok(!await e.escape(await e.draw(name), name), name + " is cancelled");
      assert.strictEqual(e.closed, 0, name + " only");
      assert.deepStrictEqual(e.p.writes(), []);
      await e.edit(name);
      assert.notStrictEqual((await e.draw(name)).props.value, "7", name + " starts again without the cancelled text");
      assert.ok(await e.escape(null, name));
      assert.strictEqual(e.closed, 0, name + " is open and the focus is beside it");
    }
  },

  async escape_keeps_a_description_being_edited() {
    const e = await openCard();
    await e.edit("BodyEditor");
    (await e.draw("BodyEditor")).props.onChange({ target: { value: "a long text" } });
    for (const on of [await e.draw("BodyEditor"), null]) {  // in the box, and beside it
      assert.strictEqual((await e.escape(on, "BodyEditor")).props.value, "a long text");
      assert.strictEqual(e.closed, 0);
    }
  },

  async escape_keeps_a_half_written_comment() {
    const e = await openCard();
    const box = () => e.p.node((x) => /^Add a comment/.test(x.props.placeholder || ""), e.panel.tree);
    box().props.onChange({ target: { value: "a comment" } });
    await e.draw();
    await e.escape(box());
    assert.strictEqual(box().props.value, "a comment");
    assert.strictEqual(e.closed, 0);
  },

  async escape_closes_the_panel_with_nothing_open() {
    let e = await openCard();
    await e.escape(null);
    assert.strictEqual(e.closed, 1);
    e = await openCard();
    await e.escape(e.p.node((x) => /^Add a comment/.test(x.props.placeholder || ""), e.panel.tree));
    assert.strictEqual(e.closed, 1, "an empty comment box is no open editor");
    e = await openCard();
    await e.edit("AssigneeEditor");
    await e.escape(await e.draw("AssigneeEditor"), "AssigneeEditor");
    await e.escape(null, "AssigneeEditor");
    assert.strictEqual(e.closed, 1, "the next Escape after a cancel");
  },

  async held_escape_cancels_the_editor_only() {
    const e = await openCard();
    await e.edit("AssigneeEditor");
    assert.ok(!await e.escape(await e.draw("AssigneeEditor"), "AssigneeEditor"));
    await e.escape(null, "AssigneeEditor", true);
    assert.strictEqual(e.closed, 0, "the key is still down");
    await e.escape(null, "AssigneeEditor");
    assert.strictEqual(e.closed, 1, "pressed again");
  },

  async click_beside_the_panel_keeps_text_being_edited() {
    for (const name of ["TitleEditor", "AssigneeEditor", "PriorityEditor", "ModelEditor", "BodyEditor"]) {
      const e = await openCard();
      await e.edit(name);
      (await e.draw(name)).props.onChange({ target: { value: "7" } });
      await e.draw(name);
      e.beside();
      assert.strictEqual(e.closed, 0, name + " is open");
      assert.strictEqual((await e.draw(name)).props.value, "7");
    }
    const e = await openCard();
    const write = async (value) => {
      e.p.node((x) => /^Add a comment/.test(x.props.placeholder || ""), e.panel.tree).props.onChange({ target: { value } });
      await e.draw();
      e.beside();
    };
    await write("a comment");
    assert.strictEqual(e.closed, 0, "a comment is half written");
    e.p.node((x) => x.props.className === "hermes-kanban-drawer-close", e.panel.tree).props.onClick();
    assert.strictEqual(e.closed, 1, "the × closes anyway");
    await write("");
    assert.strictEqual(e.closed, 2, "with nothing open the click closes");
  },

  // Prism 450cbc089d10, 08ace486e1df, 028a524fb5f3: what an open editor starts from, and which save closes it.
  async editor_starts_from_the_newest_card_and_keeps_newer_text() {
    const start = async (body) => {
      server.write = null;
      server.task = Object.assign(card("t_2", "ready"), { body, latest_summary: "done so far" });
      const p = await opened(), panel = await p.panel("t_2");
      const at = async (test) => p.node(test, await panel.editor("BodyEditor"));
      const button = async (label) => { (await at((x) => x.type === "Button" && p.text(x) === label)).props.onClick(); await p.render(); };
      return { p, panel, button,
        edit: async () => (await at((x) => x.props.title === "Edit description")).props.onClick(),
        type: async (value) => (await at((x) => x.type === "textarea")).props.onChange({ target: { value } }),
        shown: async () => { const f = await at((x) => x.type === "textarea"); return f && f.props.value; } };
    };
    const no = new Error('409: {"detail":"not now"}');

    let e = await start("A");
    await e.edit();
    server.task = Object.assign({}, server.task, { body: "B" });
    await e.panel.reload(8);
    assert.strictEqual(await e.shown(), "B", "nothing typed yet: the editor follows the card");

    e = await start("old");
    await e.edit();
    await e.type("new");
    server.write = () => Promise.resolve({ task: Object.assign(card("t_2", "ready"), { body: "new", latest_summary: null }) });
    server.task = null;  // the save works and the reload after it fails
    await e.button("Save");
    await e.edit();
    assert.strictEqual(await e.shown(), "new", "the next edit starts from what was saved");
    assert.strictEqual(e.p.named("TaskDetail", e.panel.tree).props.data.task.latest_summary, "done so far");

    e = await start("old");
    await e.edit();
    const sent = [later(), later()], left = sent.slice();
    server.write = () => left.shift();
    await e.type("first draft");
    await e.button("Save");
    await e.type("revised draft");
    await e.button("Save");
    sent[1].rej(no);
    await e.p.render();
    sent[0].res({});
    await e.p.render();
    assert.strictEqual(await e.shown(), "revised draft", "an older save that worked does not close over newer text");
  },

  // The panel moves from card to card without closing: nothing typed for one may be saved to the next.
  async each_card_has_its_own_panel() {
    const p = await opened(), keys = [];
    for (const id of ["t_1", "t_2"]) { await p.panel(id); keys.push(p.named("TaskDrawer").props.key); }
    p.named("BoardSwitcher").props.onSwitch("ops");  // the same card id on another board is another card
    await p.render();
    keys.push(p.named("TaskDrawer").props.key);
    assert.strictEqual(new Set(keys).size, 3, keys.join(" "));
  },

  async only_the_newest_save_shows_its_refusal() {
    server.task = card("t_2", "ready");
    const p = await opened(), panel = await p.panel("t_2"), no = new Error('409: {"detail":"not now"}');
    const two = async () => {
      const sent = [later(), later()], left = sent.slice();
      server.write = () => left.shift();
      await panel.press("→ triage");
      await panel.press("→ triage");
      return sent;
    };
    let [older, newer] = await two();
    newer.res({ linear: { status: "pending" } });
    await p.render();
    older.rej(no);
    await p.render();
    assert.strictEqual(await panel.refused(), null, "an older refusal does not show after a newer success");
    assert.ok(p.named("TaskDetail", panel.tree).props.linearSave, "nor does it take the newer save's receipt away");
    [older, newer] = await two();
    older.res({});
    newer.rej(no);
    await p.render();
    assert.match(p.text(await panel.refused()), /not now/, "the newest one shows");
  },

  // The panel can show a card the board does not: what counts is the status the panel showed.
  async open_card_that_a_filter_hides_is_checked_too() {
    for (const now of ["ready", "running"]) {
      server.task = card("t_9", "ready");
      server.board = (q) => Promise.resolve(board(q.get("assignee") ? [] : [card("t_9", now)]));
      server.config = {};
      const p = await open().render();
      p.named("BoardToolbar").props.setAssigneeFilter("bob");
      await p.render();
      const panel = await p.panel("t_9");
      await panel.press("Archive");
      await p.yes();
      assert.strictEqual(p.writes().length, now === "ready" ? 1 : 0);
      if (now !== "ready") assert.match(p.notDone(), /t_9/);
    }
  },

  async only_the_newest_request_answers() {
    for (const slug of ["ops", "default"]) { disk.set("hermes.kanban.selectedBoard", slug); await opened(); }
    const sent = [];
    server.board = () => { const answer = later(); sent.push(answer); return answer; };
    const p = await open().render();
    for (const slug of ["ops", "default"]) { p.named("BoardSwitcher").props.onSwitch(slug); await p.render(); }
    assert.strictEqual(sent.length, 3);
    p.columns().onMove("t_1", "ready");
    sent[0].res(board([card("t_1", "todo")]));  // the first answer for this board, from before the switches
    await p.render();
    assert.deepStrictEqual([p.writes(), p.mark()], [[], "updating"]);
    sent[2].res(board([card("t_1", "done")]));
    await p.render();
    assert.deepStrictEqual(p.writes(), []);
    assert.match(p.notDone(), /t_1/);
    assert.strictEqual(p.mark(), null);
  },

  // A write that ends after a switch refreshes the board the page is on, not the one it was sent from.
  async late_write_leaves_the_new_board_alone() {
    const p = await opened(), write = later(), sent = [];
    server.write = () => write;
    ["t_1", "t_2"].forEach((id) => p.columns().toggleSelected(id, true));
    await p.render();
    p.columns().onMoveSelected("ready");
    await p.render();
    server.board = (q) => { const answer = later(); sent.push([q.get("board"), answer]); return answer; };
    p.named("BoardSwitcher").props.onSwitch("ops");
    await p.render();
    write.res({ results: [] });
    await p.render();
    for (let i = 0; i < sent.length; i++) {
      sent[i][1].res(board([card(sent[i][0] === "ops" ? "t_9" : "t_1", "todo")]));
      await p.render();
    }
    assert.ok(sent.every(([slug]) => slug === "ops"), "the board left behind is not asked for");
    assert.deepStrictEqual([p.ids(), p.mark()], [["t_9"], null]);
  },

  // Picked, then hidden by a filter: the filtered board says nothing about it, the whole board does.
  async hidden_card_is_checked_too() {
    const hides = (cards) => (q) => Promise.resolve(board(q.get("assignee") ? cards.filter((c) => c.id !== "t_1") : cards));
    const shown = Object.assign(card("t_2", "ready"), { assignee: "bob" }), before = [card("t_1", "ready"), shown];
    for (const [start, asks] of [[(p) => p.columns().onMoveSelected("done"), true],
      [(p) => p.named("BulkActionBar").props.onApply({ archive: true }, "Archive?"), true], [(p) => p.columns().onMoveSelected("todo"), false]]) {
      for (const now of ["done", "ready", null]) {  // moved on, unchanged, and no answer for the whole board
        server.board = hides(before);
        const p = await opened();
        ["t_1", "t_2"].forEach((id) => p.columns().toggleSelected(id, true));
        p.named("BoardToolbar").props.setAssigneeFilter("bob");
        await p.render();
        assert.deepStrictEqual(p.ids(), ["t_2"]);
        const change = () => {
          const after = hides([card("t_1", now), shown]);
          server.board = now ? after : (q) => (q.get("assignee") ? after(q) : Promise.reject(new Error("502")));
        };
        window.prompt = () => { change(); return "shipped"; };
        if (!asks) change();
        start(p);
        await p.render();
        if (asks) { change(); await p.yes(); }
        assert.strictEqual(p.writes().length, now === "ready" ? 1 : 0);
        if (now !== "ready") assert.match(p.notDone(), now ? /t_1/ : /could not be loaded/);
      }
    }
  },

  async forms_wait_for_the_board_settings() {
    server.boards = [{ slug: "default", name: "Main", default_workdir: "/srv/repo", default_workspace_kind: "worktree", project_id: "p1" }];
    await opened();
    server.board = () => new Promise(() => {});
    server.lists = () => Promise.reject(new Error("502"));
    const p = await open().render();
    const settings = async () => { p.named("BoardSwitcher").props.onSettingsClick(); await p.render(); };
    await settings();
    assert.strictEqual(p.named("BoardSettingsDialog"), null, "no form of blanks");
    assert.ok(p.node((x) => /Could not load this board's settings/.test(p.text(x))));
    const list = later();
    server.lists = () => list;
    await settings();
    assert.strictEqual(p.asked("/boards").length, 2, "asked again, once");
    await settings();
    assert.strictEqual(p.asked("/boards").length, 2);
    const column = () => p.named("Column", p.first(p.named("BoardColumns")));
    const early = column(), add = p.node((x) => x.props.className === "hermes-kanban-column-add", p.first(early));
    add.props.onClick();
    assert.strictEqual(p.named("InlineCreate", p.again(early)), null);
  },

  async forms_start_from_the_board_settings() {
    server.boards = [{ slug: "default", name: "Main", default_workdir: "/srv/repo", default_workspace_kind: "worktree", project_id: "p1" }];
    await opened();
    const list = later();
    server.board = () => new Promise(() => {});
    server.lists = () => list;
    const p = await open().render();
    p.named("BoardSwitcher").props.onSettingsClick();
    await p.render();
    assert.strictEqual(p.named("BoardSettingsDialog"), null);
    list.res({ boards: server.boards });
    await p.render();
    assert.strictEqual(p.named("BoardSettingsDialog").props.board.default_workdir, "/srv/repo", "it opens by itself");
    const column = p.named("Column", p.first(p.named("BoardColumns")));
    p.node((x) => x.props.className === "hermes-kanban-column-add", p.first(column)).props.onClick();
    const form = p.named("InlineCreate", p.again(column));
    assert.deepStrictEqual([form.props.defaultWorkspaceKind, form.props.defaultWorkspacePath], ["worktree", "/srv/repo"]);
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
