"""scripts/check_holder_pid_callers.py: quoting another process's command line needs a written reason."""
import pytest

from scripts import check_holder_pid_callers as lint


def test_the_tree_is_clean():
    assert lint.main([]) == 0


@pytest.mark.parametrize("src", [
    "from x import describe_holder_pid\ndef f(p):\n    return describe_holder_pid(p)\n",
    "import x\ndef f(p):\n    return x.describe_holder_pid(p)\n",
    "def f(p):\n    from x import describe_holder_pid as d\n    return d(p)\n",
    "import x\ndef f(p):\n    return getattr(x, 'describe_holder_pid')(p)\n",
])
def test_a_caller_needs_a_row_with_a_reason(src):
    def judge(rows):
        return lint.findings({"a.py": src}, rows, whole=True)

    assert len(judge({})) == 1 and "a.py:" in judge({})[0]
    assert judge({("a.py", "f"): " "})
    assert judge({("a.py", "g"): "terminal"})  # another function of the file has the row
    assert judge({("a.py", "f"): "terminal"}) == []


def test_a_row_nothing_uses_is_refused():
    assert "delete the row" in lint.findings({"a.py": "x = 1\n"}, {("a.py", "f"): "terminal"}, whole=True)[0]
