// A card link must show its drawer while the board is still loading (t_6557a390).
// Loads the shipped bundle under node with a small hook runtime, opens ?task=t_old with a /board
// request that never answers, and reads what KanbanPage renders. Prints "PASS". Run via:
//   node kanban_card_link_first_paint_probe.js <path-to-bundle>
"use strict";
const fs = require("fs");
const assert = require("assert");

let cells = [], at = 0, effects = [];
const same = (a, b) => a && b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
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

let Page = null;
const calls = [];
function fetchJSON(url) {
  calls.push(url);
  const path = new URL(url, "http://x").pathname.replace("/api/plugins/kanban", "");
  if (path === "/board") return new Promise(() => {});  // still loading
  if (path === "/tasks/t_old") return Promise.resolve({ task: { id: "t_old" } });
  if (path === "/boards") return Promise.resolve({ boards: [{ slug: "default" }] });
  return Promise.resolve({});
}
const location = { search: "?task=t_old&board=default", href: "http://x/kanban?task=t_old&board=default" };
global.PopStateEvent = class {};
global.window = {
  location, dispatchEvent() {}, history: { state: null, replaceState() {} },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  __HERMES_PLUGIN_SDK__: {
    React, hooks, fetchJSON, buildWsUrl: () => new Promise(() => {}),
    components: { Card: "Card", CardContent: "CardContent", Badge: "Badge", Button: "Button", Input: "Input",
      Label: "Label", Select: "Select", SelectOption: "SelectOption", Checkbox: "Checkbox" },
    utils: { cn: (...a) => a.filter(Boolean).join(" "), timeAgo: String },
  },
  __HERMES_PLUGINS__: { register: (_name, page) => { Page = page; } },
};
new Function(fs.readFileSync(process.argv[2], "utf8"))();

function find(node, name) {
  if (Array.isArray(node)) return node.map((n) => find(n, name)).find(Boolean) || null;
  if (!node || typeof node !== "object") return null;
  if (typeof node.type === "function" && node.type.name === name) return node;
  return find(node.kids, name);
}

(async function () {
  let tree;
  for (let i = 0; i < 30; i++) {
    at = 0; effects = [];
    tree = Page({});
    if (tree.type.name === "KanbanPage") tree = tree.type(tree.props);  // the page behind the "Needs you" switch
    effects.forEach((run) => run());
    await new Promise((r) => setImmediate(r));
  }
  assert.ok(calls.some((u) => u.includes("/board?")), "the board was requested");
  const drawer = find(tree, "TaskDrawer");
  assert.ok(drawer, "no drawer while the board loads: " + JSON.stringify(tree).slice(0, 300));
  assert.strictEqual(drawer.props.taskId, "t_old");
  assert.strictEqual(drawer.props.boardSlug, "default");
  console.log("PASS");
  process.exit(0);
})().catch(function (e) { console.error(e); process.exit(1); });
