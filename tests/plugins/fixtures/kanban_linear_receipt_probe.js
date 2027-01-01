// Behavioral probe for the Linear save receipt (t_a57ce071, Prism 7ce6c0f480b0 / 22273f75d9fd).
// Runs the bundle's own code under node, no build step: the pure receipt helpers, and the real
// KanbanPage callbacks (createTask, performMoveTask, loadBoard) and TaskDrawer handlers (load,
// doPatch, handleComment), extracted verbatim and bound to recorded state cells and a fake
// SDK.fetchJSON. Each case drives a save, the refresh it triggers, and what the page then renders.
// Prints "PASS" and exits 0 when every case holds. Run via:
//   node kanban_linear_receipt_probe.js <path-to-bundle>
"use strict";
const fs = require("fs");
const assert = require("assert");

const src = fs.readFileSync(process.argv[2], "utf8");

function balanced(from, open, close) {
  let depth = 0, i = src.indexOf(open, from);
  const start = i;
  for (; i < src.length; i++) {
    if (src[i] === open) depth++;
    else if (src[i] === close) { depth--; if (depth === 0) return src.slice(start, i + 1); }
  }
  throw new Error("unbalanced from " + from);
}
function fn(name) {                     // top-level `function name(...) {...}`
  const at = src.indexOf("  function " + name + "(");
  if (at === -1) throw new Error(name + " not found in bundle");
  return "function " + name + src.slice(at + 11 + name.length, src.indexOf("{", at)) + balanced(at, "{", "}");
}
function callback(name, within) {       // `const name = useCallback(<fn>, [deps])` -> the fn source
  const at = src.indexOf("const " + name + " = useCallback(", within ? src.indexOf(within) : 0);
  if (at === -1) throw new Error(name + " not found in bundle");
  const call = balanced(at, "(", ")");  // "(<fn>, [deps])"
  return call.slice(1, call.lastIndexOf(", [")).trim();
}
function local(name) {                  // `const name = function (...) {...};`
  const at = src.indexOf("const " + name + " = function");
  if (at === -1) throw new Error(name + " not found in bundle");
  return src.slice(src.indexOf("function", at), src.indexOf("{", at)) + balanced(at, "{", "}");
}

const helpers = ["tx", "parseApiErrorMessage", "withBoard", "linearReceiptText", "linearStateText",
  "linearSaveReceipt", "linearReceiptFor", "linearDrawerRows"].map(fn).join("\n");
const H = new Function(helpers + "\nreturn { tx, withBoard, linearReceiptText, linearStateText, " +
  "linearSaveReceipt, linearReceiptFor, linearDrawerRows };")();

// --- recorded state cells and a scripted fetch -------------------------------------------------------
function cell(v) {
  const c = { v, log: [], set(next) { c.v = typeof next === "function" ? next(c.v) : next; c.log.push(c.v); } };
  return c;
}
const flush = () => new Promise((r) => setImmediate(r));
async function settle() { for (let i = 0; i < 10; i++) await flush(); }
function fakeFetch(routes) {
  const calls = [];
  const f = function (url, init) {
    const method = (init && init.method) || "GET";
    calls.push(method + " " + url);
    for (const [re, reply] of routes) {
      if (re.test(method + " " + url)) {
        const r = typeof reply === "function" ? reply(url, init) : reply;
        if (r && typeof r.then === "function") return r.then((v) => JSON.parse(JSON.stringify(v)));
        return r instanceof Error ? Promise.reject(r) : Promise.resolve(JSON.parse(JSON.stringify(r)));
      }
    }
    return Promise.reject(new Error("unscripted " + method + " " + url));
  };
  f.calls = calls;
  return f;
}
const API = "/api/plugins/kanban";
const PENDING = { status: "pending", reason: "left_for_sync" };
const PARENT_CONFLICT = { status: "conflict", reason: "t_child: linear_parent_conflict" };
const i18n = null;

