#!/usr/bin/env python3
"""
Checker for Windows cross-platform footguns: line patterns, plus the syntax tree for file-opening calls.

Flags common patterns that break silently on Windows. Run before PRs —
cheap, fast, catches regressions in a codebase that runs on three OSes.

Usage:
    # Scan staged changes (default when run from a git checkout)
    python scripts/check-windows-footguns.py

    # Scan the full tree (full-repo audit)
    python scripts/check-windows-footguns.py --all

    # Scan a specific file or directory
    python scripts/check-windows-footguns.py path/to/file.py path/to/dir/

    # Scan only modified files vs. main
    python scripts/check-windows-footguns.py --diff main

Exit status:
    0 — no Windows footguns found (or all matches suppressed)
    1 — at least one unsuppressed match

Encoding policy: READS pass encoding='utf-8-sig' (Windows tooling —
PowerShell Set-Content/Out-File, some editors — BOM-prefixes files it
touches; utf-8-sig reads BOM'd and BOM-less files alike). WRITES pass
encoding='utf-8' (never emit a BOM ourselves).

Suppress an intentional use (e.g. tests or platform-gated code) with:
    os.kill(pid, 0)  # windows-footgun: ok — only called on POSIX
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import textwrap
import warnings
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(REPO_ROOT))
from hermes_agent.compat.paths import current_path, original_path

SUPPRESS_MARKER = re.compile(r"#\s*windows-footgun\s*:\s*ok\b", re.IGNORECASE)

# Line-level guard hints. If a line contains any of these tokens, we assume
# the programmer wrote the line in full awareness of the Windows pitfall —
# e.g. `if hasattr(os, 'setsid'): ... os.setsid()`, or the classic
# `getattr(signal, 'SIGKILL', signal.SIGTERM)`, or `shutil.which("wmic")`.
# False negatives are fine here — the inline `# windows-footgun: ok` marker
# is still the authoritative suppression. This is just to reduce the noise
# floor on obviously-guarded lines so the signal-to-noise stays useful.
GUARD_HINTS = (
    "hasattr(os,",
    "hasattr(signal,",
    "getattr(os,",
    "getattr(signal,",
    "shutil.which(",
    "if platform.system() != \"Windows\"",
    "if platform.system() != 'Windows'",
    "if sys.platform == \"win32\"",
    "if sys.platform != \"win32\"",
    "if sys.platform == 'win32'",
    "if sys.platform != 'win32'",
    "IS_WINDOWS",
    "is_windows",
)

# Dirs we never scan.
EXCLUDED_DIRS = {
    ".git",
    "node_modules",
    "venv",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "site-packages",
    "apps/docs/out",  # docs app's Next static export (local build output)
    "optional-skills",  # external skills
    # Byte copy of NousResearch/hermes-official-plugins google/ (pin in its VENDORED_FROM, t_22ae106a):
    # fixes land upstream and are re-vendored with scripts/vendor-google-plugin.sh.
    "_google_official",
}

# File globs we never scan (beyond the dirs above).
EXCLUDED_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".so",
    ".dll",
    ".exe",
    ".png",
    ".jpg",
    ".gif",
    ".ico",
    ".svg",
    ".mp4",
    ".mp3",
    ".wav",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".whl",
    ".lock",
    ".min.js",
    ".min.css",
}

# Files we never scan (self-referential — this script mentions the
# patterns it detects — and the CONTRIBUTING docs that list them).
EXCLUDED_FILES = {
    "scripts/check-windows-footguns.py",
    "CONTRIBUTING.md",
    # Byte copies of hermes-home scripts/lib, sha256-pinned by hermes_cli/fleet_placement/VENDORED.json
    # (t_29403e19): an edit here breaks the pin, so encoding fixes land at the source and are re-vendored.
    # Every write in them is json.dumps (ASCII), so the platform default encoding cannot garble a byte.
    "hermes_cli/fleet_placement/admission.py",
    "hermes_cli/fleet_placement/admission_demand.py",
    "hermes_cli/fleet_placement/alloc_client.py",
    "hermes_cli/fleet_placement/placement.py",
    "hermes_cli/fleet_placement/roles_runtime.py",
    "hermes_cli/fleet_placement/work_estimate.py",
}


@dataclass(frozen=True)
class FileCall:
    """One ``open()`` / ``os.fdopen()`` / ``x.open()`` / ``x.read_text()`` / ``x.write_text()`` call."""

    name: str  # "open" is the builtin; a method call is ".open"
    first_line: int
    last_line: int
    # Every mode the call can take; None is one that cannot be read from the call.
    modes: tuple[str | None, ...]
    encoding: str | None  # the literal, if it is one
    may_set_encoding: bool
    names_pseudo_file: bool
    # The call itself, and before it the string literal that holds it, if one does.
    nodes: tuple[ast.AST, ...]

    def is_text_without_encoding(self) -> bool:
        return not self.may_set_encoding and any(mode is None or "b" not in mode for mode in self.modes)

    def is_utf8_read(self) -> bool:
        return (
            _UTF8.fullmatch(self.encoding or "") is not None
            # Kernel pseudo-files: Linux generates them, no Windows tool can BOM them.
            and not self.names_pseudo_file
            and all(mode is not None and not _WRITE_MODE.search(mode) for mode in self.modes)
        )

    def is_bom_write(self) -> bool:
        return _UTF8_SIG.fullmatch(self.encoding or "") is not None and any(
            mode is not None and _WRITE_MODE.search(mode) for mode in self.modes
        )


_UTF8 = re.compile(r"utf[-_]?8", re.IGNORECASE)
_UTF8_SIG = re.compile(r"utf[-_]?8[-_]sig", re.IGNORECASE)
_WRITE_MODE = re.compile(r"[wax+]")


@dataclass
class Footgun:
    """A Windows cross-platform footgun pattern."""

    name: str
    pattern: re.Pattern
    message: str
    fix: str
    # If set, matches in files/paths containing any of these substrings are
    # silently ignored (e.g. tests that legitimately exercise the footgun
    # behind a platform guard). Prefer `# windows-footgun: ok` inline
    # suppression over this list; only use path_allowlist for whole files
    # that are inherently tests of the footgun itself.
    path_allowlist: tuple[str, ...] = ()
    # Optional post-match predicate. Takes the re.Match and returns True
    # if the match is a REAL footgun (not a false positive). Use this when
    # the regex can't fully distinguish (e.g. open() where mode may contain
    # "b" for binary, or the line may have `encoding=` elsewhere).
    post_filter: Callable[..., Any] | None = None
    # Literal substrings of which at least one must appear for `pattern` to match.
    needles: tuple[str, ...] = ()
    needles_lower: bool = False
    # The rule is about a file-opening call's own mode or encoding: it judges the calls in the file's
    # syntax tree. `pattern` and `post_filter` serve it only in a file that does not parse.
    call_filter: Callable[[FileCall], bool] | None = None


FOOTGUNS: list[Footgun] = [
    Footgun(
        name="open() without encoding= on text mode",
        call_filter=lambda call: call.name == "open" and call.is_text_without_encoding(),
        # Match builtins.open() specifically — NOT os.open(), .open()
        # method calls (Path.open, tarfile.open, zf.open, webbrowser.open,
        # Image.open, wave.open, etc), or `async def open()` method
        # definitions.  The pattern requires a start-of-identifier boundary
        # before `open(` so `os.open`, `.open`, `def open` are all skipped.
        # Note: Path.open() is ALSO affected by the encoding default, but
        # rather than flagging all `.open(` (huge noise), we require an
        # explicit builtins-style open() call.  Path.open() is rare in the
        # codebase compared to open() and can be audited separately.
        pattern=re.compile(
            r"""(?:^|[\s\(,;=])(?<![.\w])open\s*\(\s*[^,)]+\s*(?:,\s*['"](?P<mode>[^'"]*)['"])?"""
        ),
        message=(
            "open() without an explicit encoding= uses the platform default "
            "(UTF-8 on POSIX, cp1252/mbcs on Windows) — files round-tripped "
            "between hosts get mojibake. Always pass encoding= explicitly: "
            "'utf-8-sig' for reads (tolerates a BOM), 'utf-8' for writes "
            "(never emit one), or open(path, 'rb')/'wb' for binary."
        ),
        fix=(
            "reads: open(path, 'r', encoding='utf-8-sig')  writes: "
            "open(path, 'w', encoding='utf-8')"
        ),
        # Filter: only flag if mode is missing-or-text AND the line doesn't
        # already pass encoding=. Skip binary mode (contains "b").
        post_filter=lambda m, line: (
            "b" not in (m.group("mode") or "")
            and "encoding=" not in line
            and "encoding =" not in line
            # Skip `def open(` and `async def open(` (method definitions)
            and not line.lstrip().startswith("def ")
            and not line.lstrip().startswith("async def ")
            # Skip open(path, **kwargs) patterns — encoding may be in the dict.
            # Too expensive to trace; require the author to set encoding in
            # the dict and trust them (or they can add a # windows-footgun: ok).
            and "**" not in line
        ),
    ),
    Footgun(
        name="os.fdopen() without encoding= on text mode",
        call_filter=lambda call: call.name == "fdopen" and call.is_text_without_encoding(),
        # ruff PLW1514 covers builtins.open/Path.read_text/write_text/
        # Path.open but NOT os.fdopen — a bare text-mode fdopen still
        # decodes/encodes with the locale default (cp1252 on Windows).
        # This is the exact hole the July 2026 encoding sweep kept
        # re-fixing by hand (PRs #56033/#56940/#65565), so gate it here.
        pattern=re.compile(
            r"""(?:os\s*\.\s*)?\bfdopen\s*\(\s*[^,)]+\s*(?:,\s*['"](?P<mode>[^'"]*)['"])?"""
        ),
        message=(
            "os.fdopen() without an explicit encoding= uses the platform "
            "default (cp1252/mbcs on Windows) in text mode — the same "
            "mojibake class as bare open(). ruff PLW1514 does not cover "
            "fdopen, so this checker is the only gate."
        ),
        fix=(
            "reads: os.fdopen(fd, 'r', encoding='utf-8-sig')  writes: "
            "os.fdopen(fd, 'w', encoding='utf-8')  binary: mode 'rb'/'wb'"
        ),
        post_filter=lambda m, line: (
            "b" not in (m.group("mode") or "")
            and "encoding=" not in line
            and "encoding =" not in line
            and "**" not in line
        ),
    ),
    Footgun(
        name="os.kill(pid, 0)",
        pattern=re.compile(r"\bos\.kill\s*\(\s*[^,]+,\s*0\s*\)"),
        message=(
            "os.kill(pid, 0) is NOT a no-op on Windows — it sends "
            "CTRL_C_EVENT to the target's console process group, "
            "hard-killing the target and potentially unrelated siblings. "
            "See bpo-14484."
        ),
        fix=(
            "Use psutil.pid_exists(pid) (psutil is a core dependency). "
            "Or gateway.status._pid_exists(pid) for the hermes wrapper "
            "with a stdlib fallback."
        ),
    ),
    Footgun(
        name="bare os.setsid",
        pattern=re.compile(r"(?<!hasattr\()\bos\.setsid\b"),
        message=(
            "os.setsid does not exist on Windows and raises "
            "AttributeError. Subprocesses that need detachment on "
            "Windows use creationflags instead."
        ),
        fix=(
            "if platform.system() != 'Windows':\n"
            "    kwargs['preexec_fn'] = os.setsid\n"
            "else:\n"
            "    kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP"
        ),
    ),
    Footgun(
        name="bare os.killpg",
        pattern=re.compile(r"\bos\.killpg\b"),
        message="os.killpg does not exist on Windows.",
        fix=(
            "Use psutil for cross-platform process-tree kill:\n"
            "  p = psutil.Process(pid)\n"
            "  for c in p.children(recursive=True): c.kill()\n"
            "  p.kill()"
        ),
    ),
    Footgun(
        name="bare os.getuid / os.geteuid / os.getgid",
        pattern=re.compile(r"\bos\.(?:getuid|geteuid|getgid|getegid)\b"),
        message=(
            "os.getuid / os.geteuid / os.getgid do not exist on Windows "
            "and raise AttributeError at import time if referenced."
        ),
        fix=(
            "Use getpass.getuser() for the username, or gate with "
            "hasattr(os, 'getuid')."
        ),
    ),
    Footgun(
        name="bare os.fork",
        pattern=re.compile(r"(?<!hasattr\()\bos\.fork\s*\("),
        message="os.fork does not exist on Windows.",
        fix=(
            "Use subprocess.Popen for daemonization, or guard with "
            "hasattr(os, 'fork') and a Windows fallback path."
        ),
    ),
    Footgun(
        name="bare signal.SIGKILL",
        pattern=re.compile(r"\bsignal\.SIGKILL\b"),
        message=(
            "signal.SIGKILL does not exist on Windows and raises "
            "AttributeError at import time."
        ),
        fix="Use getattr(signal, 'SIGKILL', signal.SIGTERM).",
    ),
    Footgun(
        name="bare signal.SIGHUP / SIGUSR1 / SIGUSR2 / SIGALRM / SIGCHLD / SIGPIPE / SIGQUIT",
        pattern=re.compile(
            r"\bsignal\.(?:SIGHUP|SIGUSR1|SIGUSR2|SIGALRM|SIGCHLD|SIGPIPE|SIGQUIT)\b"
        ),
        message=(
            "These POSIX signals don't exist on Windows; referencing "
            "them raises AttributeError at import time."
        ),
        fix=(
            "Use getattr(signal, 'SIGXXX', None) and check for None "
            "before using, or gate the whole block behind a platform check."
        ),
    ),
    Footgun(
        name="subprocess shebang script invocation",
        pattern=re.compile(
            r"subprocess\.(?:run|Popen|call|check_output|check_call)\s*\(\s*\[\s*['\"]\./"
        ),
        message=(
            "Running a script via './scriptname' doesn't work on Windows — "
            "shebang lines aren't honored. CreateProcessW can't execute "
            "bash/python scripts without an explicit interpreter."
        ),
        fix="Use [sys.executable, 'scriptname.py', ...] explicitly.",
    ),
    Footgun(
        name="wmic invocation without shutil.which guard",
        # Match wmic appearing as a subprocess argument — NOT the
        # shutil.which("wmic") guard pattern itself. Looks for wmic in a
        # list or as first arg of subprocess.run/Popen.
        pattern=re.compile(
            r"""(?:subprocess\.\w+\s*\(\s*\[\s*['"]wmic['"]|['"]wmic\.exe['"])"""
        ),
        message=(
            "wmic was removed in Windows 10 21H1 and later. Always "
            "gate with shutil.which('wmic') and fall back to "
            "PowerShell (Get-CimInstance Win32_Process)."
        ),
        fix=(
            "if shutil.which('wmic'):\n"
            "    ... wmic path ...\n"
            "else:\n"
            "    subprocess.run(['powershell', '-NoProfile', '-Command',\n"
            "                    'Get-CimInstance Win32_Process | ...'])"
        ),
    ),
    Footgun(
        name="hardcoded ~/Desktop (OneDrive trap)",
        pattern=re.compile(
            r"""['"](?:~|~/|[A-Z]:[/\\]Users[/\\][^/\\'"]+[/\\])Desktop\b"""
        ),
        message=(
            "When OneDrive Backup is enabled on Windows, the real Desktop "
            "is at %USERPROFILE%\\OneDrive\\Desktop, not %USERPROFILE%\\"
            "Desktop (which exists as an empty husk)."
        ),
        fix=(
            "On Windows, resolve via ctypes + SHGetKnownFolderPath, or "
            "read the Shell Folders registry key, or run PowerShell "
            "[Environment]::GetFolderPath('Desktop')."
        ),
    ),
    Footgun(
        name="asyncio add_signal_handler without try/except",
        pattern=re.compile(r"\.add_signal_handler\s*\("),
        message=(
            "loop.add_signal_handler raises NotImplementedError on "
            "Windows — always wrap in try/except or gate with a "
            "platform check."
        ),
        fix=(
            "try:\n"
            "    loop.add_signal_handler(sig, handler, sig)\n"
            "except NotImplementedError:\n"
            "    pass  # Windows asyncio doesn't support signal handlers"
        ),
    ),
    Footgun(
        name="subprocess text=True without explicit encoding=",
        # Match ``text=True`` (or ``text = True``) anywhere on a line. We
        # rely on the post_filter to (a) skip lines that already pass
        # ``encoding=`` on the same line, and (b) skip false positives like
        # ``def text(self, ...)`` or string literals. ``text=True`` is
        # overwhelmingly a subprocess kwarg, so a bare match + filter has a
        # high signal-to-noise ratio. This line pass only sees calls whose
        # ``subprocess.X(`` and ``text=True`` share a physical line; calls
        # split across lines are covered by the AST pass in scan_file()
        # (``_multiline_subprocess_text_true``), reported under this rule.
        pattern=re.compile(r"\btext\s*=\s*True\b"),
        message=(
            "subprocess text=True without explicit encoding= decodes "
            "child output with locale.getpreferredencoding() — cp936 "
            "(GBK) on Chinese Windows, cp1252 on Western Windows — "
            "which crashes _readerthread with UnicodeDecodeError on "
            "non-default-codepage bytes. Always pass encoding='utf-8' "
            "(and errors='replace' for Windows-native CLIs that emit "
            "non-UTF-8). See issues #47939, #53428, #57238."
        ),
        fix=(
            "subprocess.run(..., text=True, encoding='utf-8', "
            "errors='replace')\n"
            "Both params are required: encoding alone still crashes on "
            "non-UTF-8 bytes from Windows-native CLIs (tasklist, "
            "schtasks)."
        ),
        post_filter=lambda m, line: (
            # Skip if the same line already specifies encoding=.
            "encoding=" not in line
            and "encoding =" not in line
            # Skip method definitions named ``text`` (def text(self, ...)).
            and not line.lstrip().startswith("def ")
            and not line.lstrip().startswith("async def ")
            # Skip ``text=True`` inside string literals (heuristic: the
            # substring appears between matching quotes that aren't part
            # of an f-string expression). This is imperfect but catches
            # the common case of docstrings mentioning text=True.
            and not _looks_like_string_literal(line, m)
            # Skip lines that are obviously not subprocess calls — e.g.
            # DataFrame.rename(text=True) or similar. We can't know for
            # sure without parsing, so we accept some false negatives by
            # only flagging when ``subprocess`` or a known subprocess-
            # shaped call (run/Popen/call/check_output/check_call/
            # check_output) appears on the same line. This keeps the
            # rule focused on the actual footgun.
            and _is_likely_subprocess_call(line)
        ),
    ),
    Footgun(
        name="bare Path.read_text()/write_text() without encoding=",
        call_filter=lambda call: call.name in {"read_text", "write_text"} and call.is_text_without_encoding(),
        # Match ``.read_text(`` / ``.write_text(`` when the same line does
        # not pass ``encoding=`` (only in a file that does not parse).
        pattern=re.compile(r"\.(read_text|write_text)\s*\("),
        message=(
            "Path.read_text()/write_text() without encoding= uses "
            "locale.getpreferredencoding() — cp936/cp1252 on Windows — "
            "so UTF-8 content (config JSON, session state, skills) "
            "crashes with UnicodeDecodeError or writes mojibake. "
            "See issue #37423 and the #71014 / read_text campaign."
        ),
        fix='path.read_text(encoding="utf-8-sig") / path.write_text(data, encoding="utf-8")',
        post_filter=lambda m, line: (
            "encoding=" not in line
            and "encoding =" not in line
            and not _looks_like_string_literal(line, m)
            # Skip calls that continue onto the next line — if the call's
            # own closing paren isn't on this line, encoding= may follow
            # on a later line. Balance parens from the call opener instead
            # of requiring the line to END with ``)`` so chained forms like
            # ``read_text()[:4000]`` / ``read_text().splitlines()`` are
            # still caught.
            and _call_closes_on_line(line, m.end())
        ),
    ),
    Footgun(
        name="read with encoding='utf-8' (BOM-intolerant — use 'utf-8-sig')",
        call_filter=FileCall.is_utf8_read,
        # Fires when a READ-shaped call passes plain utf-8. Windows tooling
        # (PowerShell Set-Content/Out-File, some editors) BOM-prefixes files
        # it touches; a plain-utf-8 read then hands '\ufeff{...' to
        # json.load, which dies with "Expecting value". utf-8-sig reads
        # BOM'd and BOM-less files identically, so it is strictly safer on
        # the read side. Live case: PR #3 — Set-Content BOM'd
        # install-stamp.json and read_build_info demoted the tree to
        # `unknown`. The quote pattern stops at the closing quote, so
        # 'utf-8-sig' itself never matches.
        pattern=re.compile(
            r"""encoding\s*=\s*['"]utf[-_]?8['"]""", re.IGNORECASE
        ),
        message=(
            "Reading with encoding='utf-8' breaks on BOM-prefixed files — "
            "Windows tooling (PowerShell Set-Content/Out-File, some "
            "editors) BOMs files it touches, and json.load on the result "
            "fails with 'Expecting value'. encoding='utf-8-sig' reads "
            "BOM'd and BOM-less files alike. Policy: reads utf-8-sig, "
            "writes utf-8."
        ),
        fix=(
            "path.read_text(encoding='utf-8-sig') / "
            "open(path, 'r', encoding='utf-8-sig')"
        ),
        # Literal /proc/ and /sys/ paths are kernel pseudo-files: Linux
        # generates them, no Windows tool can BOM them, and they do not
        # exist on Windows at all, so plain utf-8 is the honest encoding.
        post_filter=lambda m, line: _is_read_shaped(line) and not _KERNEL_PSEUDO_FILE.search(line),
    ),
    Footgun(
        name="write with encoding='utf-8-sig' (emits a BOM)",
        call_filter=FileCall.is_bom_write,
        # The inverse direction: utf-8-sig on a WRITE emits the BOM — the
        # exact bytes the read-side rule exists to tolerate. Never produce
        # them ourselves.
        pattern=re.compile(
            r"""encoding\s*=\s*['"]utf[-_]?8[-_]sig['"]""", re.IGNORECASE
        ),
        message=(
            "Writing with encoding='utf-8-sig' EMITS a UTF-8 BOM — the "
            "exact bytes that break plain-utf-8 readers and non-Python "
            "tooling. Policy: reads utf-8-sig, writes utf-8 (never emit "
            "a BOM)."
        ),
        fix=(
            "path.write_text(data, encoding='utf-8') / "
            "open(path, 'w', encoding='utf-8')"
        ),
        post_filter=lambda m, line: _is_write_shaped(line),
    ),
    Footgun(
        name="module-level import of a POSIX-only stdlib module",
        # Only unindented imports: a top-level `import fcntl` fails at import time on Windows and takes
        # every importer down with it (bots.desktop.lease took computer_use down on native
        # Windows). Indented imports inside a function or a try/except ImportError are the fix shape.
        pattern=re.compile(
            r"^(?:import\s+(?:fcntl|pwd|grp|termios|resource|pty|tty)\b"
            r"|from\s+(?:fcntl|pwd|grp|termios|resource|pty|tty)\s+import\b)"
        ),
        message=(
            "fcntl/pwd/grp/termios/resource/pty/tty do not exist on Windows; a module-level import "
            "raises ModuleNotFoundError and breaks every module that imports this one."
        ),
        fix=(
            "Import lazily inside the function that needs it, or\n"
            "try:\n"
            "    import fcntl\n"
            "except ImportError:\n"
            "    fcntl = None  # and take the Windows path when None"
        ),
    ),
]


def should_scan_file(path: Path) -> bool:
    """Return True if this file is in scope for the checker."""
    # Skip the excluded dirs
    parts = set(path.parts)
    if parts & EXCLUDED_DIRS:
        return False
    # Skip excluded suffixes
    for suffix in EXCLUDED_SUFFIXES:
        if str(path).endswith(suffix):
            return False
    # Skip self and docs that intentionally mention the patterns
    rel = path.relative_to(REPO_ROOT).as_posix()
    if original_path(rel) in EXCLUDED_FILES:
        return False
    # Only scan text files (rough heuristic — .py, .md, .sh, .ps1, .yaml, etc.)
    if path.suffix in {".py", ".pyw", ".pyi"}:
        return True
    # Other file types are read but only Python-specific patterns would match;
    # that's fine and cheap to skip.
    return False


def iter_files(paths: Iterable[Path]) -> Iterable[Path]:
    for p in paths:
        if p.is_file():
            if should_scan_file(p):
                yield p
        elif p.is_dir():
            for root, dirs, files in os.walk(p):
                # prune excluded dirs in-place for speed
                dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
                for fname in files:
                    fpath = Path(root) / fname
                    if should_scan_file(fpath):
                        yield fpath


def _strip_code(line: str) -> str:
    """Return just the code portion of a line — strip trailing comments and
    skip lines that are entirely inside a string literal or comment.

    Heuristic only (we don't parse Python); good enough to avoid flagging
    our own `# ``os.kill(pid, 0)`` is NOT a no-op` docstring-style comments.
    """
    stripped = line.lstrip()
    # Line starts with # — entirely a comment.
    if stripped.startswith("#"):
        return ""
    if "#" not in line:
        return line
    # Remove trailing "# ..." inline comment. Naive — doesn't handle `#`
    # inside strings — but on balance reduces noise far more than it adds.
    hash_idx = _find_unquoted_hash(line)
    if hash_idx is not None:
        return line[:hash_idx]
    return line


def _find_unquoted_hash(line: str) -> int | None:
    """Index of the first `#` not inside a single/double/triple-quoted string.

    Simple state machine — good enough for the 99% case of "code, then
    optional trailing comment."
    """
    i = 0
    n = len(line)
    in_s = False  # single-quote string
    in_d = False  # double-quote string
    while i < n:
        c = line[i]
        if c == "\\" and (in_s or in_d) and i + 1 < n:
            i += 2
            continue
        if not in_d and c == "'":
            in_s = not in_s
        elif not in_s and c == '"':
            in_d = not in_d
        elif c == "#" and not in_s and not in_d:
            return i
        i += 1
    return None


# Subprocess method names that accept ``text=`` and are affected by the
# encoding-default footgun. Used by ``_is_likely_subprocess_call`` below to
# keep the ``text=True`` rule focused on subprocess calls (and avoid flagging
# unrelated APIs that happen to accept a ``text`` kwarg).
_SUBPROCESS_METHODS = (
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.call",
    "subprocess.check_output",
    "subprocess.check_call",
    "_sp.run",            # common alias
    "_sp.Popen",
    "_sp.check_output",
    "_sp.check_call",
    "_sp.call",
    ".run(",              # bare .run( — usually subprocess.run
    ".Popen(",
    ".check_output(",
    ".check_call(",
    ".call(",
)


def _is_likely_subprocess_call(line: str) -> bool:
    """Heuristic: does this line look like a subprocess invocation?

    The ``text=True`` footgun rule only fires when the matched line also
    contains a subprocess-shaped call site. This avoids false positives on
    unrelated APIs that accept a ``text`` kwarg (e.g. DataFrame.rename,
    custom library calls). Multi-line calls where the ``subprocess.X(``
    prefix is on a previous line are invisible here; scan_file() covers
    them with the AST pass in ``_multiline_subprocess_text_true``.
    """
    return any(token in line for token in _SUBPROCESS_METHODS)


def _call_closes_on_line(line: str, open_paren_end: int) -> bool:
    """True when the call whose ``(`` sits at ``open_paren_end - 1`` closes
    on this same line (paren-balance walk). Multi-line calls return False —
    the missing ``encoding=`` may sit on a continuation line, so the caller
    should skip them rather than false-positive."""
    depth = 1
    for ch in line[open_paren_end:]:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return True
    return False


def _looks_like_string_literal(line: str, match: re.Match) -> bool:
    """Heuristic: is the ``text=True`` match inside a string literal?

    Catches the common case of docstrings/comments that mention ``text=True``
    as prose. Walks the line tracking single/double quote state and returns
    True if the match start index falls inside a quoted region.
    """
    start = match.start()
    in_s = False
    in_d = False
    i = 0
    while i < start and i < len(line):
        c = line[i]
        if c == "\\" and (in_s or in_d) and i + 1 < len(line):
            i += 2
            continue
        if not in_d and c == "'":
            in_s = not in_s
        elif not in_s and c == '"':
            in_d = not in_d
        i += 1
    return in_s or in_d


_SUBPROCESS_TEXT_RULE = "subprocess text=True without explicit encoding="
_SUBPROCESS_CALL_ATTRS = frozenset({"run", "Popen", "call", "check_output", "check_call"})


def _parse(source: str) -> ast.Module | Exception:
    """The file's syntax tree, or the error that kept it from being read."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # SyntaxWarning noise from escapes
            return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        return exc


# Position of the mode and of the encoding among the positional arguments, and the mode when none is given.
# An omitted mode on a method `.open()` stays unknown unless the receiver is spelled as a Path: it may be anything.
_FILE_CALLS: dict[str, tuple[int | None, int, str | None]] = {
    "open": (1, 3, "r"),
    "fdopen": (1, 3, "r"),
    ".open": (0, 2, None),
    "read_text": (None, 0, "r"),
    "write_text": (None, 1, "w"),
}
# In source text a name can follow an escape: the `n` of `"pass\nopen(p)"` is no part of it.
_NAME_START = r"(?:\b|\\(?:[abfnrtv]|x\w{2}|u\w{4}|U\w{8}|[0-7]{1,3}))"
_FILE_CALL_HINT = re.compile(_NAME_START + r"(?:open|fdopen|read_text|write_text)\s*\(")
# Prose writes "failed open (no holders)" and "the open() call"; code has the bracket on the name and an argument.
# "Path.read_text() needs encoding=" is prose too: a real call is on an instance.
_EMBEDDED_CALL = re.compile(r"(?:\.|(?<!\w))(?:open|fdopen)\((?!\s*\))|(?<!\bPath)\.(?:read_text|write_text)\(")
# The Python (or nested shell) text of `-c '...'`, `-c "..."` and `<<'EOF' ... EOF` in a shell command.
_SHELL_PAYLOAD = re.compile(
    r"""\s-\w*c\s+(?:'(?P<single>[^']*)'|"(?P<double>(?:\\.|[^"\\])*)")"""
    r"""|<<-?\s*(?P<q>['"]?)(?P<tag>\w+)(?P=q)[^\n]*\n(?P<heredoc>.*?)\n[ \t]*(?P=tag)[ \t]*(?=\n|$)""",
    re.DOTALL,
)
_MODE_LITERAL = re.compile(r"[rwaxbtU+]{1,4}")
_PATH_CLASSES = {"Path", "PosixPath", "WindowsPath"}
_PATH_METHODS = {
    "absolute", "cwd", "expanduser", "home", "joinpath", "relative_to", "resolve", "with_name", "with_stem", "with_suffix",
}


