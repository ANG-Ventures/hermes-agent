#!/usr/bin/env python3
# SCHEDULE: manual (the operator runs it on copied boards before a real Linear enrolment)
"""Rehearse a whole Linear enrolment of COPIED boards against an in-process fake provider: nothing leaves the machine.

HOME is a throwaway ``HERMES_HOME``: copied board files that were never enrolled, a ``config.yaml`` that routes them to
``linear`` (each with ``recovery_checkpoint: true``, and ``withheld_texts: true`` where the real board will have it: without
it one refused text fails the rehearsal), and the host's secret stores (``secrets/op-cache``,
``state/secret-served``, ``config/secret-classes.json``; links are fine, they are only read). The copies are enrolled
and written to. Refused: a home that is live or that the shell itself uses (``HERMES_HOME``, ``HERMES_KANBAN_HOME``, the
directory of ``HERMES_KANBAN_DB``), a board file that lies outside HOME, a linked ``kanban.db*`` file, and a report path
that exists.

Per board, through the real CLI parser and the registered tool: ``linear-sync`` until nothing more is sent, a cold
``linear-sync --rebuild`` in a blank home that holds only the config and the checkpoint, then ``show`` of every included
card by CLI and by ``kanban_show``. A text the send filter refuses must be named by the checkpoint, the rebuild and
``show``, and everything else must come back exactly. When the checkpoint cannot be used, the rebuild runs again without
it, so the output also says what a host with no checkpoint would get back.

Output: counts, seconds, card ids, field names and refusal codes. Never a card's text. The transport's HTTP layer is
the fake, and an audit hook refuses (and counts) every socket connect, lookup or datagram and every child process
(plugin loading asks git for a version: refused too, and no failure).
The fake answers at once, so the seconds are this machine's own work; a real run adds the provider's reply time.

    <venv>/bin/python scripts/linear_rehearse.py HOME [--board SLUG ...] [--json REPORT.json]

Exit 0: every check passed (refused texts are listed, and are no failure when every reader names them); 1: a check
failed; 2: refused to run.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DENIED = frozenset({
    "socket.connect", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo", "socket.gethostbyname",
    "socket.gethostbyaddr", "socket.getnameinfo", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
    "os.fork", "os.forkpty"})
MAX_SYNCS = 6   # per board; the loop ends earlier when nothing is pending or a run moved nothing more
_CODE = re.compile(r"egress:[a-z_]+(?::[a-z_]+)?|[a-z]+(?:_[a-z]+)+|[A-Z][A-Za-z]*(?:Error|Refused)")
# A refused field, and the harmless value that takes its place so the next refused field of the same record shows.
NEUTRAL = {"title": ("title", "card"), "body": ("body", ""), "status": ("status", "todo"),
           "comment": ("body", "note"), "author": ("author", "agent"), "created_at": ("created_at", 1)}


class Refused(Exception):
    """The rehearsal does not start."""


def deny_network() -> Counter:
    """Refuse every connection, lookup and child process of this interpreter from now on; the attempts by event."""
    tried: Counter = Counter()

    def hook(event: str, _args) -> None:
        if event in DENIED:
            tried[event] += 1
            raise PermissionError(f"linear_rehearse: {event} refused")

    sys.addaudithook(hook)
    return tried


class LogCount(logging.Handler):
    """Log lines are counted by logger, never printed: this process handles card text."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.seen: Counter = Counter()

    def emit(self, record: logging.LogRecord) -> None:
        self.seen[f"{record.name}:{record.levelname}"] += 1


