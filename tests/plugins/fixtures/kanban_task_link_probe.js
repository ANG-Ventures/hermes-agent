// Behavioral probe for the card-link helpers (?task=<id>[&board=<slug>]): extracts
// readTaskLink / taskLinkUrl / findTaskBoard / withBoard verbatim from the shipped
// dashboard bundle (no build step: the bundle IS the source) and runs them.
// Prints "PASS" and exits 0 when every case holds. Run via:
//   node kanban_task_link_probe.js <path-to-bundle>
const fs = require("fs");
const assert = require("assert");

const src = fs.readFileSync(process.argv[2], "utf8");
function extract(name) {
  const start = src.indexOf("function " + name + "(");
  if (start === -1) { console.error(name + " not found in bundle"); process.exit(1); }
  let depth = 0, end = src.indexOf("{", start);
  for (; end < src.length; end++) {
    if (src[end] === "{") depth++;
    else if (src[end] === "}") { depth--; if (depth === 0) break; }
  }
  return src.slice(start, end + 1);
}
// ``window`` is a parameter so writeTaskLink runs against a fake one.
const fakeWindow = {
  location: { href: "https://kanban.ace/kanban?profile=alpha&task=t_1&board=ops" },
  history: {
    state: { idx: 3 },
    replaceState(state, _t, url) { this.state = state; fakeWindow.location.href = "https://kanban.ace" + url; },
  },
  events: [],
  dispatchEvent(ev) { this.events.push({ type: ev.type, state: ev.state, href: this.location.href }); },
};
global.PopStateEvent = class { constructor(type, init) { this.type = type; this.state = init && init.state; } };
const { readTaskLink, taskLinkUrl, findTaskBoard, writeTaskLink, taskLinkOutcome } = new Function("window",
  ["withBoard", "readTaskLink", "taskLinkUrl", "writeTaskLink", "findTaskBoard", "taskLinkOutcome"].map(extract).join("\n") +
  "\nreturn { readTaskLink, taskLinkUrl, findTaskBoard, writeTaskLink, taskLinkOutcome };")(fakeWindow);

// readTaskLink
assert.strictEqual(readTaskLink(""), null);
assert.strictEqual(readTaskLink("?session=s1"), null);
assert.strictEqual(readTaskLink("?task=%20"), null);
assert.deepStrictEqual(readTaskLink("?task=t_abc"), { task: "t_abc", board: null });
assert.deepStrictEqual(readTaskLink("?task=t_abc&board=ops"), { task: "t_abc", board: "ops" });

// taskLinkUrl: opening writes task+board and keeps other params; closing drops both.
const base = "https://kanban.ace/kanban";
assert.strictEqual(taskLinkUrl(base, "t_1", "default"), "/kanban?task=t_1&board=default");
assert.strictEqual(taskLinkUrl(base + "?session=s1", "t_1", "ops"), "/kanban?session=s1&task=t_1&board=ops");
assert.strictEqual(taskLinkUrl(base + "?task=t_1&board=ops", "t_1", "ops"), null);
assert.strictEqual(taskLinkUrl(base + "?task=t_1&board=ops", "t_2", "ops"), "/kanban?task=t_2&board=ops");
assert.strictEqual(taskLinkUrl(base + "?session=s1&task=t_1&board=ops", null, "ops"), "/kanban?session=s1");
assert.strictEqual(taskLinkUrl(base + "?task=t_1&board=ops", null, "ops"), "/kanban");
// No task in the URL: closing leaves the address alone (a bare ?board= is not ours).
assert.strictEqual(taskLinkUrl(base + "?board=ops", null, "ops"), null);
assert.strictEqual(taskLinkUrl(base, null, "default"), null);

// writeTaskLink (Prism 815c4595e99c): the router must hear the change, else a
// profile switch copies the router's stale query and restores a closed drawer.
writeTaskLink(null, "ops");
assert.strictEqual(fakeWindow.location.href, "https://kanban.ace/kanban?profile=alpha");
assert.deepStrictEqual(fakeWindow.events, [
  { type: "popstate", state: { idx: 3 }, href: "https://kanban.ace/kanban?profile=alpha" }]);