def _file_calls(nodes: list[ast.AST]) -> list[FileCall]:
    """In the order they are written."""
    calls = [node for node in nodes if isinstance(node, ast.Call)]
    calls.sort(key=lambda node: (node.func.end_lineno or 0, node.func.end_col_offset or 0))
    return [call for node in calls if (call := _file_call(node))]


def _file_call(node: ast.Call) -> FileCall | None:
    func = node.func
    if isinstance(func, ast.Name) and func.id in {"open", "fdopen"}:
        name = func.id
    elif isinstance(func, ast.Attribute) and func.attr in {"open", "fdopen", "read_text", "write_text"}:
        name = ".open" if func.attr == "open" else func.attr
    else:
        return None
    mode_at, encoding_at, default_mode = _FILE_CALLS[name]
    if isinstance(func, ast.Attribute) and name != "fdopen":
        opened = func.value
        if name == ".open" and _is_path(opened):
            default_mode = "r"
    else:
        opened = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "file"), None)
    # Behind *args or **kwargs anything can be passed.
    splat = any(isinstance(arg, ast.Starred) for arg in node.args) or any(k.arg is None for k in node.keywords)
    mode = None if mode_at is None else _argument(node, "mode", mode_at)
    encoding = _argument(node, "encoding", encoding_at)
    return FileCall(
        name=name,
        # A chained call is where its own name is, not where the chain starts.
        first_line=func.end_lineno or node.lineno,
        last_line=node.end_lineno or node.lineno,
        modes=(None if splat and mode_at is not None else default_mode,) if mode is None else _modes(mode),
        encoding=_literal(encoding),
        may_set_encoding=encoding is not None or splat,
        names_pseudo_file=opened is not None
        and any((_literal(n) or "").startswith(("/proc/", "/sys/")) for n in ast.walk(opened)),
        nodes=(node,),
    )


