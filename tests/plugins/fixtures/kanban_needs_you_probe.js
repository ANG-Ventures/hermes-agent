// Runs needsYouExample and NeedsYouRow verbatim from the shipped bundle. Prints "PASS" when every case holds.
//   node kanban_needs_you_probe.js <path-to-bundle>
"use strict";
const fs = require("fs");
const assert = require("assert");
const src = fs.readFileSync(process.argv[2], "utf8");
function fn(name) {
  const start = src.indexOf("  function " + name + "(");
  assert(start !== -1, name + " not found in bundle");
  return src.slice(start, src.indexOf("\n  }\n", start) + 5);
}
const h = (tag, props, ...kids) => ({ tag, props: props || {}, kids: kids.flat(9) });
const make = new Function("h", "cn", "useI18n", "window", "URL",
  ["tx", "taskLinkUrl", "boardUrl", "needsYouExample", "NeedsYouRow"].map(fn).join("\n") + "\nreturn { needsYouExample, NeedsYouRow };");
const P = make(h, (...c) => c.filter(Boolean).join(" "), () => ({ t: null }),
  { location: { href: "https://k.test/kanban?view=needs-you" } }, URL);

const opt = (say, recommended) => ({ text: say, say, recommended: !!recommended });
const row = (o) => ({ question: "Q?", asked_at: 1, options: [opt("yes"), opt("later", true)], irreversible: false,
  blocks: null, link: null, card: null, chat: null, ...o });
const card1 = row({ card: { id: "t_1", board: "ops" }, options: [opt("Done"), opt("Not today")] });
const spendRow = row({ irreversible: true }), open = row({ options: [opt("A"), opt("B")] });
assert.deepStrictEqual(P.needsYouExample([card1, spendRow, open, row()]), { n: 4, say: "later", card: false });
assert.strictEqual(P.needsYouExample([spendRow, card1]).say, "Done");
assert.strictEqual(P.needsYouExample([spendRow, open]), null);

function flat(n, out = []) {
  if (Array.isArray(n)) n.forEach((k) => flat(k, out));
  else if (n && n.tag) { out.push(n); flat(n.kids, out); }
  return out;
}
const text = (n) => (n == null ? "" : Array.isArray(n) ? n.map(text).join("") : n.tag ? text(n.kids) : String(n));
const spend = P.NeedsYouRow({ number: 1, row: row({ irreversible: true, options: [{ text: "Yes, pay it", say: "Yes", recommended: false }], link: { url: "https://x.test/a.png", image: true },
  chat: { name: "Lab", url: "https://discord.com/channels/9/5" } }) });
assert(!flat(spend).some((n) => n.tag === "button"));
assert(text(spend).includes("A. Yes, pay it") && text(spend).includes("cannot be undone") && text(spend).includes("say “Yes”"));
assert(flat(spend).some((n) => n.tag === "img" && n.props.src === "https://x.test/a.png"));
assert(flat(spend).some((n) => n.props.href === "https://discord.com/channels/9/5"));
const card = P.NeedsYouRow({ number: 2, row: row({ card: { id: "t_1", board: "ops" } }) });
assert(!text(card).includes("A. "));
assert(flat(card).some((n) => n.props.href === "/kanban?task=t_1&board=ops"));  // no ``view``: it would reopen the list
// The page says how many questions it leaves out, and why.
const page = (data) => {
  const state = [data, null];
  return text(new Function("h", "cn", "useI18n", "useState", "useEffect", "Button", "NeedsYouRow",
    ["tx", "needsYouExample", "NeedsYouView"].map(fn).join("\n") + "\nreturn NeedsYouView;")(
    h, () => "", () => ({ t: null }), () => [state.shift(), () => {}], () => {}, "button", "row")({}));
};
assert(page({ rows: [], unread: [], left_out: ["2 not put to you", "1 other"] }).includes("Questions left out: 2 not put to you; 1 other"));
assert(!page({ rows: [], unread: [], left_out: [] }).includes("left out"));
console.log("PASS");
