// Dependency pickers must offer cards the board's search hides (t_6557a390, Prism 65e9686c84d2).
// Loads the shipped bundle under node with a small hook runtime, searches the page for "Alpha", then renders
// the create form and the drawer's dependency editor with the props the page hands down. Prints "PASS". Run via:
//   node kanban_link_picker_probe.js <path-to-bundle>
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
const card = (id, title) => ({ id, title, status: "todo" });
const board = (tasks, q) => ({ columns: [{ name: "todo", tasks }], q, assignees: [], tenants: [], latest_event_id: 1 });
function fetchJSON(url) {
  const u = new URL(url, "http://x");
  const path = u.pathname.replace("/api/plugins/kanban", "");
  if (path === "/boards") return Promise.resolve({ boards: [{ slug: "default" }] });
  if (path !== "/board") return Promise.resolve({});
  const q = u.searchParams.get("q") || "";
  return Promise.resolve(board(q ? [card("t_a", "Alpha")] : [card("t_a", "Alpha"), card("t_b", "Beta")], q));
}
global.PopStateEvent = class {};
global.window = {
  location: { search: "?board=default", href: "http://x/kanban?board=default" },
  dispatchEvent() {}, history: { state: null, replaceState() {} }, addEventListener() {}, removeEventListener() {},
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  __HERMES_PLUGIN_SDK__: {
    React, hooks, fetchJSON, buildWsUrl: () => new Promise(() => {}),
    components: { Card: "Card", CardContent: "CardContent", Badge: "Badge", Button: "Button", Input: "Input",
      Label: "Label", Select: "Select", SelectOption: "SelectOption", Checkbox: "Checkbox" },
    utils: { cn: (...a) => a.filter(Boolean).join(" "), timeAgo: String },
  },
  __HERMES_PLUGINS__: { register: (_name, page) => { Page = page; } },
};
// The two pickers are private to the bundle; hand them out next to the page.
const REGISTER = 'window.__HERMES_PLUGINS__.register("kanban"';
const source = fs.readFileSync(process.argv[2], "utf8");
assert.ok(source.includes(REGISTER), "register call not found");
new Function(source.replace(REGISTER, "window.pickers = { InlineCreate, DependencyEditor };\n" + REGISTER))();

function all(node, match, out = []) {
  if (Array.isArray(node)) node.forEach((n) => all(n, match, out));
  else if (node && typeof node === "object") { if (match(node)) out.push(node); all(node.kids, match, out); }
  return out;
}
// Render one component on its own hook cells until its effects settle.
async function render(component, props, state, until) {
  let tree;
  for (let i = 0; i < 200; i++) {
    cells = state; at = 0; effects = [];
    tree = component(props);
    if (tree.type.name === "KanbanPage") tree = tree.type(tree.props);  // the page behind the "Needs you" switch
    effects.forEach((run) => run());
    await new Promise((r) => setTimeout(r, 5));
    if (until && until(tree)) break;
    if (!until && i > 5) break;
  }
  return tree;
}
const columns = (tree) => all(tree, (n) => n.type && n.type.name === "BoardColumns")[0];
const shown = (tree) => (columns(tree) ? columns(tree).props.allTasks.map((t) => t.id).join() : "");

(async function () {
  const state = [];
  let tree = await render(Page, {}, state, (t) => shown(t) === "t_a,t_b");
  assert.strictEqual(shown(tree), "t_a,t_b");
  const toolbar = all(tree, (n) => n.props && typeof n.props.setSearch === "function")[0];
  toolbar.props.setSearch("Alpha");
  tree = await render(Page, {}, state, (t) => shown(t) === "t_a");
  assert.strictEqual(shown(tree), "t_a", "the search narrowed the board");

  const { allTasks, linkTasksUrl } = columns(tree).props;
  const { InlineCreate, DependencyEditor } = window.pickers;
  const values = (t) => all(t, (n) => n.type === "SelectOption").map((o) => o.props.value);
  const form = await render(InlineCreate, { columnName: "todo", allTasks, linkTasksUrl }, []);
  assert.ok(values(form).includes("t_b"), "create form lost Beta: " + values(form));
  const deps = await render(DependencyEditor, { task: card("t_a", "Alpha"), links: {}, allTasks, linkTasksUrl }, []);
  assert.strictEqual(values(deps).filter((v) => v === "t_b").length, 2, "add parent / add child lost Beta: " + values(deps));
  console.log("PASS");
  process.exit(0);
})().catch(function (e) { console.error(e); process.exit(1); });