def _is_path(node: ast.expr) -> bool:
    """Is this expression spelled as a ``pathlib.Path``: ``Path(a)``, ``Path.home() / "x"``, ``Path(a).parent``?"""
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, ast.Div) and _is_path(node.left)
    if isinstance(node, ast.Attribute):
        return node.attr == "parent" and _is_path(node.value)
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in _PATH_METHODS:
        return _names_path_class(func.value) or _is_path(func.value)
    return _names_path_class(func)


def _names_path_class(node: ast.expr) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr in _PATH_CLASSES and isinstance(node.value, ast.Name) and node.value.id == "pathlib"
    return isinstance(node, ast.Name) and node.id in _PATH_CLASSES


def _quoted_file_calls(nodes: list[ast.AST], lines: list[str]) -> list[FileCall]:
    """The file-opening calls of Python scripts held in string literals (``[sys.executable, "-c", "..."]``).

    A child runs them with the same platform default.
    """
    # Docstrings, and the pieces of an f-string, are not scripts of their own.
    skip = {id(n.value) for n in nodes if isinstance(n, ast.Expr)}
    skip.update(id(piece) for n in nodes if isinstance(n, ast.JoinedStr) for piece in n.values)
    calls: list[FileCall] = []
    for node in nodes:
        if not isinstance(node, (ast.Constant, ast.JoinedStr)) or id(node) in skip:
            continue
        # `_` stands in for a value that is only known at run time.
        pieces = node.values if isinstance(node, ast.JoinedStr) else [node]
        script = "".join("_" if isinstance(piece, ast.FormattedValue) else _literal(piece) or "" for piece in pieces)
        if not _FILE_CALL_HINT.search(script):
            continue
        first, last = node.lineno, node.end_lineno or node.lineno
        spans = _script_line_spans(node, script, lines)
        script_calls = _script_calls(script)
        same_line = Counter((call.name, call.first_line) for call in script_calls)
        met: Counter[tuple[str, int]] = Counter()
        for call in script_calls:
            start, stop = spans[call.first_line - 1] if spans else (first, last)
            # One line of the script can be written over several source lines: take the one that names the call.
            spelled = re.compile(rf"{_NAME_START}{call.name.lstrip('.')}\s*\(")
            named = [n for n in range(start, stop + 1) for _ in spelled.finditer(lines[n - 1])] or [start]
            key = (call.name, call.first_line)
            at = named[met[key]] if len(named) == same_line[key] else named[0]
            met[key] += 1
            end = spans[call.last_line - 1][0] if spans else at + call.last_line - call.first_line
            calls.append(replace(call, first_line=at, last_line=max(at, min(last, end)), nodes=(node, *call.nodes)))
    return calls


