#!/usr/bin/env python3
"""Tests for scripts/lints/limit-reason-lint.py (card t_4b8a830d): each test builds a throwaway git repo with a base
commit and a head commit and grades head against base, as a pull_request run does."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path

# the same bytes ship in hermes-home (scripts/tests/) and hermes-agent (tests/scripts/): find the repo root upward
LINT = next(p / "scripts/lints/limit-reason-lint.py" for p in Path(__file__).resolve().parents
            if (p / "scripts/lints/limit-reason-lint.py").is_file())
spec = importlib.util.spec_from_file_location("limit_reason_lint", LINT)
lrl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lrl)
REASON = "# limit-reason: measured p95 of 2.1 s on ace-ai, 2026-12-09; 4x headroom"
ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k not in ("GITHUB_EVENT_NAME", "LINT_SCOPE")}


class Repo:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lrl-test-")
        self.root = Path(self.tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True, text=True,
                              env=ENV).stdout.strip()

    def commit(self, files, count=None, count_reason="the starting count of unmarked rows, 2026-12-09"):
        for rel, text in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                p.unlink()
            else:
                p.write_text(text)
        if count is not None:
            p = self.root / lrl.COUNT_FILE
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"scope": ["scripts", "config"], "count": count, "count_reason": count_reason}))
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def lint(self, base, env=None):
        out = io.StringIO()
        old = dict(os.environ)
        os.environ.clear()
        os.environ.update(ENV, **(env or {}))
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = lrl.main(["--root", str(self.root)] + (["--base", base] if base else []))
        finally:
            os.environ.clear()
            os.environ.update(old)
        return rc, out.getvalue()


class LimitReasonLint(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.addCleanup(self.r.tmp.cleanup)
        # the baseline: one unmarked limit, counted
        self.base = self.r.commit({"scripts/a.py": "MAX_WORKERS = 4\n"}, count=1)

    def test_new_limit_without_reason_fails_and_names_the_line(self):
        self.r.commit({"scripts/b.py": "x = 1\nQUEUE_CAP = 32\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/b.py:2: QUEUE_CAP = 32 is a new limit with no reason", out)
        self.assertIn("# limit-reason: <why THIS number", out)

    def test_new_limit_with_reason_passes(self):
        self.r.commit({"scripts/b.py": REASON + "\nQUEUE_CAP = 32\n",
                       "scripts/c.sh": "MAX_SLOTS=${MAX_SLOTS:-3}  " + REASON + "\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 0, out)

    def test_json_sibling_reason_passes_and_missing_one_fails_with_the_json_hint(self):
        self.r.commit({"config/q.json": '{\n "max_jobs": 5,\n "max_jobs_reason": "the runner host has 5 free slots, measured 2026-12-09"\n}\n'})
        self.assertEqual(self.r.lint(self.base)[0], 0)
        self.r.commit({"config/r.json": '{"ttl_s": 60}\n'})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn('add a sibling key "ttl_s_reason"', out)

    def test_card_id_only_or_short_reason_does_not_mark(self):
        for why in ("# limit-reason: t_4b8a830d", "# limit-reason: see #1234", "# limit-reason: too small"):
            with self.subTest(why=why):
                self.r.commit({"scripts/b.py": why + "\nBUDGET_S = 30\n"})
                self.assertEqual(self.r.lint(self.base)[0], 1)

    def test_baselined_row_passes(self):
        self.r.commit({"scripts/a.py": "import os\nMAX_WORKERS = 4\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 0, out)

    def test_lowering_the_count_below_the_unmarked_rows_fails(self):
        self.r.commit({}, count=0)
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("count lowered to 0 but this PR marks or removes only 0 rows: write 1", out)

    def test_marking_a_row_and_lowering_the_count_passes(self):
        self.r.commit({"scripts/a.py": REASON + "\nMAX_WORKERS = 4\n"}, count=0)
        self.assertEqual(self.r.lint(self.base)[0], 0)
        # the lower is graded on the rows this PR marks, not on the net count: a new unmarked row fails by itself
        self.r.commit({"scripts/b.py": "QUEUE_CAP = 32\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("QUEUE_CAP = 32 is a new limit", out)
        self.assertNotIn("count lowered", out)

    def test_changed_value_on_baselined_row_fails_until_it_has_a_reason(self):
        self.r.commit({"scripts/a.py": "MAX_WORKERS = 8\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/a.py:1: MAX_WORKERS changed 4 -> 8 with no reason", out)
        self.r.commit({"scripts/a.py": "MAX_WORKERS = 8  " + REASON + "\n"}, count=0)
        self.assertEqual(self.r.lint(self.base)[0], 0)

    def test_a_second_row_of_the_same_name_is_new_not_changed(self):
        for second in ("MAX_WORKERS = 6", "MAX_WORKERS = 4"):
            with self.subTest(second=second):
                self.r.commit({"scripts/a.py": "MAX_WORKERS = 4\n%s\n" % second})
                rc, out = self.r.lint(self.base)
                self.assertEqual(rc, 1, out)
                self.assertIn("scripts/a.py:2: %s is a new limit with no reason" % second, out)
                self.assertNotIn("changed", out)

    def test_raising_the_count_needs_a_new_count_reason(self):
        self.r.commit({"scripts/b.py": "QUEUE_CAP = 32\n"}, count=2)
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("count raised 1 -> 2 without a new count_reason", out)
        self.r.commit({}, count=2, count_reason="parity merge of upstream main brings its QUEUE_CAP row (not ours)")
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 0, out)
        self.assertIn("admitted by the count raise: scripts/b.py:1: QUEUE_CAP = 32 is a new limit", out)
        # a raise of 1 does not admit 2 new rows
        self.r.commit({"scripts/b.py": "QUEUE_CAP = 32\nSLOT_MAX = 2\n"})
        self.assertEqual(self.r.lint(self.base)[0], 1)

    def test_slack_in_the_stored_count_does_not_admit_a_new_row(self):
        self.r.commit({"scripts/a.py": REASON + "\nMAX_WORKERS = 4\n"})   # 0 unmarked, stored still 1
        mid = self.r.git("rev-parse", "HEAD")
        self.r.commit({"scripts/b.py": "QUEUE_CAP = 32\n"})
        self.assertEqual(self.r.lint(mid)[0], 1)

    def test_a_row_that_merged_without_ci_never_fails_a_later_pr(self):
        # an operator landing did not wait for CI: base holds 2 unmarked rows, stored count still 1
        slip = self.r.commit({"scripts/s.py": "x = 1\nSLOT_COUNT = 6\n"})
        self.r.commit({"scripts/e.py": "print('unrelated')\n"})
        rc, out = self.r.lint(slip)
        self.assertEqual(rc, 0, out)
        self.assertIn("2 unmarked > stored 1: mark the rows below", out)
        self.assertIn("  scripts/s.py:2: SLOT_COUNT = 6; add `# limit-reason:", out)
        # a later PR that marks one row and lowers the count by that one row passes on the same base
        self.r.commit({"scripts/a.py": REASON + "\nMAX_WORKERS = 4\n"}, count=0)
        self.assertEqual(self.r.lint(slip)[0], 0)

    def test_no_base_grades_nothing(self):
        self.r.commit({"scripts/b.py": "QUEUE_CAP = 32\n"})
        rc, out = self.r.lint("")
        self.assertEqual(rc, 0, out)
        self.assertIn("no PR base (a main train or a run by hand): nothing graded", out)
        self.assertIn("2 unmarked > stored 1", out)

    def test_a_pull_request_run_with_no_base_cannot_scan_rc_2(self):
        fake = types.SimpleNamespace(pr_base=lambda root: "", ensure_commit=lambda root, sha: None)
        with unittest.mock.patch.dict(sys.modules, {"lint_scope": fake}):
            rc, out = self.r.lint("", env={"GITHUB_EVENT_NAME": "pull_request"})
        self.assertEqual(rc, 2, out)
        self.assertIn("no PR base: cannot scan", out)

    def test_the_slip_notice_names_at_most_20_rows(self):
        slip = self.r.commit({"scripts/s.py": "".join("SLOT_%d = 6\n" % i for i in range(25))})
        rc, out = self.r.lint(slip)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("; add `# limit-reason:"), 20, out)
        self.assertIn("  and 5 more", out)

    def test_tests_zero_values_and_non_limit_names_are_not_rows(self):
        self.r.commit({"scripts/tests/test_x.py": "MAX_X = 3\n", "scripts/d.py": "MAX_SEEN = 0\nretries = 3\nmaxsplit = 1\n"})
        self.assertEqual(self.r.lint(self.base)[0], 0)

    def test_a_file_rename_adds_no_row(self):
        self.r.commit({"scripts/a.py": None, "scripts/renamed.py": "MAX_WORKERS = 4\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 0, out)

    def test_a_directory_rename_adds_no_row(self):
        base = self.r.commit({"scripts/old/x.py": "SLOT_MAX = 2\n", "scripts/old/y.py": "BUDGET_N = 9\n"}, count=3)
        self.r.commit({"scripts/old/x.py": None, "scripts/old/y.py": None,
                       "scripts/new/x.py": "SLOT_MAX = 2\n", "scripts/new/y.py": "BUDGET_N = 9\n"})
        rc, out = self.r.lint(base)
        self.assertEqual(rc, 0, out)

    def test_a_rename_plus_a_new_row_fails_for_that_row_only(self):
        self.r.commit({"scripts/a.py": None, "scripts/b.py": "MAX_WORKERS = 4\nQUEUE_CAP = 32\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/b.py:2: QUEUE_CAP = 32 is a new limit", out)
        self.assertNotIn("b.py:1:", out)

    def test_a_rename_plus_a_changed_value_fails_for_that_row(self):
        self.r.commit({"scripts/a.py": None, "scripts/b.py": "MAX_WORKERS = 8\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/b.py:1: MAX_WORKERS", out)

    def test_a_trailing_marker_marks_its_own_line_only(self):
        self.r.commit({"scripts/b.py": "x = 1  " + REASON + "\nQUEUE_CAP = 32\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/b.py:2: QUEUE_CAP = 32 is a new limit", out)

    def test_unreadable_input_is_rc_2_never_a_traceback(self):
        rc, out = self.r.lint("0" * 40)   # a missing base object
        self.assertEqual(rc, 2, out)
        self.assertIn("limit-reason: cannot scan", out)
        self.assertNotIn("Traceback", out)
        (self.r.root / lrl.COUNT_FILE).write_text("{not json")
        self.r.commit({})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 2, out)
        self.assertIn("limit-reason: cannot scan", out)

    def test_dropping_a_scope_dir_or_adding_a_skip_needs_a_new_count_reason(self):
        old = json.loads((self.r.root / lrl.COUNT_FILE).read_text())
        for change in ({"scope": ["config"]}, {"skip": {"scripts/a.py": "GENERATED by a formula its _doc states, 2026-12-09"}}):
            with self.subTest(change=change):
                (self.r.root / lrl.COUNT_FILE).write_text(json.dumps(dict(old, **change)))
                self.r.commit({})
                rc, out = self.r.lint(self.base)
                self.assertEqual(rc, 1, out)
                self.assertIn("scope dir dropped or skip entry added without a new count_reason", out)
                (self.r.root / lrl.COUNT_FILE).write_text(json.dumps(dict(old, count_reason="config only: scripts moved to the agent repo", **change)))
                self.r.commit({})
                rc, out = self.r.lint(self.base)
                self.assertEqual(rc, 0, out)

    def test_kill_switch(self):
        self.r.commit({"scripts/b.py": "QUEUE_CAP = 32\n"})
        (self.r.root / "state").mkdir()
        (self.r.root / "state" / "limit-reason.off").write_text("")
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 0)
        self.assertIn("off", out)


if __name__ == "__main__":
    unittest.main()