writeTaskLink(null, "ops");  // nothing to change: no replace, no event
assert.strictEqual(fakeWindow.events.length, 1);

// taskLinkOutcome (Prism 30a495ffaf9e): a board switch or a card opened while
// the lookup ran drops the result instead of opening the id on the wrong board.
assert.strictEqual(taskLinkOutcome("default", "default", "default", null), "open");
assert.strictEqual(taskLinkOutcome("ops", "default", "default", null), "open");
assert.strictEqual(taskLinkOutcome("default", "default", "ops", null), "drop");
assert.strictEqual(taskLinkOutcome("default", "default", "default", "t_other"), "drop");
assert.strictEqual(taskLinkOutcome(null, "default", "ops", null), "drop");
assert.strictEqual(taskLinkOutcome(null, "default", "default", null), "missing");
assert.strictEqual(taskLinkOutcome(undefined, "default", "default", null), "failed");

// findTaskBoard: current board first, then the others; null when none has it.
const API = "/api/plugins/kanban";
const where = { t_here: "default", t_there: "ops" };
let fails = {};  // board -> non-404 status its probe answers
function fakeFetch(calls) {
  return function (url) {
    calls.push(url);
    const u = new URL(url, "http://x");
    const board = u.searchParams.get("board");
    if (u.pathname === API + "/boards") {
      return Promise.resolve({ boards: [{ slug: "default" }, { slug: "ops" }, { slug: "lab" }] });
    }
    const id = decodeURIComponent(u.pathname.slice((API + "/tasks/").length));
    if (where[id] === board) return Promise.resolve({ task: { id } });
    const status = (fails[board] !== undefined) ? fails[board] : 404;
    return Promise.reject(Object.assign(new Error(String(status)), { status }));
  };
}

(async function () {
  let calls = [];
  assert.strictEqual(await findTaskBoard("t_here", "default", fakeFetch(calls), API), "default");
  assert.deepStrictEqual(calls, [API + "/tasks/t_here?board=default"]);

  calls = [];
  assert.strictEqual(await findTaskBoard("t_there", "default", fakeFetch(calls), API), "ops");
  assert.deepStrictEqual(calls, [
    API + "/tasks/t_there?board=default", API + "/boards?board=default",
    API + "/tasks/t_there?board=ops"]);

  calls = [];
  assert.strictEqual(await findTaskBoard("t_nowhere", "ops", fakeFetch(calls), API), null);
  assert.deepStrictEqual(calls, [
    API + "/tasks/t_nowhere?board=ops", API + "/boards?board=ops",
    API + "/tasks/t_nowhere?board=default", API + "/tasks/t_nowhere?board=lab"]);

  // Prism 9ed851f0be62: only a 404 on every board is "not found"; any other
  // failure with no hit rejects (the caller keeps the link and says retry).
  const failing = function () { return Promise.reject(Object.assign(new Error("500"), { status: 500 })); };
  await assert.rejects(findTaskBoard("t_x", "default", failing, API), function (e) { return e.status === 500; });
  const offline = function () { return Promise.reject(Object.assign(new Error("offline"), { status: 0 })); };
  await assert.rejects(findTaskBoard("t_x", "default", offline, API));
  fails = { lab: 503 };
  await assert.rejects(findTaskBoard("t_nowhere", "default", fakeFetch([]), API), function (e) { return e.status === 503; });
  fails = { default: 500 };
  assert.strictEqual(await findTaskBoard("t_there", "default", fakeFetch([]), API), "ops");  // a hit still wins
  fails = { default: 401 };
  await assert.rejects(findTaskBoard("t_nowhere", "default", fakeFetch([]), API), function (e) { return e.status === 401; });
  // /boards down after a 404 on the current board: not known, so it rejects.
  const boardsDown = function (url) {
    const u = new URL(url, "http://x");
    return Promise.reject(Object.assign(new Error("x"), { status: u.pathname.endsWith("/boards") ? 502 : 404 }));
  };
  await assert.rejects(findTaskBoard("t_x", "default", boardsDown, API), function (e) { return e.status === 502; });
  fails = {};

  console.log("PASS");
})().catch(function (e) { console.error(e); process.exit(1); });