_STRING_START = re.compile(r"""(?P<prefix>[A-Za-z]{0,2})(?P<quote>\"{3}|'{3}|"|')""")


def _script_line_spans(node: ast.Constant | ast.JoinedStr, script: str, lines: list[str]) -> list[tuple[int, int]] | None:
    """For each line of a string's value, the first and last source line it is written on.

    None when the literal cannot be followed (a line break spelled ``\\r`` or ``\\x0a``, quotes nested in an f-string).
    """
    first, last = node.lineno, node.end_lineno or node.lineno
    # ast counts columns in UTF-8 bytes. The text after the literal on its last line is cut off first.
    written = [line.encode("utf-8", "replace") for line in lines[first - 1:last]]
    written[-1] = written[-1][:node.end_col_offset]
    written[0] = written[0][node.col_offset:]
    source = b"\n".join(written).decode("utf-8", "replace")
    spans: list[tuple[int, int]] = []
    line, pos = first, 0
    start: int | None = None  # where the current line of the value has its first character
    while pos < len(source):
        opening = _STRING_START.match(source, pos)
        if opening is None:  # between two adjacent literals
            if source[pos] == "#":
                pos = source.find("\n", pos)
                if pos < 0:
                    return None
            line += source[pos] == "\n"
            pos += 1
            continue
        quote, raw = opening["quote"], "r" in opening["prefix"].lower()
        pos = opening.end()
        while not source.startswith(quote, pos):
            if pos >= len(source):
                return None
            size = 2 if source[pos] == "\\" else 1
            piece = source[pos:pos + size]
            if piece != "\\\n" or raw:
                start = start or line
            if piece == "\n" or (piece == "\\n" and not raw) or (piece == "\\\n" and raw):
                spans.append((start or line, line))
                line += piece[-1] == "\n"
                start = None
            elif piece == "\\\n":
                line += 1
            pos += size
        pos += len(quote)
    spans.append((start or last, last))
    return spans if len(spans) == len(re.split(r"\r\n|\r|\n", script)) else None


