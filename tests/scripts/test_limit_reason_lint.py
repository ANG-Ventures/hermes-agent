#!/usr/bin/env python3
"""Tests for scripts/lints/limit-reason-lint.py (card t_4b8a830d): each test builds a throwaway git repo with a base
commit and a head commit and grades the lines head adds against base, as a pull_request run does."""
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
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
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True,
                              encoding="utf-8", env=ENV).stdout.strip()

    def commit(self, files):
        for rel, text in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                p.unlink()
            else:
                p.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def mv(self, src, dst):
        (self.root / dst).parent.mkdir(parents=True, exist_ok=True)
        self.git("mv", src, dst)
        return self.commit({})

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


BIG = "".join("SETTING_%d = %d\n" % (i, i) for i in range(30))   # enough lines for git's rename detection


class LimitReasonLint(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.addCleanup(self.r.tmp.cleanup)
        # the base already holds one unmarked limit
        self.base = self.r.commit({"scripts/a.py": BIG + "MAX_WORKERS = 4\n"})

    def test_new_limit_without_reason_fails_and_names_the_line(self):
        self.r.commit({"scripts/b.py": "x = 1\nQUEUE_CAP = 32\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/b.py:2: QUEUE_CAP = 32 is a limit with no reason", out)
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
        self.assertIn('add "ttl_s_reason": "<why THIS number', out)

    def test_json_reason_is_one_quoted_string_not_the_rest_of_the_line(self):   # Prism 1b8abf6b562a
        self.r.commit({"config/worker.json": '{"max_jobs": 3, "max_jobs_reason": "short", '
                                             '"description": "Worker configuration for the nightly batch"}\n'})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)

    def test_card_id_only_or_short_reason_does_not_mark(self):
        for why in ("# limit-reason: t_4b8a830d", "# limit-reason: see #1234", "# limit-reason: too small"):
            with self.subTest(why=why):
                self.r.commit({"scripts/b.py": why + "\nBUDGET_S = 30\n"})
                self.assertEqual(self.r.lint(self.base)[0], 1)

    def test_a_row_already_on_the_base_never_fails_a_pr(self):
        self.r.commit({"scripts/a.py": "# an unrelated edit\n" + BIG + "MAX_WORKERS = 4\n", "scripts/z.py": "y = 2\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 0, out)

    def test_a_row_that_merged_without_ci_never_fails_a_later_pr(self):
        slipped = self.r.commit({"scripts/s.py": "SLOT_COUNT = 6\n"})
        self.r.commit({"scripts/later.py": "y = 2\n"})
        rc, out = self.r.lint(slipped)
        self.assertEqual(rc, 0, out)

    def test_changed_value_on_an_unmarked_row_fails_until_it_has_a_reason(self):
        self.r.commit({"scripts/a.py": BIG + "MAX_WORKERS = 5\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/a.py:31: MAX_WORKERS = 5", out)
        self.r.commit({"scripts/a.py": BIG + "MAX_WORKERS = 5  " + REASON + "\n"})
        self.assertEqual(self.r.lint(self.base)[0], 0)

    def test_two_settings_that_swap_values_both_fail(self):   # Prism 2762ac90e2c7
        base = self.r.commit({"scripts/d.py": "A = dict(max_attempts=3)\nB = dict(max_attempts=2)\n"})
        self.r.commit({"scripts/d.py": "A = dict(max_attempts=2)\nB = dict(max_attempts=3)\n"})
        rc, out = self.r.lint(base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/d.py:1:", out)
        self.assertIn("scripts/d.py:2:", out)

    def test_an_unrelated_deletion_does_not_pay_for_a_new_limit(self):   # Prism f353179bbee2
        base = self.r.commit({"scripts/old_worker.py": "SLOT_COUNT = 6\n", "scripts/new_worker.py": "x = 1\n"})
        self.r.commit({"scripts/old_worker.py": None, "scripts/new_worker.py": "x = 1\nSLOT_COUNT = 6\n"})
        rc, out = self.r.lint(base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/new_worker.py:2: SLOT_COUNT = 6", out)

    def test_a_file_rename_adds_no_row(self):
        self.r.mv("scripts/a.py", "scripts/b.py")
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 0, out)

    def test_a_directory_rename_adds_no_row(self):
        self.r.mv("scripts/a.py", "fleet/sub/a.py")
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 0, out)

    def test_a_rename_plus_a_new_row_fails_for_that_row_only(self):
        self.r.git("mv", "scripts/a.py", "scripts/b.py")
        self.r.commit({"scripts/b.py": BIG + "MAX_WORKERS = 4\nRETRY_BUDGET = 9\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/b.py:32: RETRY_BUDGET = 9", out)
        self.assertNotIn("MAX_WORKERS", out)

    def test_a_trailing_marker_marks_its_own_line_only(self):
        self.r.commit({"scripts/b.py": "QUEUE_CAP = 32  " + REASON + "\nSLOT_MAX = 4\n"})
        rc, out = self.r.lint(self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn("scripts/b.py:2: SLOT_MAX = 4", out)
        self.assertNotIn("QUEUE_CAP", out)

    def test_hex_zero_test_and_non_limit_names(self):   # Prism 8910c8a87d3a / bb3d9fb76b85
        self.r.commit({"scripts/b.py": "MAX_FRAME_BYTES = 0x1000\n"})
        self.assertIn("MAX_FRAME_BYTES = 0x1000", self.r.lint(self.base)[1])
        base = self.r.commit({"scripts/b.py": None})
        self.r.commit({"scripts/tests/test_x.py": "MAX_X = 3\n", "scripts/c.py": "MAX_Y = 0\nMAX_Z = 0x0\nRETRIES = 3\n",
                       "scripts/c.yaml": "max_x: 3\n"})
        self.assertEqual(self.r.lint(base)[0], 0)

    def test_a_generated_file_with_a_skip_marker_is_not_graded(self):
        doc = '{"_doc": "GENERATED; limit-reason-skip: every budget is max(floor, ceil(2 x p95)) of green runs",\n'
        base = self.r.commit({"config/budgets.json": doc + ' "budget_min": 10}\n'})
        self.r.commit({"config/budgets.json": doc + ' "budget_min": 12}\n'})
        self.assertEqual(self.r.lint(base)[0], 0)
        self.r.commit({"config/budgets.json": '{"_doc": "GENERATED; limit-reason-skip: short",\n "budget_min": 12}\n'})
        self.assertEqual(self.r.lint(base)[0], 1)

    def test_no_base_grades_nothing(self):
        self.r.commit({"scripts/b.py": "QUEUE_CAP = 32\n"})
        rc, out = self.r.lint("")
        self.assertEqual(rc, 0, out)
        self.assertIn("nothing graded", out)

    def test_a_pull_request_run_with_no_base_cannot_scan_rc_2(self):
        sys.modules["lint_scope"] = type(sys)("lint_scope")
        sys.modules["lint_scope"].pr_base = lambda root: ""
        self.addCleanup(sys.modules.pop, "lint_scope", None)
        rc, out = self.r.lint("", env={"GITHUB_EVENT_NAME": "pull_request"})
        self.assertEqual(rc, 2, out)
        self.assertIn("cannot scan", out)

    def test_an_unreadable_base_is_rc_2_never_a_traceback(self):
        rc, out = self.r.lint("0" * 40)
        self.assertEqual(rc, 2, out)
        self.assertIn("limit-reason: cannot scan", out)
        self.assertNotIn("Traceback", out)

    def test_hermes_agent_scope_is_gateway_tools_and_config_defaults(self):
        base = self.r.commit({"hermes_cli/__init__.py": ""})   # a hermes-agent checkout
        self.r.commit({"gateway/q.py": "QUEUE_CAP = 32\n", "hermes_cli/config_defaults.py": "D = dict(max_turns=90)\n",
                       "scripts/x.py": "MAX_X = 3\n"})
        rc, out = self.r.lint(base)
        self.assertEqual(rc, 1, out)
        self.assertIn("gateway/q.py:1: QUEUE_CAP = 32", out)
        self.assertIn("hermes_cli/config_defaults.py:1: max_turns = 90", out)
        self.assertNotIn("scripts/x.py", out)

    def test_kill_switch(self):
        self.r.commit({"scripts/b.py": "QUEUE_CAP = 32\n"})
        (self.r.root / "state").mkdir()
        (self.r.root / "state/limit-reason.off").write_text("", encoding="utf-8")
        self.assertEqual(self.r.lint(self.base)[0], 0)


class ThisTree(unittest.TestCase):
    def test_this_tree_with_no_base_grades_nothing(self):
        """The real checkout, off a pull_request (a main train or a push): the lint never reddens it."""
        out, old = io.StringIO(), dict(os.environ)
        os.environ.clear()
        os.environ.update(ENV)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = lrl.main([])   # --root defaults to the checkout this lint lives in
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("nothing graded", out.getvalue())


if __name__ == "__main__":
    unittest.main()
