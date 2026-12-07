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
const { readTaskLink, taskLinkUrl, findTaskBoard } = new Function(
  ["withBoard", "readTaskLink", "taskLinkUrl", "findTaskBoard"].map(extract).join("\n") +
  "\nreturn { readTaskLink, taskLinkUrl, findTaskBoard };")();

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

// findTaskBoard: current board first, then the others; null when none has it.
const API = "/api/plugins/kanban";
const where = { t_here: "default", t_there: "ops" };
function fakeFetch(calls) {
  return function (url) {
    calls.push(url);
    const u = new URL(url, "http://x");
    const board = u.searchParams.get("board");
    if (u.pathname === API + "/boards") {
      return Promise.resolve({ boards: [{ slug: "default" }, { slug: "ops" }, { slug: "lab" }] });
    }
    const id = decodeURIComponent(u.pathname.slice((API + "/tasks/").length));
    return where[id] === board ? Promise.resolve({ task: { id } }) : Promise.reject(new Error("404: {}"));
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

  // /boards failing still resolves (null), never rejects.
  const failing = function (url) { return Promise.reject(new Error("500")); };
  assert.strictEqual(await findTaskBoard("t_x", "default", failing, API), null);

  console.log("PASS");
})().catch(function (e) { console.error(e); process.exit(1); });
