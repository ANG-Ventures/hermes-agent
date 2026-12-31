// Behavioral probe for a delete refused on a board enrolled in Linear (t_88264f0a). Runs the bundle's own
// deleteTask, deleteSelected and offerArchive under node against a scripted fetch and dialog.
// Prints "PASS" and exits 0 when every case holds. Run via:
//   node kanban_linear_delete_probe.js <path-to-bundle>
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
function fn(name) {
  const at = src.indexOf("  function " + name + "(");
  if (at === -1) throw new Error(name + " not found in bundle");
  return "function " + name + src.slice(at + 11 + name.length, src.indexOf("{", at)) + balanced(at, "{", "}");
}
function callback(name) {
  const at = src.indexOf("const " + name + " = useCallback(");
  if (at === -1) throw new Error(name + " not found in bundle");
  const call = balanced(at, "(", ")");
  return call.slice(1, call.lastIndexOf(", [")).trim();
}

const helpers = ["tx", "parseApiErrorMessage", "withBoard", "linearDeleteRefused"].map(fn).join("\n");
const H = new Function(helpers + "\nreturn { tx, parseApiErrorMessage, withBoard, linearDeleteRefused };")();
const SENTENCE = "refused: t_a is on a board enrolled in Linear, where cards are never hard-deleted; archive it instead";
const BODY = JSON.stringify({ detail: SENTENCE, code: "linear_no_hard_delete" });

function hostError() { const e = new Error(SENTENCE); e.status = 409; e.body = BODY; return e; }   // web ApiError
function oldError() { return new Error("409: " + BODY); }                                          // older host
function runningError() {
  const e = new Error("refusing to delete task t_a: it is running"); e.status = 409;
  e.body = JSON.stringify({ detail: e.message }); return e;
}

function page(onDelete, answers) {
  const calls = [], dialogs = [], errors = [];
  let reloads = 0;
  const env = {
    API: "/api/plugins/kanban", board: "house", t: null, FALLBACK_TRASH: { confirm: "Permanently delete" },
    selectedIds: new Set(["t_a", "t_b"]), setSelectedIds: () => {}, setError: (m) => errors.push(m),
    loadBoard: () => { reloads++; },
    kanbanDialogs: { request: (d) => { dialogs.push(d); return Promise.resolve({ confirmed: answers.shift() }); } },
    confirmFor: (_ids, d) => env.kanbanDialogs.request(d),  // its check of the cards: kanban_saved_copy_probe.js
    SDK: { fetchJSON: (url, init) => {
      calls.push([init.method, url, init.body ? JSON.parse(init.body) : null]);
      if (init.method === "DELETE") { const e = onDelete(); return e ? Promise.reject(e) : Promise.resolve({}); }
      return Promise.resolve({ results: JSON.parse(init.body).ids.map((id) => ({ id, ok: true })) });
    } }, ...H,
  };
  const names = Object.keys(env), values = names.map((n) => env[n]);
  const offerArchive = new Function(...names, "return (" + callback("offerArchive") + ");")(...values);
  const bind = (name) => new Function(...names, "offerArchive", "return (" + callback(name) + ");")(...values, offerArchive);
  return { deleteTask: bind("deleteTask"), deleteSelected: bind("deleteSelected"), calls, dialogs, errors, reloads: () => reloads };
}
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };
const ARCHIVE = "/api/plugins/kanban/tasks/bulk?board=house";

(async () => {
  for (const err of [hostError, oldError]) {
    const p = page(err, [true, true]);
    p.deleteTask("t_a"); await settle();
    assert.strictEqual(p.dialogs.length, 2);
    assert.strictEqual(p.dialogs[1].description, SENTENCE);       // the CLI's sentence, no HTTP plumbing
    assert.strictEqual(p.dialogs[1].confirmLabel, "Archive");
    assert.deepStrictEqual(p.calls[1], ["POST", ARCHIVE, { ids: ["t_a"], archive: true }]);
    assert.deepStrictEqual(p.errors, []);
  }
  const no = page(hostError, [true, false]);                       // offer declined: nothing is written
  no.deleteTask("t_a"); await settle();
  assert.deepStrictEqual(no.calls.map((c) => c[0]), ["DELETE"]);

  const many = page(hostError, [true, true]);
  many.deleteSelected(2); await settle();
  assert.deepStrictEqual(many.calls[2], ["POST", ARCHIVE, { ids: ["t_a", "t_b"], archive: true }]);

  const running = page(runningError, [true]);                      // a SQLite board's refusal: as before
  running.deleteTask("t_a"); await settle();
  assert.strictEqual(running.dialogs.length, 1);
  assert.deepStrictEqual(running.errors, ["refusing to delete task t_a: it is running"]);

  const plain = page(() => null, [true]);
  plain.deleteTask("t_a"); await settle();
  assert.strictEqual(plain.reloads(), 1);
  assert.strictEqual(plain.dialogs.length, 1);
  console.log("PASS");
})().catch((e) => { console.error(e); process.exit(1); });
