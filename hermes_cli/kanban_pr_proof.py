"""The handback's proof as a GitHub PR artifact named ``worker-proof`` (t_3e0a8bd2, trial t_0e47562d).

Owner ruling 2026-12-18 19:02 PST: PR artifacts are where proof lives on every fleet PR. This module renders the
handback's evidence (the Test/verified line, ``Proof:`` / ``revert-fails:`` / ``live-evidence:`` lines, commands and
their output tails from the metadata, card attachments and links, the full summary and metadata) as Markdown and
attaches it to each of the card's OWN open PRs, pinned to the head the handback describes.

Seam: :func:`kanban_pr_freshness.check` calls the applier for every own, non-draft PR (after the ready flip, BEFORE
any update-branch), the same handback path the Intent block rides (``kanban_db.complete_task``; a non-milestone
``request_review`` completes through it too).

* Writer: hermes-home ``scripts/pr_artifact.py`` (``attach()``: refuses a moved head, a closed PR, > 4 MiB, a bad
  name) loaded from the fleet root when present, else :func:`_attach_fallback` here with the same checks, so pool
  hosts without the home tree attach too. Both get :func:`gh_run` (timeout-bounded, API version header).
* Pinning: the head is the one the gate read for this handback; the writer re-reads the live head and attaches
  nothing when it moved. GitHub does not validate ``commit_oid``, so that re-read is the only guard.
* Once per handback: the applier remembers ``(repo, number, head)``; the gate's re-arm second pass attaches nothing.
* Markdown only (``generic``): the content is built from worker text, and an HTML artifact runs JS in the reader's
  browser. One name per producer, so a new head makes a new version and the older ones show Outdated.
* Visibility (operator send-back 2026-12-18): the repo's ``visibility`` is read first (cached per repo). Only a
  ``private`` repo gets the full proof; a public or internal repo gets the Verification lines alone (no summary,
  metadata, command output, card links or attachment names); an unreadable visibility attaches nothing.
* Fail-open: any failure is one log line plus ``entry["proof"]`` in the handoff metadata; it never blocks a handback.
  Kill switch ``KANBAN_PR_PROOF=0`` / ``KANBAN_HANDOFF_PR_PROOF=0`` (env) or ``kanban.pr_proof: false`` (config).
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

from hermes_cli import kanban_close_dry_run as _dry

_log = logging.getLogger(__name__)

NAME = "worker-proof"
API_VERSION = "2026-03-10"
MAX_BYTES = 4 * 1024 * 1024        # measured ceiling (t_0e47562d); same as pr_artifact.MAX_BYTES
BODY_CAP = 512 * 1024              # what we render; far under the ceiling
SECTION_CAP = 64 * 1024            # per free-text section (summary, metadata, one command block)
CARD_URL = "https://kanban.ace/t/%s"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
STAGE_RE = re.compile(r"^\s*(?:Test|Code|Plan)\s*·", re.I)
LINE_KEYS_RE = re.compile(r"^\s*(?:proof|revert-fails|live-evidence|problem)\s*:", re.I)
COMMAND_KEYS = ("commands", "commands_run", "verification", "verify", "proof", "test_output", "tests_output",
                "output", "battery")
LINK_KEYS = ("screenshot", "screenshots", "links", "urls", "evidence", "attachments", "artifacts", "report")
COUNT_KEYS = ("tests", "tests_run", "tests_passed", "tests_failed", "revert_fails", "live_evidence")
URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+")
_TIMEOUT_S = 30
VISIBILITY_TTL_S = 3600
_visibility_cache: dict = {}   # repo -> (visibility, read_at); only successful reads are cached

GhFn = Callable[..., str]                      # (args, stdin=None) -> stdout; raises on failure
ProofFn = Callable[..., str]                   # (repo, number, head|None) -> status for the handoff metadata


# ---- kill switch -------------------------------------------------------------------------------------------------

def enabled() -> bool:
    for var in ("KANBAN_PR_PROOF", "KANBAN_HANDOFF_PR_PROOF"):
        if os.environ.get(var, "1").strip() == "0":
            return False
    try:
        from hermes_cli.config import load_config
        value = ((load_config() or {}).get("kanban") or {}).get("pr_proof", True)
    except Exception:  # noqa: BLE001 -- an unreadable config never turns the feature into a failure
        return True
    return value is not False and str(value).strip().lower() not in ("0", "false", "off", "no")


# ---- render ------------------------------------------------------------------------------------------------------

def _fence(text: str) -> str:
    """A tilde fence longer than any tilde run inside ``text``."""
    runs = [len(m) for m in re.findall(r"~{3,}", text or "")]
    return "~" * max(3, (max(runs) + 1) if runs else 3)


def _clip(text: str, cap: int = SECTION_CAP) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= cap:
        return text
    # Keep the TAIL: output tails carry the verdict line.
    tail = raw[-cap:].decode("utf-8", errors="ignore")
    return f"[... {len(raw) - cap} bytes cut, tail kept ...]\n{tail}"


def _block(text: str, lang: str = "text") -> str:
    text = _clip(text)
    f = _fence(text)
    return f"{f}{lang}\n{text.rstrip()}\n{f}"


def _inline(line: str) -> str:
    # Markdown artifact, rendered by GitHub; keep worker text from opening raw HTML.
    return line.replace("<", "&lt;").strip()


def _as_text(val) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, list) and all(isinstance(x, str) for x in val):
        return "\n".join(val)
    return json.dumps(val, indent=2, sort_keys=True, default=str)


def _urls(val) -> list:
    return URL_RE.findall(val if isinstance(val, str) else json.dumps(val, default=str))


def build_markdown(*, task_id: str, title: str, run_id, repo: str, number: int, head: str,
                   summary: Optional[str], metadata: Optional[dict], attachments: list,
                   public: bool = False) -> str:
    """``public``: the repo is not private, so only the Verification claims go out: no title, card URL, summary,
    metadata, command output, links or attachment names (worker text carries internal hosts, paths, output)."""
    # Prism ef05c6be8932 (r2): redact each worker-supplied field BEFORE it is assembled with our own URLs; the
    # whole-document pass below stays as a backstop.
    meta = redact_tree(metadata) if isinstance(metadata, dict) else {}
    summary = redact(str(summary or "")) if summary else summary
    title = redact(title) if title else title
    lines = [x.rstrip() for x in str(summary or "").splitlines() if x.strip()]
    out = [f"# Worker proof: `{task_id}`" + (f" {_inline(title)}" if title and not public else ""), ""]
    if not public:
        out.append(f"- Card: {CARD_URL % task_id}" + (f" (run {run_id})" if run_id is not None else ""))
    out.append(f"- PR: {repo}#{number}, head `{head}`. This artifact describes that head only.")
    out.append(f"- Written at handback: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}")

    ver = [x for x in lines if STAGE_RE.match(x) or LINE_KEYS_RE.match(x)]
    if not any(STAGE_RE.match(x) for x in ver) and lines:
        ver.insert(0, lines[0])   # no stage label: the summary's first line is the claim
    for key in COUNT_KEYS:
        if key in meta and meta[key] not in (None, "", {}, []):
            label = key.replace("_", "-") if key in ("revert_fails", "live_evidence") else key
            if not any(x.lower().lstrip().startswith(label + ":") for x in ver):
                val = meta[key]
                ver.append(f"{label}: {val if isinstance(val, (str, int, float)) else json.dumps(val, default=str)}")
    out += ["", "## Verification", ""] + [f"- {_inline(x)}" for x in ver or ["(the handback carries no verification line)"]]
    if public:
        out += ["", "Public repository: only the verification lines are published here; the full evidence is on "
                    "the card."]
        return _capped(redact("\n".join(out) + "\n"))

    cmds = [(k, meta[k]) for k in COMMAND_KEYS if meta.get(k) not in (None, "", {}, [])]
    if cmds:
        out += ["", "## Commands and output"]
        for key, val in cmds:
            out += ["", f"**{key}**", "", _block(_as_text(val))]

    links, seen = [], set()
    for key in LINK_KEYS:
        for url in _urls(meta.get(key)) if key in meta else []:
            if url not in seen:
                seen.add(url)
                links.append(f"- {key}: {url}")
    for att in attachments:
        links.append(f"- card attachment {att.get('id')}: `{_inline(str(att.get('filename')))}`"
                     f" ({att.get('size', 0)} bytes, on {CARD_URL % task_id})")
    if links:
        out += ["", "## Screenshots, attachments and links", ""] + links

    out += ["", "## Handback summary", "", _block(str(summary or "(empty)"))]
    if meta:
        out += ["", "## Handback metadata", "", _block(json.dumps(meta, indent=2, sort_keys=True, default=str), "json")]
    return _capped(redact("\n".join(out) + "\n"))


def _capped(body: str) -> str:
    if len(body.encode("utf-8")) > BODY_CAP:
        body = body.encode("utf-8")[:BODY_CAP].decode("utf-8", errors="ignore") + "\n\n[... cut at the size cap ...]\n"
    return body


def repo_visibility(repo: str, gh: GhFn) -> str:
    """``private`` / ``public`` / ``internal`` from ``GET repos/{repo}``, cached per repo; raises when unreadable."""
    hit = _visibility_cache.get(repo)
    if hit and time.monotonic() - hit[1] < VISIBILITY_TTL_S:
        return hit[0]
    vis = json.loads(gh([f"repos/{repo}"]) or "{}").get("visibility")
    if vis not in ("private", "public", "internal"):
        raise Refused(f"repo visibility unreadable for {repo} (got {str(vis)[:40]!r}); nothing attached")
    _visibility_cache[repo] = (vis, time.monotonic())
    return vis


def redact(text: str) -> str:
    """Prism ef05c6be8932: the artifact is readable by everyone who can read the PR. Mask credentials (the
    agent's own patterns, forced on, URL userinfo and credential query params too) before anything leaves."""
    from agent.redact import redact_sensitive_text

    def _r(t):
        return redact_sensitive_text(t, force=True, redact_url_credentials=True)
    # Prism c14a2ff5e982: a URL anywhere in a text turns off the lowercase assignment rule for all of it, so each
    # line is also redacted on its own; the whole-text pass still catches multi-line shapes.
    return _r("\n".join(_r(line) for line in (text or "").split("\n")))


def redact_tree(value):
    """Leaf-by-leaf redaction of a JSON-compatible structure (keys and nested JSON strings too)."""
    from agent.redact import redact_sensitive_json

    def _walk(v):   # then each string leaf line by line (c14a2ff5e982), keys kept
        if isinstance(v, str):
            return redact(v)
        if isinstance(v, dict):
            return {k: _walk(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [_walk(x) for x in v]
        return v
    return _walk(redact_sensitive_json(value, json_strings=True, force=True, redact_url_credentials=True))


def handback_text(summary: Optional[str], result: Optional[str]) -> str:
    """The handback text to publish: ``summary``; ``result`` only when there is no summary (Prism 31032cc0bb2c:
    a result-only handback still has proof; b62c54581ca4: a worker that wrote a separate summary chose what PR
    readers see, and ``result`` may be board-only)."""
    if summary and str(summary).strip():
        return str(summary)
    return str(result) if result and str(result).strip() else ""


def attachments_from_board(conn, task_id: str) -> list:
    from hermes_cli.kanban_db import list_attachments
    try:
        rows = list_attachments(conn, task_id)
    except Exception:  # noqa: BLE001 -- an old board without the table
        return []
    return [{"id": a.id, "filename": a.filename, "size": a.size} for a in rows]


# ---- write -------------------------------------------------------------------------------------------------------

class Refused(Exception):
    """Fallback writer: a precondition failed; nothing was written (pr_artifact.Refused)."""


class GitHubError(Exception):
    """Fallback writer: gh returned non-zero (pr_artifact.GitHubError)."""


def gh_runner(env: Optional[dict] = None) -> GhFn:
    """``gh api`` with the artifacts API version; the same contract as ``pr_artifact.run_gh`` plus a timeout.

    ``env``: the card profile's gh env (Prism aab80d65f380: write as the card's identity, not the launch login);
    None = ambient. ``--hostname github.com``: a profile env may carry GH_HOST. GH_SHIM_FRESH=1: the fleet gh shim
    caches reads for 30 s, and the head check must see the live head."""
    base = dict(os.environ if env is None else env, GH_SHIM_FRESH="1")

    def _run(args: list, stdin: Optional[str] = None) -> str:
        return _gh(args, stdin, base)
    return _run


def gh_run(args: list, stdin: Optional[str] = None) -> str:
    return _gh(args, stdin, dict(os.environ, GH_SHIM_FRESH="1"))


def _gh(args: list, stdin: Optional[str], env: dict) -> str:
    proc = subprocess.run(["gh", "api", "--hostname", "github.com", "-H", f"X-GitHub-Api-Version: {API_VERSION}",
                           *args], input=stdin, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=_TIMEOUT_S, check=False, env=env)
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise GitHubError(f"gh api {' '.join(args[:3])}: rc={proc.returncode}: {msg[-1] if msg else ''}")
    return proc.stdout


def library_path() -> Optional[Path]:
    """hermes-home ``scripts/pr_artifact.py`` under the fleet root, or None (pool hosts without the home tree)."""
    try:
        from hermes_constants import get_default_hermes_root
        p = get_default_hermes_root() / "scripts" / "pr_artifact.py"
    except Exception:  # noqa: BLE001
        return None
    return p if p.is_file() else None


def _load_library(path: Path):
    spec = importlib.util.spec_from_file_location("_fleet_pr_artifact", str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if not callable(getattr(mod, "attach", None)):
        raise ImportError(f"{path} has no attach()")
    return mod


def _attach_fallback(repo: str, pr: int, head: str, path: Path, name: str, dry_run: bool = False,
                     gh: GhFn = gh_run) -> dict:
    """Port of ``pr_artifact.attach`` for a Markdown file (the only type this module writes)."""
    if not SHA_RE.match(head):
        raise Refused(f"head must be the full 40-hex lowercase sha, got {head!r}")
    body = path.read_text(encoding="utf-8-sig")
    if len(body.encode("utf-8")) > MAX_BYTES:
        raise Refused(f"{path} is over {MAX_BYTES} bytes")
    pull = json.loads(gh([f"repos/{repo}/pulls/{pr}"]))
    if pull.get("state") != "open":
        raise Refused(f"{repo}#{pr} is {pull.get('state')}, not open")
    live = (pull.get("head") or {}).get("sha")
    if live != head:
        raise Refused(f"head moved: {repo}#{pr} head is {live}, --head is {head}")
    out = json.loads(gh(["-X", "PUT", f"repos/{repo}/pulls/{pr}/artifacts/{name}", "--input", "-"],
                        stdin=json.dumps({"type": "generic", "body": body, "commit_oid": head})))
    if out.get("commit_oid") != head:
        raise GitHubError(f"GitHub stored commit_oid {out.get('commit_oid')}, expected {head}")
    return {"number": out.get("number"), "commit_oid": head,
            "url": f"https://github.com/{repo}/pull/{pr}/artifacts/{out.get('number')}"}


def attach(repo: str, number: int, head: str, markdown: str, *, gh: GhFn = gh_run) -> str:
    """Attach ``markdown`` as ``worker-proof`` pinned to ``head``. -> status; never raises."""
    writer, which = _attach_fallback, "fallback"
    lib = library_path()
    if lib is not None:
        try:
            writer, which = _load_library(lib).attach, "library"
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- a broken library falls back, it never blocks
            _log.warning("pr proof: %s unusable, using the in-repo writer: %s", lib, exc)
    tmpdir = tempfile.mkdtemp(prefix="worker-proof-")
    path = Path(tmpdir) / f"{NAME}.md"
    try:
        path.write_text(markdown, encoding="utf-8")
        res = writer(repo, number, head, path, name=NAME, dry_run=False, gh=gh)
        return f"attached {NAME} #{res.get('number')} at {head[:12]} ({which}) {res.get('url', '')}".rstrip()
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- the proof never blocks a handback
        kind = "refused" if type(exc).__name__ == "Refused" else "error"
        return f"{kind}: {str(exc)[:200]} ({which})"
    finally:
        try:
            path.unlink()
        except OSError:
            pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


def applier(*, task_id: str, title: str = "", run_id=None, summary: Optional[str] = None,
            metadata: Optional[dict] = None, attachments: Optional[list] = None,
            gh: Optional[GhFn] = None, identity: Optional[Callable[[], tuple]] = None) -> Optional[ProofFn]:
    """``(repo, number, head) -> status`` for ``kanban_pr_freshness.check``, or None when off or under pytest
    without an injected ``gh`` (never a live GitHub write from the test suite).

    ``identity``: lazy ``() -> (resolved, env)`` for the card's profile (``kanban_db._assignee_gh_env``). Unresolved
    = nothing is written; ``env`` None = ambient. ``head`` None (merge-hold flip, where the gate read no head) =
    read the live head and pin to it."""
    if not enabled():
        return None
    if gh is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    done: dict = {}   # gh None: bound lazily to the card identity on first use
    bound: list = []

    def _gh_fn() -> GhFn:
        if gh is not None:
            return gh
        if not bound:
            resolved, env = identity() if identity is not None else (True, None)
            if not resolved:
                raise Refused(f"card gh identity unresolved ({str(env)[:120]}); not written as another login")
            bound.append(gh_runner(env if isinstance(env, dict) else None))
        return bound[0]

    def _apply(repo: str, number: int, head: Optional[str] = None) -> str:
        if not head:
            try:
                head = str(((json.loads(_gh_fn()([f"repos/{repo}/pulls/{number}"])).get("head") or {})
                            .get("sha")) or "")
            except Exception as exc:  # noqa: BLE001
                status = "refused" if isinstance(exc, Refused) else "error"
                status = f"{status}: live head read failed: {str(exc)[:160]}"
                _log.warning("pr proof: %s#%s %s (handback continues)", repo, number, status)
                return status
        key = (repo, int(number), head)
        if key in done:
            return f"skipped: already tried at this head this handback ({done[key]})"
        try:
            try:
                vis = repo_visibility(repo, _gh_fn())
            except Refused:
                raise
            except Exception as exc:  # noqa: BLE001 -- fail closed: no visibility, no artifact
                raise Refused(f"repo visibility unreadable for {repo}: {str(exc)[:120]}; nothing attached")
            md = build_markdown(task_id=task_id, title=title, run_id=run_id, repo=repo, number=number, head=head,
                                summary=summary, metadata=metadata, attachments=list(attachments or []),
                                public=vis != "private")
            status = attach(repo, number, head, md, gh=_gh_fn())
            if vis != "private" and status.startswith("attached"):
                status += f" [verification lines only: {vis} repo]"
        except Exception as exc:  # noqa: BLE001
            status = "%s: %s" % ("refused" if isinstance(exc, Refused) else "error", str(exc)[:200])
        done[key] = status.split(" ", 1)[0].rstrip(":")
        if not status.startswith("attached"):
            _log.warning("pr proof: %s#%s %s (handback continues)", repo, number, status)
        return status
    return _apply


def applier_for_task(conn, task_id: str, summary: Optional[str], metadata: Optional[dict],
                     run_id=None, result: Optional[str] = None, identity=None) -> Optional[ProofFn]:
    """The handback's applier from the board row; None (logged) on any failure."""
    if not enabled() or _dry.active():
        return None
    try:
        from hermes_cli.kanban_db import get_task
        task = get_task(conn, task_id)
        return applier(task_id=task_id, title=str(getattr(task, "title", "") or ""), run_id=run_id,
                       summary=handback_text(summary, result), metadata=metadata,
                       attachments=attachments_from_board(conn, task_id), identity=identity)
    except Exception as exc:  # noqa: BLE001
        _log.warning("pr proof: %s card read failed (handback continues): %s", task_id, exc)
        return None