class Probe:
    """What the real run decides as it goes: the refusal of each key, and the seconds inside two of its steps."""

    def __init__(self) -> None:
        self.refused: dict = {}
        self.seconds: dict = {}

    def reset(self) -> None:
        self.refused, self.seconds = {}, {"enrol": [], "publish": []}

    def install(self) -> None:
        from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_out as lo, kanban_linear_transport as lt
        judge, send = lo._refusal, lt.LinearTransport.send_batch

        def refusal(conn, transport, rev):
            reason = judge(conn, transport, rev)
            if reason:
                self.refused[(rev.kind, rev.key)] = reason
            return reason

        def send_batch(transport, revs):
            failed, alias_error = send(transport, revs)
            self.refused.update({(revs[i].kind, revs[i].key): reason for i, reason in failed.items()})
            return failed, alias_error

        lo._refusal, lt.LinearTransport.send_batch = refusal, send_batch
        lo.enroll, cp.publish = self._timed("enrol", lo.enroll), self._timed("publish", cp.publish)

    def _timed(self, step: str, real):
        def call(*args, **kwargs):
            start = time.perf_counter()
            try:
                return real(*args, **kwargs)
            finally:
                self.seconds[step].append(time.perf_counter() - start)
        return call


def launch_roots() -> list:
    """The board roots this shell itself uses, read before :func:`isolate`: no list of live roots has a custom home."""
    from hermes_constants import get_default_hermes_root
    roots = [get_default_hermes_root().expanduser().resolve()]
    if pinned := os.environ.get("HERMES_KANBAN_HOME", "").strip():
        roots.append(Path(pinned).expanduser().resolve())
    if pinned := os.environ.get("HERMES_KANBAN_DB", "").strip():
        roots.append(Path(pinned).expanduser().resolve().parent)
    return roots


def isolate(home: Path) -> None:
    """Point this process at ``home`` only, with no board pin, worker identity or Linear credential."""
    for name in list(os.environ):
        if name.startswith(("HERMES_KANBAN_", "HERMES_SESSION_", "KANBAN_MIRROR_")) or name == "OP_CACHE_DIR":
            del os.environ[name]
    os.environ.update(HERMES_HOME=str(home), HERMES_KANBAN_SANDBOX="1")


@contextlib.contextmanager
def at_home(home: Path):
    before = os.environ["HERMES_HOME"]
    os.environ["HERMES_HOME"] = str(home)
    try:
        yield
    finally:
        os.environ["HERMES_HOME"] = before