def _script_calls(script: str) -> list[FileCall]:
    filled = re.sub(r"%[rs]", "_", script)
    for text in (script, filled):
        tree = _parse(textwrap.dedent(text))
        if not isinstance(tree, Exception):
            return _file_calls(list(ast.walk(tree)))
    # Python inside a shell command is a script of its own.
    calls: list[FileCall] = []
    for m in _SHELL_PAYLOAD.finditer(filled):
        group = next(name for name in ("single", "double", "heredoc") if m[name] is not None)
        payload = re.sub(r'\\(["\\$`])', r"\1", m[group]) if group == "double" else m[group]
        if not _FILE_CALL_HINT.search(payload):
            continue
        calls += _on_later_lines(_script_calls(payload), filled.count("\n", 0, m.start(group)))
        filled = filled[:m.start(group)] + re.sub(r"[^\n]", " ", m[group]) + filled[m.end(group):]
    # A piece of a script: read each call that is whole.
    for m in _EMBEDDED_CALL.finditer(filled):
        end: int | None = m.end()
        while (end := _first_arg_end(filled, end)) is not None and filled[end] == ",":
            end += 1
        tree = _parse("x" * m.group().startswith(".") + filled[m.start():end + 1]) if end is not None else None
        if isinstance(tree, ast.Module):
            calls += _on_later_lines(_file_calls(list(ast.walk(tree))), filled.count("\n", 0, m.start()))
    return calls


