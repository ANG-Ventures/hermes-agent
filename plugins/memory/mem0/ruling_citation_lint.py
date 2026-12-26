#!/usr/bin/env python3
# SCHEDULE: manual (write-time check is hooks/access_bound_create_policy.py rule ruling-citation; --census is an operator run)
# reconcile-deps: scripts/lib/operator_read.py scripts/lib/lint_scope.py config/owner-rules.jsonl
"""ruling-citation-lint -- an "Ace said" claim on a kanban card must carry its citation (card t_d2922a9f).

Ace 2026-11-07 (#inbox, Discord msg 1568681380928295105): "we should have a citation for whenever a card says
anything that says ACE's call or ACE said this." Incident: t_d25e5125's body said "a quarantine is its own ruling by
Ace"; Ace never said it, and the line steered t_2c9671ad and an overview for two days.

A CLAIM is an attribution phrase in card text (title, body, comment), with his name or "the owner": Ace said/says/told/ruled/decided/wants/
approved/instructed, Ace's call/ruling/decision/words, Ace ruling, ruling/ruled/decided by Ace, per Ace,
`(Ace <date>` / `(Ace, <date>`. A claim is SOURCED when the claim's line or the line after it carries:
  * a Discord message id: a 17-20 digit number
  * a Telegram message id, which is a small per-chat integer, so it must be named: `Telegram msg 4184`,
    `Telegram message 4184`, `Telegram DM msg #4184`
  * a message link: discord.com/channels/..., t.me/..., slack.com/archives/...
  * a mem0 memory id: a UUID on a window that also says `mem0`
  * a card comment ref (`comment 62294`, `comment #62294`) whose comment itself carries one of the above
    (checked against the board; an unreadable or missing comment is not evidence)
  * a register id (`sr_...`) that config/owner-rules.jsonl beside this file's tree holds (no register: not evidence)
A citation counts inside `inline code` too. Not counted as a claim: text inside ``` fences or `inline code`, and the bare phrase quoted as a mention ("Ace said").
"Apollo's call" is not a claim about Ace.

Usage:
  ruling-citation-lint.py --text 'Ace said ship it'       exit 1 + one line per UNSOURCED claim, else 0
  ruling-citation-lint.py --file BODY.md                  same, over a file
  ruling-citation-lint.py --census [--db PATH]            read-only: every open card, UNSOURCED claims per card
  ruling-citation-lint.py --prompt-files [ROOT]           the tracked SOUL/AGENTS/CLAUDE files and memory templates;
                                                          no board there, so a `comment N` ref is not evidence
  ruling-citation-lint.py --self-test
Kill switch for the write-time refusal: RULING_CITATION_LINT=0 (the CLI --text/--file check ignores it).
check_fields also runs merge-hold-body (t_d478320e) on a card body: own off switch state/merge-hold-body.off;
RULING_CITATION_LINT=0 does not turn it off.
Stdlib only, Python 3.9+.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from typing import Callable, Optional

RULE = "ruling-citation"
KILL_ENV = "RULING_CITATION_LINT"

_ACE = r"\bace\b"
# "the owner" (t_c798e65f), with fewer words after it than his name: "that is the owner's call", "the owner decides" and
# "if it is wrong, the owner says stop" name who decides, not something he said.
_OWNER = r"\bthe\s+owner\b"
_DATE = r"\d{4}-\d{2}-\d{2}"
CLAIM_RE = re.compile(
    r"(?:"
    + _ACE + r"(?:'s|’s)\s+(?:call|ruling|decision|words|rule)\b"
    + r"|" + _ACE + r"\s+(?:said|says|told|ruled|rules|decided|decides|wants|wanted|approved|instructed|ruling)\b"
    + r"|" + _OWNER + r"(?:'s|’s)\s+(?:ruling|words|rule)\b"
    + r"|" + _OWNER + r"\s+(?:said|told|ruled|decided|wants|wanted|approved|instructed|ruling)\b"
    + r"|\b(?:ruling|ruled|decided|decision|call)\s+(?:by|from)\s+(?:ace|the\s+owner)\b"
    + r"|\bper\s+(?:ace|the\s+owner)\b"
    + r"|\(\s*(?:ace|the\s+owner)\s*,?\s+" + _DATE
    + r")",
    re.IGNORECASE,
)
MSG_ID_RE = re.compile(r"(?<!\d)\d{17,20}(?!\d)")
LINK_RE = re.compile(r"https?://(?:[\w.-]*\.)?(?:discord(?:app)?\.com/channels/|t\.me/|[\w-]+\.slack\.com/archives/)\S+",
                     re.IGNORECASE)
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
MEM0_RE = re.compile(r"\bmem0\b", re.IGNORECASE)
# Telegram numbers messages per chat from 1, so a bare short number proves nothing: require the platform word and
# "msg"/"message" beside it (Agora 2026-12-13: every card citing an owner ruling given in a Telegram DM was refused).
TELEGRAM_MSG_RE = re.compile(r"\btelegram\b[^\n]{0,24}?\b(?:msg|message)[ \t]*#?[ \t]*\d{1,12}\b", re.IGNORECASE)
COMMENT_REF_RE = re.compile(r"\bcomment\s*#?\s*(\d{1,12})\b", re.IGNORECASE)
REGISTER_ID_RE = re.compile(r"\bsr_[a-z0-9_]{3,60}\b")
REGISTER = os.path.join("config", "owner-rules.jsonl")  # written by scripts/settled.py record, which checks the quote
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_QUOTES = "\"'“”‘’"

FIX = "add the message id (17-20 digits; a Telegram one is written out, as in: Telegram msg 4184), a message link, a mem0 id or an owner-rule id (scripts/settled.py list) on that line or the next, or say 'Apollo's call' instead"


def _strip_code(text: str, inline: bool = True) -> list:
    """Lines of text with fenced blocks and (inline) code spans blanked; line numbers and columns are kept."""
    out, fence = [], None
    for line in str(text or "").splitlines():
        m = _FENCE_RE.match(line)
        if fence is not None:
            if m and m.group(1) == fence:
                fence = None
            out.append("")
            continue
        if m:
            fence = m.group(1)
            out.append("")
            continue
        out.append(_INLINE_CODE_RE.sub(lambda s: " " * len(s.group(0)), line) if inline else line)
    return out


def registered(rule_id: str, root: Optional[str] = None) -> bool:
    """The owner-rule register holds this id. No register on this host, or an unreadable one: False."""
    root = root or _fleet_root()
    if os.path.basename(os.path.dirname(root)) == "hooks-installed":  # the installed gate links scripts/, not config/
        root = os.path.dirname(os.path.dirname(root))
    try:
        with open(os.path.join(root, REGISTER), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if rule_id in line:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and row.get("op") == "record" and row.get("id") == rule_id:
                        return True
    except OSError:
        pass
    return False


def direct_citation(window: str, root: Optional[str] = None) -> bool:
    """A message id (Discord, or a named Telegram one), a message link, a mem0 UUID or a register id in this text."""
    return bool(MSG_ID_RE.search(window) or LINK_RE.search(window) or TELEGRAM_MSG_RE.search(window)
                or (UUID_RE.search(window) and MEM0_RE.search(window))
                or any(registered(i, root) for i in REGISTER_ID_RE.findall(window)))


_CONDITIONAL_RE = re.compile(r"\b(?:if|unless|whether|should|ask|asks|asked)\s+$", re.IGNORECASE)
# Temporal words are a condition only before a present/future claim (`when Ace wants it`); before a past-tense one
# they report what happened (`When Ace said ship it, we released`) and the claim needs its citation (Prism aa6894a817f1).
_TEMPORAL_RE = re.compile(r"\b(?:until|once|when|whenever)\s+$", re.IGNORECASE)
# A ruling that is still to come: `needs the owner's ruling`, `waiting for the owner's words`.
_PENDING_RE = re.compile(r"\b(?:needs?|awaits?|awaiting|pending|without|(?:wait|waits|waiting|ask|asks|asked)\s+for)\s+$", re.IGNORECASE)
_PAST_RE = re.compile(r"\b(?:said|told|ruled|decided|wanted|approved|instructed)\b", re.IGNORECASE)


def _is_mention(line: str, m) -> bool:
    """The bare phrase wrapped in quotes ("Ace said") is the phrase named, not a claim; `if Ace wants it`,
    `ask Ace`, `when Ace wants it` are conditions, not an attribution."""
    before = line[m.start() - 1] if m.start() > 0 else ""
    after = line[m.end()] if m.end() < len(line) else ""
    if before and after and before in _QUOTES and after in _QUOTES:
        return True
    head = line[:m.start()]
    if _CONDITIONAL_RE.search(head):
        return True
    if _PENDING_RE.search(head) and m.group(0).lower().startswith("the"):
        return True
    return bool(_TEMPORAL_RE.search(head)) and not _PAST_RE.search(m.group(0))


def claims(text: str) -> list:
    """[(line_no 1-based, phrase, window)] for every attribution claim outside code."""
    lines = _strip_code(text)
    cited = _strip_code(text, inline=False)  # same columns; an id inside backticks still cites
    out = []
    for i, line in enumerate(lines):
        for m in CLAIM_RE.finditer(line):
            if _is_mention(line, m):
                continue
            # Only this sentence or the immediately following line can cite a claim.
            # URL hostname dots are not followed by whitespace, so do not split them.
            boundaries = [x.end() for x in re.finditer(r"[.!?](?=\s|$)", line)]
            start = max([0] + [b for b in boundaries if b <= m.start()])
            end = min([len(line)] + [b for b in boundaries if b >= m.end()])
            nxt = cited[i + 1] if i + 1 < len(cited) else ""
            out.append((i + 1, m.group(0), cited[i][start:end] + "\n" + nxt))
    return out


def unsourced(text: str, comment_cites: Optional[Callable[[int], Optional[bool]]] = None,
              root: Optional[str] = None) -> list:
    """[(line_no, phrase)] for every UNSOURCED claim. comment_cites(id) -> True/False, or None when the board
    cannot be read (a comment reference is then UNSOURCED). root: the tree whose register counts (default: this file's)."""
    bad = []
    for ln, phrase, window in claims(text):
        if direct_citation(window, root):
            continue
        refs = [int(x) for x in COMMENT_REF_RE.findall(window)]
        if refs:
            if comment_cites is not None and any(comment_cites(r) is True for r in refs):
                continue
        bad.append((ln, phrase))
    return bad


def refusal(field: str, phrase: str) -> str:
    return (f"BLOCKED by {RULE}: \"{phrase}\" in the card {field} has no citation; {FIX}. "
            f"(Ace 2026-11-07, Discord msg 1568681380928295105; kill switch {KILL_ENV}=0)")


def disabled(env=None) -> bool:
    v = (env if env is not None else os.environ).get(KILL_ENV)
    return v is not None and str(v).strip().lower() in ("0", "off", "false", "no")


# ── merge-hold-body (t_d478320e) ──────────────────────────────────────────────────────────────
# A `merge-hold:` line in a card BODY holds nothing: only `operator-read: required` (scripts/lib/operator_read.py)
# or a merge-hold card COMMENT holds a PR. hermes-home#14188 (card t_23d76993) landed unread on a derived approve.
# Judged here because the CLI's create/edit hand this function the RESOLVED body, however it was supplied
# (--body, --body-file FILE or -, a heredoc, a here-string). Comments are not judged. RULING_CITATION_LINT does
# not turn this rule off; its own switch is the file <fleet root>/state/merge-hold-body.off.
MERGE_HOLD_RULE = "merge-hold-body"
MERGE_HOLD_OFF = os.path.join("state", "merge-hold-body.off")
_MH_LINE_RE = re.compile(r"^[\s>*_~#+-]*(?:\d+[.)]\s*)?[*_~]*merge-hold\s*:", re.IGNORECASE)
_MH_PHRASE_RE = re.compile(r"merge-hold\s*:\s*operator\s+read", re.IGNORECASE)
_OPERATOR_READ = []  # t_12b2e754: operator_read.py's own reader, loaded on first use (no second pattern here)


def _operator_read():
    """scripts/lib/operator_read.py beside this file, by path (the gate loads this lint by path; sys.path may point
    at another tree). Lazy: the gate's 50 ms load cap and its unsourced() calls never pay for it."""
    if not _OPERATOR_READ:
        import importlib.util
        f = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib", "operator_read.py")
        spec = importlib.util.spec_from_file_location("_rcl_operator_read", f)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _OPERATOR_READ.append(mod)
    return _OPERATOR_READ[0]


def _fleet_root() -> str:
    # <root>/scripts/lints/<this file>; abspath, not resolve: the live scripts/ may be a symlink.
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def merge_hold_body(text: str, root: Optional[str] = None) -> Optional[str]:
    """The merge-hold-body refusal for a card body, or None."""
    if os.path.exists(os.path.join(root or _fleet_root(), MERGE_HOLD_OFF)):
        return None
    for line in _strip_code(text):
        if _MH_LINE_RE.match(line) or _MH_PHRASE_RE.search(line):
            # Ask the reader only now: a body with no merge-hold text never loads operator_read.py. The card creator
            # turns any exception here into "checker unavailable" and refuses every create, so a reader that cannot
            # load counts as flag absent: this one body gets the ordinary refusal below (the conservative answer).
            try:
                if _operator_read().flagged(text or ""):
                    return None
            except Exception:
                pass
            return (f"BLOCKED by {MERGE_HOLD_RULE}: a card-body `merge-hold:` line holds nothing "
                    "(hermes-home#14188 landed unread). Put `operator-read: required` on its own line (the PR gets "
                    "the `hold` label at handback, the operator's --release clears it), or post `merge-hold: <reason>` "
                    f"as a card COMMENT; no hold wanted: drop the line. (t_d478320e; off switch {MERGE_HOLD_OFF})")
    return None


def check_fields(fields, comment_cites=None) -> Optional[str]:
    """fields: [(name, text)]. The merge-hold-body refusal for a body, else the refusal for the first UNSOURCED
    claim, or None."""
    for name, text in fields:
        if name == "body":
            held = merge_hold_body(text or "")
            if held:
                return held
    for name, text in fields:
        bad = unsourced(text or "", comment_cites)
        if bad:
            return refusal(name, bad[0][1])
    return None


# ── board (read-only) ─────────────────────────────────────────────────────────────────────────

def board_path(board=None, env=None) -> str:
    env = os.environ if env is None else env
    from pathlib import Path
    scripts = str(Path(__file__).resolve().parents[1])
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import kanban_board_resolve as kbr
    pin = "" if kbr._sandboxed(env) else (env.get(kbr.OVERRIDE_ENV) or "").strip()
    if pin:
        return pin
    root = kbr.cli_kanban_home(env)
    slug = board or "default"  # the writer has no current-board env fallback
    if not kbr.SLUG_RE.fullmatch(slug):
        raise sqlite3.OperationalError("invalid destination board")
    return os.path.join(root, "kanban.db") if slug == "default" else os.path.join(
        root, "kanban", "boards", slug, "kanban.db")


def connect_ro(path: str):
    if not os.path.isfile(path):
        raise sqlite3.OperationalError(f"no board db at {path}")
    # board_path also establishes the scripts import seat for this file-path-loaded lint.
    board_path()
    lib = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import sqlite_ro
    # Current state only (a kept snapshot could miss a just-written citing comment); no cache refresh
    # from a write-path hook. query_only + busy_timeout are set by sqlite_ro.
    return sqlite_ro.connect_ro(path, timeout=10, refresh=False, allow_stale=False)


def comment_resolver(con) -> Callable[[int], Optional[bool]]:
    cache: dict = {}

    def cites(cid: int) -> Optional[bool]:
        if cid not in cache:
            try:
                row = con.execute("SELECT body FROM task_comments WHERE id=?", (cid,)).fetchone()
            except sqlite3.Error:
                cache[cid] = None
            else:
                cache[cid] = bool(row) and direct_citation(row[0] or "")
        return cache[cid]
    return cites


def board_resolver(path: Optional[str] = None) -> Optional[Callable[[int], Optional[bool]]]:
    """A comment_cites for the live board, or None when it cannot be read (comment references cannot establish evidence)."""
    try:
        return comment_resolver(connect_ro(path or board_path()))
    except sqlite3.Error:
        return None


OPEN_EXCLUDED = ("done", "archived", "cancelled", "canceled")


def census(con) -> tuple:
    """(lines, n_claims, n_cards_with, n_open) over every open card. Read-only."""
    cites = comment_resolver(con)
    q = ",".join("?" * len(OPEN_EXCLUDED))
    cards = con.execute(f"SELECT id, title, body FROM tasks WHERE status NOT IN ({q}) ORDER BY created_at",
                        OPEN_EXCLUDED).fetchall()
    lines, n, with_ = [], 0, 0
    for tid, title, body in cards:
        hits = [(f, p) for f, text in (("title", title), ("body", body)) for _, p in unsourced(text or "", cites)]
        for cid, cbody in con.execute("SELECT id, body FROM task_comments WHERE task_id=? ORDER BY id", (tid,)):
            hits += [(f"comment {cid}", p) for _, p in unsourced(cbody or "", cites)]
        if hits:
            with_ += 1
            n += len(hits)
            lines += [f'{tid}: "{p}" ({f})' for f, p in hits]
    return lines, n, with_, len(cards)


# ── prompt files ──────────────────────────────────────────────────────────────────────────────
PROMPT_PATHSPECS = (":(glob)**/SOUL.md", ":(glob)**/AGENTS.md", ":(glob)**/CLAUDE.md", ":(glob)fleet/memory-templates/*.md")


def prompt_files(root: str) -> list:
    out = subprocess.run(["git", "-C", root, "ls-files", "-z", "--", *PROMPT_PATHSPECS], capture_output=True, text=True,
                         check=True, timeout=60).stdout
    return [p for p in out.split("\0") if p]


def check_prompt_files(root: str) -> int:
    root = os.path.abspath(root)
    sys.path.insert(0, os.path.join(_fleet_root(), "scripts", "lib"))
    import lint_scope  # here, not at the top: the write-time gate loads this file on every board call
    files, found = prompt_files(root), []
    if not files:
        print("prompt files: none found, nothing was checked", file=sys.stderr)
        return 2
    for rel in files:
        with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as fh:
            found += [f'{rel}:{ln}: "{p}" UNSOURCED; {FIX}' for ln, p in unsourced(fh.read(), root=root)]
    scope = lint_scope.from_env(root, "ruling-citation-lint", inputs=["scripts/lints/ruling-citation-lint.py", REGISTER])
    bad = scope.split(found, owner_delim=":", base_args=lambda br: ["--prompt-files", br],
                      base_parse=lambda out: [ln for ln in out.splitlines() if " UNSOURCED; " in ln])
    for line in bad:
        print(line)
    print(f"prompt files: {len(bad)} UNSOURCED claim(s) in {len(files)} file(s)")
    return 1 if bad else 0


# ── self-test ─────────────────────────────────────────────────────────────────────────────────

def self_test() -> int:
    cases = [
        ("Ace said ship it", 1),
        ("Ace said ship it (Discord msg 1568681380928295105)", 0),
        ("Ace said ship it\nsource: https://discord.com/channels/1/2/3", 0),
        ("a quarantine is its own ruling by Ace", 1),
        ("Apollo's call: ship it", 0),
        ("```\nAce said ship it\n```", 0),
        ("the `Ace said` phrase", 0),
        ('phrases such as "Ace said", "Ace\'s call"', 0),
        ("(Ace 2026-11-07 09:40) ship it", 1),
        ("per Ace, mem0 3f2b8c1e-1d2a-4c3b-9e8f-0123456789ab", 0),
        ("ACE's call", 1),
        ("Ace approved option B (Telegram msg 3944)", 0),
        ("Ace ruling, Telegram DM message #4184: build the fallback", 0),
        ("Ace approved option B, msg 3944", 1),
        ("Ace approved option B on Telegram at 11:07", 1),
        ("Ace approved option B, Telegram msg\n3944", 1),
        ("the race said nothing; a place wants", 0),
        ("a separate docs pass if Ace wants it", 0),
        ("When Ace said ship it yesterday, we released.", 1),
        ("the owner ruled that agents land it", 1),
        ("The owner's ruling: ship it (Discord 1568681380928295105)", 0),
        ("that is the owner's call; the owner decides; it needs the owner's ruling", 0),
        ("it matches the owner's ruling", 1),
        ("removed per the owner", 1),
        ("a ruling by the owner", 1),
        ("the owner of the PR said so; the owner opens it", 0),
        ("ask the owner; if the owner wants it, ship it", 0),
        ("Ace said ship it (`1568681380928295105`)", 0),
        ("Ace said ship it.\nsource: `1568681380928295105`", 0),
        ("Ace said ship it (sr_no_such_rule_here)", 1),
    ]
    bad = [(t, want, len(unsourced(t))) for t, want in cases if len(unsourced(t)) != want]
    for t, want, got in bad:
        print(f"FAIL {t!r}: want {want} got {got}")
    print("self-test:", "FAIL" if bad else f"ok ({len(cases)} cases)")
    return 1 if bad else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--text")
    g.add_argument("--file")
    g.add_argument("--census", action="store_true")
    g.add_argument("--prompt-files", nargs="?", const=_fleet_root(), metavar="ROOT")
    g.add_argument("--self-test", action="store_true")
    ap.add_argument("--db", help="board db (default: <fleet root>/kanban.db)")
    a = ap.parse_args(argv)
    if a.self_test:
        return self_test()
    if a.prompt_files:
        return check_prompt_files(a.prompt_files)
    if a.census:
        path = a.db or board_path()
        try:
            con = connect_ro(path)
            lines, n, with_, total = census(con)
        except sqlite3.Error as e:
            print(f"census: cannot read {path}: {e}", file=sys.stderr)
            return 2
        for line in lines:
            print(line)
        print(f"census: {n} UNSOURCED claim(s) on {with_} of {total} open card(s) ({path})")
        return 0
    text = a.text if a.text is not None else open(a.file, encoding="utf-8", errors="replace").read()
    bad = unsourced(text, board_resolver(a.db))  # None resolves the default board (Prism 3ef15fe92e3b)
    for ln, p in bad:
        print(f'line {ln}: "{p}" UNSOURCED; {FIX}')
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
