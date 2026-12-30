"""A finished main run names every commit since the previous finished one (t_3d6730bd)."""

from scripts.ci.main_grade_range import report

REPO = "o/r"


class FakeApi:
    def __init__(self, finished, total=2):
        self.finished, self.total = finished, total

    def get_json(self, path):
        if "/compare/" in path:
            base, head = path.split("/compare/")[1].split("?")[0].split("...")
            assert (base, head) == ("b" * 40, "d" * 40)
            commits = [{"sha": s * 40, "commit": {"message": f"subject {s}\n\nbody"}} for s in "cd"]
            return {"total_commits": self.total, "commits": commits, "html_url": "https://compare"}
        if "/workflows/ci.yaml/runs?" in path:
            assert "branch=main&event=push" in path and "created=<T5" in path
            return {"workflow_runs": [r for r in self.finished if f"status={r['conclusion']}" in path]}
        return {"head_sha": "d" * 40, "created_at": "T5"}

    def get_bytes(self, path):
        raise AssertionError(path)


def _run(sha, created, conclusion):
    return {"id": 7, "head_sha": sha * 40, "created_at": created, "conclusion": conclusion, "html_url": "https://run"}


def test_range_starts_at_the_newest_finished_run_red_or_green():
    text = report(FakeApi([_run("a", "T1", "success"), _run("b", "T3", "failure")]), REPO, "9")
    assert "2 commits, bbbbbbbbbbbb..dddddddddddd" in text
    assert "- cccccccccccc subject c\n- dddddddddddd subject d\n" in text


def test_a_list_longer_than_one_page_says_how_many_are_missing():
    assert "- and 3 more: https://compare" in report(FakeApi([_run("b", "T3", "failure")], total=5), REPO, "9")


def test_first_finished_run_has_no_range():
    assert "No earlier finished main run" in report(FakeApi([]), REPO, "9")