def verb(*argv: str) -> tuple[int, str, str]:
    """One ``hermes kanban`` command through the real parser: ``(exit code, stdout, stderr)``."""
    from hermes_cli import kanban as kc
    parser = kc.build_parser(argparse.ArgumentParser(prog="hermes", add_help=False).add_subparsers(dest="_top"))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = kc.kanban_command(parser.parse_args(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return rc, out.getvalue(), err.getvalue()


def step(board: str, what: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {board}: {what}", file=sys.stderr, flush=True)


def said(text: str) -> str:
    """The verb's own refusal line (``kanban: ...``): ids, counts and codes, no card text."""
    return next((line[:300] for line in text.splitlines() if line.startswith("kanban: ")), "")


def boards_of(home: Path, wanted: list, launched: list) -> dict:
    """``{board: settings}`` of the copies to rehearse; :class:`Refused` for anything live, enrolled or unrouted."""
    from hermes_cli import kanban_backend_setting as kbs, kanban_db as kb, kanban_db_connect as kbc
    from hermes_cli import kanban_linear_out as lo
    live = [*launched, *(root.resolve() for root in kb._production_kanban_roots())]

    def is_live(path: Path) -> bool:   # by file identity too: a case-insensitive volume has many spellings of one home
        return any(kb._rel_to_dir(path, root) is not None for root in live)

    if is_live(home):
        raise Refused(f"{home} is, or is inside, a live Hermes home (or one this shell uses); rehearse on copies")
    found = {}
    for board in wanted or sorted(kb.linear_backend_boards()):
        try:
            cfg = kbs.linear_enrollment(board, strict=True)
        except ValueError as exc:
            raise Refused(f"{board}: kanban.linear.boards.{board}.{exc}") from exc
        if cfg is None or not cfg.get("recovery_checkpoint"):
            raise Refused(f"{board}: needs kanban.backend.boards.{board}: linear and a complete "
                          f"kanban.linear.boards.{board} with recovery_checkpoint: true")
        db = kb.kanban_db_path(board)
        if not db.is_file():
            raise Refused(f"{board}: no copied board file at {db}")
        real = db.resolve()
        if is_live(real):
            raise Refused(f"{board}: {db} is in a live Hermes home (or one this shell uses); rehearse on a copy")
        if home not in real.parents:
            raise Refused(f"{board}: {db} is linked to another file; rehearse on a copy")
        # Opening a board writes the files beside it (init lock, journal), and every verb opens the default board too.
        for file in (*home.glob("kanban.db*"), *db.parent.glob("kanban.db*")):
            if file.is_symlink() or (file.is_file() and file.stat().st_nlink != 1):
                raise Refused(f"{board}: {file} is linked to another file; rehearse on a copy")
        with kbc.connect_closing(board=board, readonly=True) as conn:
            if lo._owner_row(conn) is not None or lo._unenrolled_boards(conn):
                raise Refused(f"{board}: this copy was enrolled before; the fake provider holds none of its records")
        found[board] = cfg
    if not found:
        raise Refused("no board in config.yaml is routed to linear")
    if len({cfg["workspace_id"] for cfg in found.values()}) != 1:
        raise Refused("the boards name different workspaces; rehearse one workspace at a time")
    return found


def local_records(conn) -> dict:
    """What Linear must end up holding, read from the board's own rows: ``{(kind, key): value}``, included cards only."""
    from hermes_cli import kanban_linear_out as lo, kanban_mirror_egress as eg
    out = lo.excluded_cards(conn)
    records = {("card", tid): (title, eg.strip_origin_stamp(body or ""), status, priority) for tid, title, body, status,
               priority in conn.execute("SELECT id, title, body, status, priority FROM tasks") if tid not in out}
    for cid, tid, body in conn.execute("SELECT id, task_id, body FROM task_comments"):
        if ("card", tid) in records:
            records[("comment", str(cid))] = (tid, body)
    for parent, child, kind in conn.execute("SELECT parent_id, child_id, COALESCE(kind, 'blocks') FROM task_links"):
        if ("card", parent) in records and ("card", child) in records:
            records[("link", f"{parent}>{child}")] = kind
    return records


def provider_records(fake, settings: dict) -> dict:
    """The same shape, read from the fake's store and not through the transport. The boards share one fake: a board's
    records are those of its team and namespace. A stored text that is not what Linear makes of the source text is no
    match."""
    from hermes_cli import kanban_linear_comment_index as ci, kanban_linear_out as lo, kanban_linear_transport as lt
    from hermes_cli import kanban_linear_split_index as si
    from tests.hermes_cli.linear_fake import linear_markdown
    records = {}
    for issue in fake.issues.values():
        if issue["team"] != settings["team_id"]:
            continue
        for url, attachment in issue["attachments"].items():
            meta = attachment["metadata"]
            if not url.startswith(f"{lt.URL_ROOT}{settings['namespace']}/") or meta["schema"] == si.PART_SCHEMA:
                continue
            card, tid, index = meta.get("card") or {}, meta["task_id"], meta["comments"]
            if si.is_split(index):
                got = si.read(index, lambda n: issue["attachments"].get(si.part_url(url, n), {}).get(
                    "metadata", {}).get("part"), {})
                index = got[0] if got else {}   # a missing part: every comment of the card reads as absent
            shown = (issue["title"], issue["description"], issue["state"], issue["priority"])
            stored = (card.get("title"), linear_markdown(card.get("src")), f"state-{card.get('status')}",
                      lo.priority_bucket(card.get("priority")))
            records[("card", tid)] = ((card.get("title"), card.get("src"), card.get("status"), card.get("priority"))
                                      if shown == stored else "issue and record differ")
            for key, entry in (ci.decode(index) if ci.is_encoded(index) else index).items():
                comment = fake.comments.get(entry["id"])
                records[("comment", key)] = (tid, comment["body"]) if comment and comment["issue"] == issue["id"] else None
            for key, link in meta["links"].items():
                records[("link", key)] = (link.get("state") or {}).get("kind")
    return records


def code_of(reason: str) -> str:
    """The fixed code in a pending reason, without the id before it."""
    match = _CODE.search(reason.partition(": ")[2] or reason)
    return match.group(0) if match else "other"


def judged(transport, rev) -> list:
    """Every ``(field, code)`` egress refuses in ``rev``; the run itself stops at the first."""
    found, payload = [], rev.payload
    while reason := transport.refusal(replace(rev, payload=payload)):
        code, field = code_of(reason), ""
        if code.count(":") == 2:
            code, _, field = code.rpartition(":")
        found.append((field, code))
        name, value = NEUTRAL.get(field, ("", None))
        if not name or payload["state"].get(name) == value:
            break
        payload = {**payload, "state": {**payload["state"], name: value}}
    return found


def unsent(conn, settings: dict, probe: Probe) -> dict:
    """``{(kind, key): (card, [(field, code), ...])}`` of what is still pending. No code: nothing in that record is
    refused, it waits for its card."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo, kanban_linear_rebuild as klr
    from hermes_cli import kanban_linear_transport as lt
    pending = klr.unconfirmed(conn)
    if not pending:
        return {}
    transport, found = lt.build(settings).bind(conn), {}
    with lo.sr.one_store_reading():
        for ref in pending:
            kind, _, key = ref.partition(":")
            state = cap._state(conn, kind, key)
            card = key if kind == "card" else key.partition(">")[2] if kind == "link" else (state or {}).get("task_id")
            codes = judged(transport, lo.Revision(kind, key, 0, "", lo._payload(kind, key, state)))
            if not codes and (kind, key) in probe.refused:   # refused by size or by the provider, not by egress
                codes = [("", code_of(probe.refused[(kind, key)]))]
                if kind == "link" and codes[0][1].count(":") == 2:   # it names a text of its card, which is listed there
                    codes = []
            found[(kind, key)] = (card, codes)
    return found


def field_name(kind: str, key: str, field: str) -> str:
    """The field as ``linear-release-secret --field`` names it."""
    return f"{field or 'comment'}:{key}" if kind == "comment" else f"link {key}" if kind == "link" else field or "record"


def cold_rebuild(board: str, home: Path, blank: Path, fake, *, checkpoint: bool) -> dict:
    """``linear-sync --rebuild`` in ``blank``, which holds the config and (``checkpoint``) the witness, nothing else."""
    from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp
    step(board, "cold rebuild" + ("" if checkpoint else " with no checkpoint"))
    witness = cp._path(cp.operational_path(kb.kanban_db_path(board)))
    blank.mkdir()
    shutil.copyfile(home / "config.yaml", blank / "config.yaml")
    with at_home(blank):
        dest = cp._path(kb.kanban_db_path(board))
        dest.parent.mkdir(parents=True, exist_ok=True)
        if checkpoint:
            shutil.copyfile(witness, dest)
        start, requests = time.perf_counter(), len(fake.http)
        rc, out, err = verb("--board", board, "linear-sync", "--rebuild")
    got = re.search(r"staged=(\d+) .*completeness=([a-z-]+);", out)
    return {"exit": rc, "seconds": time.perf_counter() - start, "requests": len(fake.http) - requests,
            "staged": int(got[1]) if got else 0, "completeness": got[2] if got else "unknown", "refusal": said(err),
            "named": sorted(list(m) for m in re.findall(r"^withheld text: (\S+) (\S+) ([a-z_:]+)", out, re.M))}


def check_shows(board: str, blank: Path, local: dict, pending: dict, refused: list) -> dict:
    """``show`` of every included card in the rebuilt home, by CLI and by the worker tool; ids of the ones that are
    absent, differ between the two, or differ from the source board. ``pending`` is what Linear was never sent and
    ``refused`` the texts among it: such a comment must be absent, such a card a stub, and the card must name both."""
    from tools import kanban_tools  # noqa: F401  (registers kanban_show)
    from tools.registry import registry
    comments: dict = {}
    for (kind, key), value in local.items():
        if kind == "comment" and (kind, key) not in pending:
            comments.setdefault(value[0], {})[int(key)] = value[1]
    names: dict = {}
    for tid, field, code in refused:
        names.setdefault(tid, []).append({"field": field, "code": code})
    step(board, "show of every included card")
    result: dict = {"cards": 0, "absent": [], "cli_worker_differ": [], "source_differ": []}
    start = time.perf_counter()
    with at_home(blank):
        for tid in sorted(key for kind, key in local if kind == "card"):
            result["cards"] += 1
            rc, out, _ = verb("--board", board, "show", tid, "--json")
            worker = json.loads(registry.dispatch("kanban_show", {"board": board, "task_id": tid}))
            if rc or "task" not in worker:
                result["absent"].append(tid)
                if not rc or "task" in worker:
                    result["cli_worker_differ"].append(tid)
                continue
            view = json.loads(out)
            if view != worker:
                result["cli_worker_differ"].append(tid)
            stub = ("card", tid) in pending
            shown = (view["task"]["title"], view["task"]["body"] or "") if not stub else view["recovery"].get("stub")
            if (view["task"]["id"] != tid or shown != (True if stub else local[("card", tid)][:2])
                    or view["recovery"].get("withheld_texts", []) != names.get(tid, [])
                    or {c["id"]: c["body"] for c in view["comments"]} != comments.get(tid, {})):
                result["source_differ"].append(tid)
    return {**result, "seconds": time.perf_counter() - start}


def rehearse(board: str, settings: dict, fake, probe: Probe, home: Path, work: Path) -> dict:
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_linear_checkpoint as cp
    from hermes_cli import kanban_linear_out as lo
    probe.reset()
    first = len(fake.http)
    report: dict = {"board": board, "syncs": [], "error": ""}
    pending: dict = {}
    for n in range(1, MAX_SYNCS + 1):
        step(board, f"sync {n}")
        start, requests, busy, before = time.perf_counter(), len(fake.http), fake.seconds, set(pending)
        rc, _out, err = verb("--board", board, "linear-sync")
        report["syncs"].append({"exit": rc, "seconds": time.perf_counter() - start, "fake_seconds": fake.seconds - busy,
                                "requests": len(fake.http) - requests})
        with kbc.connect_closing(board=board) as conn:
            enrolled = lo._owner_row(conn) is not None
            pending = unsent(conn, settings, probe) if enrolled else {}
        if rc in (1, 2) or not enrolled:
            report["error"] = said(err) or f"linear-sync exit {rc}"
            return report
        if not pending or set(pending) == before:   # done, or a whole run moved nothing more
            break
    report["still_moving"] = bool(pending) and set(pending) != before
    with kbc.connect_closing(board=board) as conn:
        local = local_records(conn)
        included, excluded, withheld, _ = lo.disposition(conn)
        conflicts = conn.execute("SELECT count(*) FROM kanban_linear_out_conflict").fetchone()[0]
        gate = lo.linear_gate(conn)
        refusals = Counter(gate.claim_refusal(conn, key) or "" for (kind, key), value in local.items()
                           if kind == "card" and value[2] not in ("done", "archived", "cancelled"))
    report["claims_refused"] = {code: n for code, n in sorted(refusals.items()) if code}
    witness = cp.read(cp._path(cp.operational_path(kb.kanban_db_path(board))))
    remote = provider_records(fake, settings)
    differ = sorted(f"{kind} {key}" for kind, key in local.keys() | remote.keys()
                    if (kind, key) not in pending and local.get((kind, key)) != remote.get((kind, key)))
    codes = Counter(code for _, found in pending.values() for _, code in found)
    report.update(
        included=included, excluded=sum(excluded.values()), withheld=withheld, conflicts=conflicts,
        local=dict(Counter(kind for kind, _ in local)), sent=dict(Counter(kind for kind, _ in remote)),
        refusal_codes=dict(sorted(codes.items())),
        refused=sorted([card, field_name(kind, key, field), code] for (kind, key), (card, found) in pending.items()
                       for field, code in found),
        waiting=dict(Counter(kind for (kind, _), (_, found) in pending.items() if not found)),
        readback_differ=differ, checkpoint=witness["state"] if witness else "missing",
        enrol_seconds=probe.seconds["enrol"][0], publish_seconds=sum(probe.seconds["publish"]))
    blank = work / f"cold-{board}"
    report["cold"] = cold_rebuild(board, home, blank, fake, checkpoint=True)
    if report["cold"]["exit"]:
        blank = work / f"cold-{board}-no-checkpoint"
        report["cold_no_checkpoint"] = cold_rebuild(board, home, blank, fake, checkpoint=False)
    report["shows"] = check_shows(board, blank, local, pending, report["refused"])
    sizes = range(first, len(fake.http))
    biggest = max(sizes, key=lambda i: fake.sizes[i])
    report["requests"] = {"total": len(sizes), "largest_bytes": fake.sizes[biggest], "largest_op": fake.http[biggest]}
    shows = report["shows"]
    report["checks"] = {
        "readback exact": not differ and not conflicts and not report["still_moving"],
        "cold rebuild matched-to-checkpoint": (report["cold"]["completeness"] == "matched-to-checkpoint"
                                               and report["cold"]["staged"] == included),
        "every refused text named by the rebuild": report["cold"]["named"] == report["refused"],
        "CLI show == worker show, every card": not (shows["absent"] or shows["cli_worker_differ"]
                                                     or shows["source_differ"])}
    return report


def _ids(ids: list) -> str:
    return ", ".join(ids[:20]) + (f" and {len(ids) - 20} more" if len(ids) > 20 else "")


def lines_of(r: dict) -> list:
    """The board's report as text."""
    lines = [f"== {r['board']}"]
    for n, s in enumerate(r["syncs"], 1):
        lines.append(f"sync {n}: exit={s['exit']} seconds={s['seconds']:.1f} (fake provider {s['fake_seconds']:.1f}) "
                     f"requests={s['requests']}")
    if r["error"]:
        return [*lines, f"STOPPED: {r['error']}", "FAIL  the board did not enrol"]
    count = lambda d: ", ".join(f"{k}={n}" for k, n in sorted(d.items())) or "none"  # noqa: E731
    lines += [
        f"enrol: seconds={r['enrol_seconds']:.1f} (inside sync 1); checkpoint publish: seconds={r['publish_seconds']:.1f}",
        f"cards: included={r['included']} excluded={r['excluded']}; withheld links: {count(r['withheld'])}",
        "sent: " + " ".join(f"{k}s={r['sent'].get(k, 0)}/{r['local'].get(k, 0)}" for k in ("card", "comment", "link")),
        f"requests: total={r['requests']['total']} largest={r['requests']['largest_bytes']} bytes "
        f"({r['requests']['largest_op']})",
        f"refused: {count(r['refusal_codes'])}"]
    lines += [f"  {card} {field}: {code}" for card, field, code in r["refused"]]
    lines.append(f"checkpoint: {r['checkpoint']}")
    for name, label in (("cold", "cold rebuild"), ("cold_no_checkpoint", "cold rebuild with no checkpoint")):
        if name in r:
            c = r[name]
            lines.append(f"{label}: exit={c['exit']} seconds={c['seconds']:.1f} requests={c['requests']} "
                         f"staged={c['staged']}/{r['included']} completeness={c['completeness']}"
                         + (f" ({c['refusal']})" if c["refusal"] else ""))
    s = r["shows"]
    lines.append(f"show: cards={s['cards']} absent={len(s['absent'])} cli/worker differ={len(s['cli_worker_differ'])} "
                 f"source differ={len(s['source_differ'])} seconds={s['seconds']:.1f}")
    if r["refused"]:
        behind = f"; waiting behind a refused card: {count(r['waiting'])}" if r["waiting"] else ""
        cold, stubs = r.get("cold_no_checkpoint"), len({c for c, field, _ in r["refused"] if ":" not in field})
        lines.append(
            f"EFFECT of {len(r['refused'])} refused text(s): the rest of the board "
            f"{'did not all sync' if r['readback_differ'] or r['still_moving'] else 'synced'}{behind}. The checkpoint "
            f"is {r['checkpoint']}; a cold rebuild from it "
            + (f"is refused, and without it gets back {cold['staged']} of {r['included']} cards. " if cold else
               f"gets back {r['cold']['staged']} of {r['included']} cards, {stubs} of them as a stub without its text, "
               f"and names {len(r['cold']['named'])} text(s). ")
            + f"Active cards that cannot be claimed: {count(r['claims_refused'])}.")
    for what, ids in (("readback differs", r["readback_differ"]), ("show absent", s["absent"]),
                      ("CLI and worker show differ", s["cli_worker_differ"]), ("show differs from source", s["source_differ"])):
        if ids:
            lines.append(f"{what}: {_ids(ids)}")
    return lines + [f"{'PASS' if ok else 'FAIL'}  {name}" for name, ok in r["checks"].items()]


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="Rehearse a Linear enrolment of copied boards, offline.")
    ap.add_argument("home", type=Path, help="throwaway HERMES_HOME with the copied boards; it is written to")
    ap.add_argument("--board", action="append", default=[], help="only this board (repeatable; default: every linear one)")
    ap.add_argument("--json", type=Path, help="also write the report here; the file must not exist")
    args = ap.parse_args(argv)
    home = args.home.resolve()
    sys.path.insert(0, str(REPO))
    launched = launch_roots()
    isolate(home)
    logs = LogCount()
    logging.getLogger().addHandler(logs)
    from hermes_cli import kanban_linear_transport as lt, linear_client as lc
    from tests.hermes_cli.linear_fake import MeteredLinear
    tried = deny_network()
    try:
        boards = boards_of(home, args.board, launched)
        # A new file, made before the run: an existing path may be, or link to, a live board.
        report_file = args.json.open("x", encoding="utf-8") if args.json else None
    except (Refused, OSError) as exc:
        print(f"linear_rehearse: refused: {exc}", file=sys.stderr)
        return 2
    fake, probe, build = MeteredLinear(), Probe(), lt.build
    fake.org = next(iter(boards.values()))["workspace_id"]
    lc.http_post, lc._OPENER = fake.post, None
    lt.build = lambda e, **_kw: build(e, post=fake.post, token_source=lambda: "rehearsal")
    probe.install()
    reports = []
    with tempfile.TemporaryDirectory(prefix="linear-rehearse-", dir=home.parent) as tmp:
        for board, settings in boards.items():
            try:
                reports.append(rehearse(board, settings, fake, probe, home, Path(tmp).resolve()))
            except Exception as exc:   # its message could quote a card: name the type and the place only
                frame = exc.__traceback__
                while frame.tb_next:
                    frame = frame.tb_next
                where = f"{Path(frame.tb_frame.f_code.co_filename).name}:{frame.tb_lineno}"
                reports.append({"board": board, "syncs": [], "error": f"{type(exc).__name__} at {where}"})
            print("\n".join(lines_of(reports[-1])), flush=True)
    network = {event: n for event, n in tried.items() if event.startswith("socket.")}
    children = sum(tried.values()) - sum(network.values())
    summary = {"boards": reports, "network_attempts": network, "child_processes_refused": children, "log_lines": dict(logs.seen),
               "provider": {"requests": len(fake.http), "hourly_quota": fake.hourly, "over_quota": fake.limited,
                            "request_cap_bytes": fake.request_cap, "over_cap": fake.over_cap}}
    ok = not network and not fake.limited and not fake.over_cap and all(
        not r["error"] and all(r["checks"].values()) for r in reports)
    print(f"== all boards\nprovider: requests={len(fake.http)} of {fake.hourly} an hour, over quota={fake.limited}, "
          f"over the {fake.request_cap}-byte cap={fake.over_cap}\n"
          f"network attempts refused: {sum(network.values())}; child processes refused: {children}\n"
          f"log lines (warning or worse): {dict(logs.seen) or 'none'}\n"
          f"{'PASS' if ok else 'FAIL'}  rehearsal")
    if report_file:
        with report_file:
            report_file.write(json.dumps(summary, indent=2) + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())