// --- KanbanPage: createTask / performMoveTask / loadBoard ----------------------------------------------
function page(board, routes) {
  const s = { error: cell(null), loadError: cell(null), notice: cell(null), boardData: cell(null), loading: cell(true) };
  const SDK = { fetchJSON: fakeFetch(routes) };
  const env = {
    SDK, API, board, t: i18n, boardUrl: H.withBoard(API + "/board", board),
    boardUrlRef: { current: H.withBoard(API + "/board", board) }, viewerSession: null,
    selectedIds: new Set(), cursorRef: { current: 0 }, window: {},
    setError: s.error.set, setLinearNotice: s.notice.set, setBoardData: s.boardData.set, setLoading: s.loading.set,
    setLoadError: s.loadError.set, setLoadedAt() {},
    boardRequestRef: { current: null }, waitingRef: { current: [] }, shownRef: { current: { data: null } }, setSelectedIds() {},
    statusById: () => ({}), copyRef: { current: { viewer: null, savedAt: {} } },
    loadBoardList: () => Promise.resolve(),
    tx: H.tx, withBoard: H.withBoard, linearSaveReceipt: H.linearSaveReceipt, linearReceiptText: H.linearReceiptText,
    parseApiErrorMessage: (e) => String(e && e.message || e),
  };
  const names = Object.keys(env);
  const make = (body) => new Function(...names, "loadBoard", "return (" + body + ");");
  env.requestBoard = make(callback("requestBoard"))(...names.map((n) => env[n]), null);
  names.push("requestBoard");
  const loadBoard = make(callback("loadBoard"))(...names.map((n) => env[n]), null);
  const createTask = make(callback("createTask"))(...names.map((n) => env[n]), loadBoard);
  const performMoveTask = make(callback("performMoveTask"))(...names.map((n) => env[n]), loadBoard);
  // What the page renders: the error line and, separately, the receipt banner for the shown board.
  const view = () => {
    const n = H.linearReceiptFor(s.notice.v, { board: board });
    return { error: s.error.v || s.loadError.v, notice: n ? { status: n.status, text: H.linearReceiptText(i18n, { linear: n }) } : null };
  };
  return { s, SDK, loadBoard, createTask, performMoveTask, view };
}

const BOARD = { columns: [{ name: "ready", tasks: [{ id: "t_new", status: "ready" }] }], latest_event_id: 9 };

async function boardCases() {
  // 22273f75d9fd: create returns a pending receipt, then the page refreshes the board. The refresh
  // clears the error line on success; the receipt must survive it.
  let routes = [
    [/^POST \/api\/plugins\/kanban\/tasks/, { task: { id: "t_new" }, linear: PENDING }],
    [/^GET \/api\/plugins\/kanban\/board/, BOARD],
  ];
  let p = page("ops", routes);
  p.s.error.v = "stale fetch error";
  await p.createTask({ title: "bravo" });
  await settle();
  assert.ok(p.SDK.fetchJSON.calls.some((c) => c.startsWith("GET /api/plugins/kanban/board")), "refresh ran");
  assert.strictEqual(p.s.error.v, null, "the refresh cleared the transient error");
  assert.deepStrictEqual(p.view().notice, { status: "pending", text: "Saved locally; awaiting Linear (left_for_sync)" });
  // A second refresh (WS tick, filter change) leaves it too.
  await p.loadBoard(); await settle();
  assert.strictEqual(p.view().notice.status, "pending");
  // A failed refresh shows its error next to the receipt, not instead of it.
  routes[1][1] = new Error("board fetch 502");
  await p.loadBoard(); await settle();
  assert.deepStrictEqual(p.view(), { error: "board fetch 502", notice: p.view().notice });
  assert.strictEqual(p.view().notice.status, "pending");
  routes[1][1] = BOARD;

  // The next save replaces it: a move with a parent-conflict receipt, then a move with none, then a failure.
  routes.push([/^PATCH \/api\/plugins\/kanban\/tasks\/t_new/, { task: { id: "t_new" }, linear: PARENT_CONFLICT }]);
  p.s.boardData.v = BOARD;
  p.performMoveTask("t_new", "blocked", 1, null); await settle();
  assert.deepStrictEqual(p.view().notice,
    { status: "conflict", text: "Saved locally; Linear holds a conflict, not synced (t_child: linear_parent_conflict)" });
  routes[routes.length - 1][1] = { task: { id: "t_new" } };
  p.performMoveTask("t_new", "ready", 1, null); await settle();
  assert.strictEqual(p.view().notice, null, "a save with no receipt replaces the last one");
  routes[routes.length - 1][1] = { task: { id: "t_new" }, linear: PENDING };
  p.performMoveTask("t_new", "todo", 1, null); await settle();
  assert.strictEqual(p.view().notice.status, "pending");
  routes[routes.length - 1][1] = new Error("409 parent not done");
  p.performMoveTask("t_new", "done", 1, null); await settle();
  assert.strictEqual(p.view().notice, null, "a failed save drops the old receipt");
  // (The move's own error is cleared again by the refresh that follows it: existing behaviour, not the receipt's.)
  assert.ok(p.s.error.log.some((e) => /409 parent not done/.test(e || "")));

  // Board scope: the receipt of a save on "ops" is not shown on "default".
  p = page("ops", routes = [[/^POST /, { task: { id: "t_new" }, linear: PENDING }], [/^GET /, BOARD]]);
  await p.createTask({ title: "bravo" }); await settle();
  assert.strictEqual(H.linearReceiptFor(p.s.notice.v, { board: "default" }), null);
  assert.strictEqual(H.linearReceiptFor(p.s.notice.v, { board: "ops" }).status, "pending");

  // An unenrolled board: no receipt, nothing rendered, error behaviour as before (the warning still shows).
  p = page("ops", [[/^POST /, { task: { id: "t_new" }, warning: "no gateway is running" }], [/^GET /, BOARD]]);
  await p.createTask({ title: "bravo" });
  assert.ok(p.s.error.log.includes("Task created, but: no gateway is running"));
  await settle();
  assert.strictEqual(p.view().notice, null);
}

