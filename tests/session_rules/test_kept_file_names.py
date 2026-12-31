"""How far a kept file's name goes in a copied message: the three shapes ``session_rules.media`` knows, by table."""

import pytest

from session_rules.media import FILE_GONE, without_gone_files

DIGEST = "a" * 64
FOLDER = f"/home/me/.hermes/cache/documents/native-inputs/{DIGEST}"
SPACED = f"/tmp/Hermes Data/cache/documents/native-inputs/{DIGEST}"

NOTES = (
    "[It is saved at: {}. Its text is not inlined here.]",
    "[The user sent a document: 'x'. It is saved at: {}. Its text is not inlined here (it's a binary format).]",
    "[The user sent a text document: 'x'. It is saved at: {}. Its content is not inlined here.]",
    "[The user sent a text document: 'x'. The file is also saved at: {}]",
    "[Audio attached at: {} | 0:12]",
    "[Shared attachment] file: {}\nnext line",
    "[If you need a closer look, use vision_analyze with image_url: {} ~]",
)
QUOTED = ('open "{}" now', "open '{}' now", "open `{}` now", '{{"path": \\"{}\\"}}')

NAMES = (  # none is ``report``, the one retained name; most begin with it
    "x.pdf", "x", "report.pdf", "report final", "report final.pdf", "report. final.pdf", "report. final",
    "report.. final.pdf", "report 2. b. c.pdf", "report, final.pdf", "report (1).pdf", "report - copy.pdf",
    "report v1.2 final.tar.gz", "report. it's here.pdf", "report and notes.txt", "report. Its", "report. Do.pdf",
    "reporting.pdf", "my report.pdf", "my report", "v1. final.pdf", "a.b.c", "report native-inputs", "r\u00e9sum\u00e9 final.pdf",
)


def _copy(text, *retained):
    return without_gone_files(text, lambda _path: False, lambda _digest: retained)


@pytest.mark.parametrize("folder", (FOLDER, SPACED), ids=("plain", "spaced"))
@pytest.mark.parametrize("name", NAMES)
def test_a_note_and_quotes_say_where_the_name_ends(name, folder):
    for shape in (*NOTES, *(q for q in QUOTED if not ("'" in name and "'" in q))):
        text = shape.format(f"{folder}/{name}")
        assert _copy(text, "report") == shape.format(FILE_GONE)
        assert _copy(text, "report", name) == text


@pytest.mark.parametrize("name", NAMES)
def test_in_free_text_a_kept_name_that_begins_the_text_is_the_name(name):
    text = f"see {FOLDER}/{name} please"
    assert _copy(text, name) == text
    assert _copy(f"see {FOLDER}/report {name}", "report") == f"see {FOLDER}/report {name}"
    assert _copy(f"see {FOLDER}/gone.pdf {name}", "report") == f"see {FILE_GONE} {name}"


@pytest.mark.parametrize("other", ("backup!", "backup-", "old_", "a,", "x=", "(1)", "a:", "\u00e9"))
def test_a_folder_whose_name_only_ends_like_ours_is_left_alone(other):
    for shape in ("see {}", *NOTES, *QUOTED):
        for marker in (f"native-inputs/{DIGEST}/x.pdf", "spillover/x.txt", "cache/pruned/x.json"):
            text = shape.format(f"/tmp/{other}{marker}")
            assert _copy(text) == text


@pytest.mark.parametrize("shape", (*NOTES, *QUOTED))
def test_a_spaced_folder_that_ends_like_ours_is_left_alone_where_the_path_is_delimited(shape):
    text = shape.format(f"/tmp/old native-inputs/{DIGEST}/x.pdf")
    assert _copy(text) == text


def test_the_reviewers_repros_word_for_word():
    text = "see /tmp/backup!native-inputs/" + "a" * 64 + "/x.pdf"  # 28954ca5d146
    assert without_gone_files(text, lambda _: False, lambda _: []) == text
    path = f"/tmp/Hermes Data/cache/documents/native-inputs/{DIGEST}/report final.pdf"  # 5f47a97d121c
    assert _copy(f'open "{path}"', "report") == f'open "{FILE_GONE}"'
    path = f"{FOLDER}/report. final.pdf"  # cc232aba3a64, its second example
    assert _copy(f"[It is saved at: {path}. Its text is not inlined here.]", "report") == (
        f"[It is saved at: {FILE_GONE}. Its text is not inlined here.]")


def test_two_paths_in_one_line_are_two_paths():
    one, two = f"{SPACED}/report final.pdf", f"{FOLDER}/b.png"
    for text in ('"{}" and "{}"', "'{}','{}'", "[The user attached an image. It is saved at: {}. Its content is not inlined "
                 "here: look at it yourself with vision_analyze using image_url: {} instead of asking the user.]"):
        assert _copy(text.format(one, two), "report", "b.png") == text.format(FILE_GONE, two)
        assert _copy(text.format(two, one), "report", "b.png") == text.format(two, FILE_GONE)
    command = f'run "/bin/cat {FOLDER}/x.pdf"'
    assert _copy(command) == f'run "/bin/cat {FILE_GONE}"'