def _on_later_lines(calls: list[FileCall], by: int) -> list[FileCall]:
    return [replace(call, first_line=call.first_line + by, last_line=call.last_line + by) for call in calls]


def _argument(call: ast.Call, keyword: str, position: int) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == keyword:
            return kw.value
    before = call.args[: position + 1]
    if len(before) <= position or any(isinstance(arg, ast.Starred) for arg in before):
        return None
    return before[position]


def _literal(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _modes(node: ast.expr) -> tuple[str | None, ...]:
    if isinstance(node, ast.IfExp):
        return _modes(node.body) + _modes(node.orelse)
    mode = _literal(node)
    # `archive.open("member.txt")` passes a name where Path.open() takes the mode.
    return (mode if mode is not None and _MODE_LITERAL.fullmatch(mode) else None,)


def _multiline_subprocess_text_true(nodes: list[ast.AST]) -> list[tuple[int, int, int, tuple[ast.AST, ...]]]:
    """AST pass for the ``text=True`` rule: subprocess calls split over lines.

    The line-based rule needs ``subprocess.X(`` and ``text=True`` on the same
    physical line, so ``subprocess.run([...],\n    capture_output=True,
    text=True)`` slipped through (t_5e2ded8f). This walks real Call nodes whose
    func is ``<subprocess alias>.run/Popen/call/check_output/check_call``, that
    span more than one line, pass literal ``text=True``, and pass neither
    ``encoding=`` nor ``**kwargs`` (encoding may be in the dict — same
    conservative skip as the open() rule). Single-line calls are left to the
    line rule. Returns ``(text_kw_line, call_first_line, call_last_line, (call,))``.
    """
    aliases = {"subprocess", "_sp"}
    for node in nodes:
        if isinstance(node, ast.Import):
            aliases.update(a.asname or a.name for a in node.names if a.name == "subprocess")
    hits: list[tuple[int, int, int, tuple[ast.AST, ...]]] = []
    for node in nodes:
        if not isinstance(node, ast.Call) or node.end_lineno == node.lineno:
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr in _SUBPROCESS_CALL_ATTRS
            and isinstance(func.value, ast.Name)
            and func.value.id in aliases
        ):
            continue
        kwargs = {k.arg: k for k in node.keywords}
        text_kw = kwargs.get("text")
        if text_kw is None or not (
            isinstance(text_kw.value, ast.Constant) and text_kw.value.value is True
        ):
            continue
        if "encoding" in kwargs or None in kwargs:
            continue
        hits.append((text_kw.lineno, node.lineno, node.end_lineno or node.lineno, (node,)))
    return hits


# From here to _is_write_shaped: how a file that does not parse is read, line by line.
# Mode-extraction for file-opening calls, so the encoding-direction rules
# can tell a read from a write. Three shapes, first match wins:
#   builtin open(path, "r") / os.fdopen(fd, "w")  — mode is the SECOND arg
#   path.open("a")                                — Path.open: mode is FIRST
#   open(..., mode="w")                           — keyword anywhere
# The capture is constrained to Python file-mode characters so a
# nested-call first argument (``open(os.path.join(root, "x.json"), ...)``)
# can't donate its string literal as a phantom mode — that exact line in
# _startup_fast.py false-positived the write rule during the first live
# sweep. The Path.open row exists because its first-arg mode made
# ``path.open("a", encoding=...)`` unclassifiable and the read-side
# fallback rewrote an APPEND to utf-8-sig (BOM'd gateway-exit-diag.log,
# caught by test_lifecycle_ledger).
_OPEN_MODE_RES = (
    re.compile(r"""\bmode\s*=\s*['"]([rwaxbtU+]{1,3})['"]"""),
    re.compile(r"""(?<![.\w])(?:open|fdopen)\s*\([^)]*?,\s*['"]([rwaxbtU+]{1,3})['"]"""),
    re.compile(r"""\bfdopen\s*\([^)]*?,\s*['"]([rwaxbtU+]{1,3})['"]"""),
    re.compile(r"""\.open\s*\(\s*['"]([rwaxbtU+]{1,3})['"]"""),
)


def _extract_mode(line: str) -> str | None:
    for rx in _OPEN_MODE_RES:
        m = rx.search(line)
        if m:
            return m.group(1)
    return None