// --- TaskDrawer: load / doPatch / handleComment, rendered through linearDrawerRows ------------------------
function drawer(boardSlug, taskId, routes) {
  const s = { data: cell(null), err: cell(null), patchErr: cell(null), lastSave: cell(null),
    loading: cell(true), newComment: cell("") };
  const SDK = { fetchJSON: fakeFetch(routes) };
  const props = { taskId, onRefresh() {}, requestDialog: null };
  const env = {
    SDK, API, boardSlug, props, t: i18n, window: { confirm: () => true }, saveSeq: { current: 0 }, answeredSeq: { current: 0 },
    setData: s.data.set, setErr: s.err.set, setPatchErr: s.patchErr.set, setLastSave: s.lastSave.set,
    setLoading: s.loading.set, setNewComment: s.newComment.set,
    withCompletionSummary: (p) => p,
    tx: H.tx, withBoard: H.withBoard, linearSaveReceipt: H.linearSaveReceipt,
    parseApiErrorMessage: (e) => String(e && e.message || e),
  };
  const names = Object.keys(env);
  const args = names.map((n) => env[n]);
  const load = new Function(...names, "return (" + callback("load", "  function TaskDrawer(") + ");")(...args);
  const bind = (body) => new Function(...names, "load", "newComment", "return (" + body + ");");
  const doPatch = bind(local("doPatch"))(...args, load, "");
  const comment = (text) => bind(local("handleComment"))(...args, load, text)();
  // What TaskDetail renders for the open card (the TaskDrawer scoping + TaskDetail rows).
  const rows = (shownTask) => H.linearDrawerRows(i18n, s.data.v && s.data.v.task.linear,
    H.linearReceiptFor(s.lastSave.v, { board: boardSlug || null, task: shownTask || taskId }))
    .map((r) => r.kind + ":" + r.status + ":" + r.text);
  return { s, load, doPatch, comment, rows };
}

async function drawerCases() {
  // 7ce6c0f480b0: child C's title PATCH returns conflict (linear_parent_conflict) while C's own detail
  // state reads pending (only the parent holds the conflict record). Before the reply the drawer had a
  // confirmed detail loaded. The conflict must show at every step, next to the state, not behind it.
  let detail = { task: { id: "t_child", linear: { status: "confirmed" } }, comments: [] };
  const routes = [
    [/^GET \/api\/plugins\/kanban\/tasks\/t_child/, () => detail],
    [/^PATCH \/api\/plugins\/kanban\/tasks\/t_child/, { task: { id: "t_child" }, linear: PARENT_CONFLICT }],
    [/^POST \/api\/plugins\/kanban\/tasks\/t_child\/comments/, { ok: true, linear: PARENT_CONFLICT }],
  ];
  const d = drawer("ops", "t_child", routes);
  await d.load(); await settle();
  assert.deepStrictEqual(d.rows(), ["state:confirmed:Confirmed by Linear"]);

  // The refresh after the save is held open so the page is read between the reply and the reload.
  let release;
  detail = new Promise((r) => { release = r; });
  const saving = d.doPatch({ title: "child renamed" });
  // Reply arrived, refresh not finished yet: the old confirmed state must not mask the conflict.
  await settle();
  assert.deepStrictEqual(d.rows(), [
    "state:confirmed:Confirmed by Linear",
    "save:conflict:Saved locally; Linear holds a conflict, not synced (t_child: linear_parent_conflict)"]);
  release({ task: { id: "t_child", linear: { status: "pending" } }, comments: [] });
  detail = { task: { id: "t_child", linear: { status: "pending" } }, comments: [] };
  await saving; await settle();
  // Refreshed: the state now reads pending; the conflict receipt is still shown, separately.
  assert.deepStrictEqual(d.rows(), [
    "state:pending:Saved locally; awaiting Linear",
    "save:conflict:Saved locally; Linear holds a conflict, not synced (t_child: linear_parent_conflict)"]);
  // A WS-driven reload keeps it.
  await d.load(); await settle();
  assert.strictEqual(d.rows()[1].split(":")[1], "conflict");

  // The comment path carries the same receipt.
  d.s.lastSave.v = null;
  d.comment("synthetic comment"); await settle();
  assert.strictEqual(d.rows()[1], "save:conflict:Saved locally; Linear holds a conflict, not synced (t_child: linear_parent_conflict)");

  // Next save replaces it: pending, then none, then a failure (no stale receipt either way).
  routes[1][1] = { task: { id: "t_child" }, linear: PENDING };
  await d.doPatch({ priority: 2 }); await settle();
  assert.strictEqual(d.rows()[1], "save:pending:Saved locally; awaiting Linear (left_for_sync)");
  detail = { task: { id: "t_child", linear: { status: "confirmed" } }, comments: [] };
  routes[1][1] = { task: { id: "t_child" } };
  await d.doPatch({ priority: 3 }); await settle();
  assert.deepStrictEqual(d.rows(), ["state:confirmed:Confirmed by Linear"]);
  routes[1][1] = { task: { id: "t_child" }, linear: PENDING };
  await d.doPatch({ priority: 4 }); await settle();
  routes[1][1] = new Error("409 parent not done");
  await d.doPatch({ status: "done" }); await settle();
  assert.deepStrictEqual(d.rows(), ["state:confirmed:Confirmed by Linear"]);
  assert.ok(/409/.test(d.s.patchErr.v.text));

  // Scope: a receipt for t_child is never shown on another card or board.
  d.s.lastSave.v = H.linearSaveReceipt("ops", "t_child", { linear: PARENT_CONFLICT });
  assert.strictEqual(H.linearReceiptFor(d.s.lastSave.v, { board: "ops", task: "t_other" }), null);
  assert.strictEqual(H.linearReceiptFor(d.s.lastSave.v, { board: "default", task: "t_child" }), null);
  assert.strictEqual(d.rows("t_other").filter((r) => r.startsWith("save:")).length, 0);

  // Never confirmed text for anything but a confirmed state.
  for (const st of [{ status: "pending" }, { status: "conflict" }, { status: "pending", reason: "linear_needs_repair" }]) {
    assert.ok(!/confirm/i.test(H.linearStateText(i18n, st)), JSON.stringify(st));
  }
  for (const r of [PENDING, PARENT_CONFLICT, { status: "pending", reason: "board_unreadable: OperationalError" }]) {
    assert.ok(!/confirm/i.test(H.linearReceiptText(i18n, { linear: r })), JSON.stringify(r));
  }
}

(async function () {
  await boardCases();
  await drawerCases();
  console.log("PASS");
})().catch(function (e) { console.error(e && e.stack || e); process.exit(1); });