_OPEN_CALL = re.compile(r"(?:(?<![.\w])open|\bfdopen)\s*\(\s*")
_ARG_TOKEN = re.compile(r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|[()\[\]{},]""")


def _open_call_views(line: str) -> list[str]:
    """``open(os.path.join(a, b), "wb")`` -> ``['open(fd, "wb")', 'os.path.join(a, b)']``.

    The regexes stop at the first ``,`` or ``)``, which is inside a nested call, so they never saw
    the outer call's mode. The cut-out argument is a view of its own: a fault inside it still shows.
    A first argument that does not end on this line is left as it is.
    """
    views: list[str] = []
    pending = [line]
    while pending:
        text = pending.pop(0)
        pos = 0
        while m := _OPEN_CALL.search(text, pos):
            pos = m.end()
            end = _first_arg_end(text, pos)
            arg = text[pos:end]
            if end is None or not any(c in arg for c in "(),"):
                continue
            pending.append(arg)
            # The read rule exempts kernel pseudo-files, so the stand-in keeps that fact.
            stand_in = "'/proc/'" if _KERNEL_PSEUDO_FILE.search(arg) else "fd"
            text = f"{text[:pos]}{stand_in}{text[end:]}"
        views.append(text)
    return views


def _first_arg_end(line: str, start: int) -> int | None:
    """Index of the ``,`` or ``)`` that ends the call argument starting at ``start``."""
    depth = 0
    for m in _ARG_TOKEN.finditer(line, start):
        token = m.group()
        if not depth and token in {",", ")"}:
            return m.start()
        depth += 1 if token in {"(", "[", "{"} else -1 if token in {")", "]", "}"} else 0
    return None


# A string literal (plain or f-string) that starts with /proc/ or /sys/.
_KERNEL_PSEUDO_FILE = re.compile(r"""['"]/(?:proc|sys)/""")


def _is_read_shaped(line: str) -> bool:
    """Heuristic: does this line READ a file (so utf-8-sig applies)?

    read_text() is a read by name; write_text() a write. For open()/
    fdopen()/Path.open() the mode string decides: anything containing
    w/a/x/+ can write, plain 'r' is a read. A bare builtin open()/fdopen()
    with the mode omitted defaults to 'r' — but an omitted-mode `.open(`
    METHOD call is NOT classified (we can't know the receiver; Path.open
    defaults to read, but the sweep must never rewrite on a guess).
    Lines with no file-opening call at all (subprocess encoding=,
    TextIOWrapper, ...) are NOT classified as reads — the rule stays
    quiet rather than guess.
    """
    if ".read_text(" in line:
        return True
    if ".write_text(" in line:
        return False
    mode = _extract_mode(line)
    if mode is not None:
        return not any(c in mode for c in "wax+")
    # open()/fdopen() with the mode omitted defaults to 'r'. Builtin-call
    # boundary only: `.open(`-method calls without a recognizable mode
    # stay unclassified (the Path.open("a") lesson above).
    return bool(re.search(r"(?<![.\w])(?:open|fdopen)\s*\(", line)) or bool(
        re.search(r"\bfdopen\s*\(", line)
    )


def _is_write_shaped(line: str) -> bool:
    """Heuristic: does this line WRITE a file (so a BOM would be emitted)?

    The mirror of _is_read_shaped, with the same conservative default:
    unclassifiable lines return False so the write rule never fires on
    non-file-call sites.
    """
    if ".write_text(" in line:
        return True
    if ".read_text(" in line:
        return False
    mode = _extract_mode(line)
    if mode is not None:
        return any(c in mode for c in "wax+")
    return False


# The only non-ASCII code points that match ASCII letters under Python's re.IGNORECASE:
# U+0130 'İ' / U+0131 'ı' -> 'i', U+212A 'K' -> 'k', U+017F 'ſ' -> 's'.
_RE_IGNORECASE_ASCII_FOLD = str.maketrans({"\u0130": "i", "\u0131": "i", "\u212a": "k", "\u017f": "s"})


def _lower_for_re_ignorecase(text: str, *, is_ascii: bool) -> str:
    return text.lower() if is_ascii else text.translate(_RE_IGNORECASE_ASCII_FOLD).lower()


def _has_needle(fg: Footgun, text: str, text_lower: str) -> bool:
    if not fg.needles:
        return True
    haystack = text_lower if fg.needles_lower else text
    return any(n in haystack for n in fg.needles)


def _rule_matches(fg: Footgun, code: str, line: str) -> bool:
    match = fg.pattern.search(code)
    if not match:
        return False
    if fg.post_filter is None:
        return True
    try:
        return bool(fg.post_filter(match, line))
    except (IndexError, AttributeError):
        # Post-filter assumed a named group that isn't there — skip.
        return False


def scan_file(
    path: Path, footguns: list[Footgun], *, text: str | None = None, notes: list[str] | None = None,
) -> list[tuple[int, str, Footgun]]:
    """Return a list of (line_number, line, footgun) for unsuppressed matches.

    ``notes`` collects why the file-opening calls had to be read line by line, if they had to.
    """
    if text is None:
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return []
    path_str = str(path)
    footguns = [fg for fg in footguns if not any(part in path_str for part in fg.path_allowlist)]
    # Parse only files a tree rule can flag: ast.parse on every file is most of the --all wall time.
    call_rules = [fg for fg in footguns if fg.call_filter] if _FILE_CALL_HINT.search(text) else []
    text_rule = next((fg for fg in footguns if fg.name == _SUBPROCESS_TEXT_RULE and fg.pattern.search(text)), None)
    tree = _parse(text) if call_rules or text_rule else None
    if isinstance(tree, Exception):
        if call_rules and notes is not None:
            notes.append(f"does not parse ({tree}): file-opening calls were read line by line")
        return _line_matches(footguns, text)

    matches = _line_matches([fg for fg in footguns if not fg.call_filter], text)
    if tree is None:
        return matches
    # ast numbers lines on \r\n, \r and \n only; str.splitlines() also
    # splits on \f, \v, \x1c... and would drift the report line.
    lines = re.split(r"\r\n|\r|\n", text)
    nodes = list(ast.walk(tree))
    # (line to report, first and last line of the call, its nodes, rule)
    found = [
        (call.first_line, call.first_line, call.last_line, call.nodes, fg)
        for call in ([*_file_calls(nodes), *_quoted_file_calls(nodes, lines)] if call_rules else ())
        for fg in call_rules
        if fg.call_filter and fg.call_filter(call)
    ]
    if text_rule is not None:
        found += [(*hit, text_rule) for hit in _multiline_subprocess_text_true(nodes)]
    seen = {(ln, fg.name) for ln, _, fg in matches}
    for report, first, last, call_nodes, fg in found:
        line = lines[report - 1]
        if (
            (report, fg.name) in seen
            or any(
                SUPPRESS_MARKER.search(lines[n - 1]) and (n == report or not _in_nested_finding(n, call_nodes[-1], found))
                for n in range(first, last + 1)
            )
            or any(hint in line for hint in GUARD_HINTS)
        ):
            continue
        seen.add((report, fg.name))
        matches.append((report, line.rstrip(), fg))
    matches.sort(key=lambda m: m[0])
    return matches


def _in_nested_finding(line: int, call: ast.AST, found: list[tuple[int, int, int, tuple[ast.AST, ...], Footgun]]) -> bool:
    """A suppression marker counts anywhere in its call, but one on a flagged inner call is that call's own."""
    inside = set(ast.walk(call)) - {call}
    return any(first <= line <= last and not inside.isdisjoint(nodes) for _, first, last, nodes, _ in found)


def _line_matches(footguns: list[Footgun], text: str) -> list[tuple[int, str, Footgun]]:
    """What the rules' line patterns find."""
    code_lines = _code_lines(text)
    # One needle test per rule over everything the rules will see. A one-line triple-quoted
    # string is cut out of `code`, joining what surrounds it, so the raw text is not enough.
    all_code = "\n".join(code for _, _, code in code_lines)
    file_is_ascii = all_code.isascii()
    text_lower = _lower_for_re_ignorecase(all_code, is_ascii=file_is_ascii) if any(fg.needles_lower for fg in footguns) else ""
    active_footguns = [fg for fg in footguns if _has_needle(fg, all_code, text_lower)]
    if not active_footguns:
        return []
    need_line_lower = any(fg.needles_lower for fg in active_footguns)
    matches: list[tuple[int, str, Footgun]] = []
    for i, line, code in code_lines:
        code_is_ascii = file_is_ascii or code.isascii()
        code_lower = _lower_for_re_ignorecase(code, is_ascii=code_is_ascii) if need_line_lower else ""
        for fg in active_footguns:
            if not _has_needle(fg, code, code_lower):
                continue
            # (what the pattern sees, what the post-filter sees)
            views = [(code, line)]
            if fg.call_filter:
                outer, *inner = _open_call_views(code)
                views = [(outer, _open_call_views(line)[0]), *((arg, arg) for arg in inner)]
            if any(_rule_matches(fg, *view) for view in views):
                matches.append((i, line.rstrip(), fg))
    return matches


def _code_lines(text: str) -> list[tuple[int, str, str]]:
    """``(lineno, line, code)`` for each line the rules see: ``code`` is what they match against."""
    out: list[tuple[int, str, str]] = []
    # Track whether we're inside a triple-quoted string (docstring/raw block).
    # Simple state machine — handles both ''' and """, toggled by the FIRST
    # triple-quote we see; we don't try to handle nested or f-string cases.
    in_triple: str | None = None  # None, "'''", or '"""'

    for i, line in enumerate(text.splitlines(), start=1):
        # Update triple-quote state based on this line's occurrences.
        code_for_scan = line
        if in_triple:
            # We're inside a docstring — skip the whole line's scan.
            # Check if it closes here.
            if in_triple in line:
                # Find the closing delimiter; anything after it is real code.
                after = line.split(in_triple, 1)[1]
                in_triple = None
                code_for_scan = after
            else:
                continue
        # Now check for docstring-open in the (possibly after-triple) portion.
        # Scan for the first unescaped '''/""" in the current code_for_scan.
        for delim in ('"""', "'''"):
            if delim in code_for_scan:
                # Count occurrences — even count means single-line docstring,
                # odd means we've entered a multi-line one.
                count = code_for_scan.count(delim)
                if count % 2 == 1:
                    # Odd — we're now inside the triple-quoted block.
                    # Scan only the part BEFORE the opening delimiter.
                    before = code_for_scan.split(delim, 1)[0]
                    code_for_scan = before
                    in_triple = delim
                    break
                else:
                    # Even — entire docstring fits on one line. Strip it
                    # from the scan text to avoid matching on prose.
                    parts = code_for_scan.split(delim)
                    # Keep the "outside" parts (every other chunk, starting
                    # with index 0) as code, drop the "inside" parts.
                    code_for_scan = "".join(parts[::2])
                    break

        if SUPPRESS_MARKER.search(line):
            continue
        # Skip if the line has an obvious guard — e.g. hasattr/getattr/
        # shutil.which or a platform check. False negatives are acceptable;
        # the inline suppression marker is the authoritative override.
        if any(hint in line for hint in GUARD_HINTS):
            continue
        code = _strip_code(code_for_scan)
        if code.strip():
            out.append((i, line, code))
    return out


_DEFAULT_NEEDLES: dict[str, tuple[tuple[str, ...], bool]] = {
    "open() without encoding= on text mode": (("open",), False),
    "os.fdopen() without encoding= on text mode": (("fdopen",), False),
    "os.kill(pid, 0)": (("os.kill",), False),
    "bare os.setsid": (("os.setsid",), False),
    "bare os.killpg": (("os.killpg",), False),
    "bare os.getuid / os.geteuid / os.getgid": (("os.getuid", "os.geteuid", "os.getgid", "os.getegid"), False),
    "bare os.fork": (("os.fork",), False),
    "bare signal.SIGKILL": (("signal.SIGKILL",), False),
    "bare signal.SIGHUP / SIGUSR1 / SIGUSR2 / SIGALRM / SIGCHLD / SIGPIPE / SIGQUIT": (
        ("signal.SIGHUP", "signal.SIGUSR1", "signal.SIGUSR2", "signal.SIGALRM", "signal.SIGCHLD", "signal.SIGPIPE", "signal.SIGQUIT"), False,
    ),
    "subprocess shebang script invocation": (("subprocess.",), False),
    "wmic invocation without shutil.which guard": (("wmic",), False),
    "hardcoded ~/Desktop (OneDrive trap)": (("Desktop",), False),
    "asyncio add_signal_handler without try/except": ((".add_signal_handler",), False),
    "subprocess text=True without explicit encoding=": (("text",), False),
    "bare Path.read_text()/write_text() without encoding=": ((".read_text", ".write_text"), False),
    "read with encoding='utf-8' (BOM-intolerant — use 'utf-8-sig')": (("encoding",), True),
    "write with encoding='utf-8-sig' (emits a BOM)": (("sig",), True),
    "module-level import of a POSIX-only stdlib module": (("fcntl", "pwd", "grp", "termios", "resource", "pty", "tty"), False),
}
for _fg in FOOTGUNS:
    if not _fg.needles and _fg.name in _DEFAULT_NEEDLES:
        _fg.needles, _fg.needles_lower = _DEFAULT_NEEDLES[_fg.name]


def get_staged_files() -> list[Path]:
    """Return paths staged in the current git index. Empty on non-git trees."""
    try:
        out = subprocess.check_output(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            cwd=REPO_ROOT,
            stderr=subprocess.DEVNULL,
            text=True, encoding='utf-8', errors='replace',
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    return [REPO_ROOT / f for f in out.splitlines() if f.strip()]


def get_diff_files(ref: str) -> list[Path]:
    """Return paths modified vs. the given git ref."""
    try:
        out = subprocess.check_output(
            ["git", "diff", f"{ref}...HEAD", "--name-only", "--diff-filter=ACMR"],
            cwd=REPO_ROOT,
            stderr=subprocess.DEVNULL,
            text=True, encoding='utf-8', errors='replace',
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    return [REPO_ROOT / f for f in out.splitlines() if f.strip()]


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Flag Windows cross-platform footguns in Python code."
    )
    p.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Specific files/dirs to scan (default: staged changes).",
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="Scan the full repository (hermes_cli/, gateway/, tools/, cron/, etc.).",
    )
    p.add_argument(
        "--diff",
        metavar="REF",
        help="Scan files changed vs. the given git ref (e.g. --diff main).",
    )
    p.add_argument(
        "--list",
        action="store_true",
        help="List all known footgun rules and exit.",
    )
    return p.parse_args(argv)


def print_rules() -> None:
    print("Known Windows footguns checked by this script:\n")
    for i, fg in enumerate(FOOTGUNS, start=1):
        print(f"{i:2}. {fg.name}")
        print(f"    {fg.message}")
        print(f"    Fix: {fg.fix}")
        print()


def _scan_and_format(
    roots: Iterable[Path],
    *,
    root: Path = REPO_ROOT,
    read_text=None,
) -> tuple[int, str]:
    out_lines: list[str] = []
    total_matches = 0
    files_scanned = 0
    for path in iter_files(roots):
        files_scanned += 1
        text = read_text(path) if read_text is not None else None
        notes: list[str] = []
        matches = scan_file(path, FOOTGUNS, text=text, notes=notes)
        rel = path.relative_to(root).as_posix()
        out_lines += [f"{rel}: {note}" for note in notes]
        for lineno, line, fg in matches:
            out_lines.append(f"{rel}:{lineno}: [{fg.name}]")
            out_lines.append(f"    {line.strip()}")
            out_lines.append(f"    — {fg.message}")
            out_lines.append(f"    Fix: {fg.fix.splitlines()[0]}")
            out_lines.append("")
            total_matches += 1
    if total_matches:
        out_lines.append(
            f"\n✗ {total_matches} Windows footgun(s) found across "
            f"{files_scanned} file(s) scanned."
        )
        out_lines.append(
            "  If an individual match is a false positive or intentionally "
            "platform-gated, suppress it with `# windows-footgun: ok` on "
            "the same line.\n  Run with --list to see all rules."
        )
        return 1, "\n".join(out_lines)
    return 0, "\n".join([*out_lines, f"✓ No Windows footguns found ({files_scanned} file(s) scanned)."])


ALL_ROOTS = (
    "hermes_cli", "gateway", "tools", "browser", "speech", "approval", "bots",
    "terminal_backends", "cron", "agent", "plugins", "scripts", "acp_adapter",
)


def run_all(root: Path = REPO_ROOT, *, read_text=None) -> tuple[int, str]:
    roots = [root / current_path(top) for top in ALL_ROOTS]
    return _scan_and_format([r for r in roots if r.exists()], root=root, read_text=read_text)


def main(argv: list[str]) -> int:
    # Windows terminals default to cp1252, which can't encode the ✓/✗
    # characters used in the output. Reconfigure streams to UTF-8 so the
    # script works correctly on the very platform it is designed to help.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    args = parse_args(argv)

    if args.list:
        print_rules()
        return 0

    if args.all:
        rc, output = run_all(REPO_ROOT)
    else:
        if args.diff:
            roots = get_diff_files(args.diff)
        elif args.paths:
            roots = [p.resolve() for p in args.paths]
        else:
            roots = get_staged_files()
            if not roots:
                print(
                    "No staged files to scan. Pass --all for a full-repo scan, "
                    "--diff <ref> for a range diff, or paths explicitly.",
                    file=sys.stderr,
                )
                return 0
        rc, output = _scan_and_format(roots, root=REPO_ROOT)

    print(output, file=sys.stderr if rc != 0 else sys.stdout)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
