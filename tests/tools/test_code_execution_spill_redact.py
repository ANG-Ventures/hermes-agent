"""execute_code's full-output spill files carry the same redaction as the inline result (t_7016c629).

The spill is paged back with read_file, which skips the output redactor, so a secret in the
omitted middle of a large result must be masked before the file is readable.
"""

import json
from unittest.mock import patch

import pytest

from tools import code_execution_tool
from tools.code_execution_tool import _clean_output

_SECRET = "sk-" + "a" * 40
_CARD = "4532" + "0151" + "1283" + "0366"  # Luhn-valid, not a published sample number
_TEXT = "x" * 30000 + "\nAPI_KEY=" + _SECRET + "\n" + "x" * 30000


def _spill(meta):
    with open(meta["stdout_spill_path"], encoding="utf-8-sig") as f:
        return f.read()


def test_secret_in_omitted_middle_is_redacted_in_spill():
    inline, meta = _clean_output(_TEXT)
    assert meta["stdout_truncated"]
    assert "sk-aaaa" not in _spill(meta)
    assert "sk-aaaa" not in inline


def test_inline_preview_and_byte_counts_unchanged():
    inline, meta = _clean_output(_TEXT)
    clean = code_execution_tool._sanitize_output_text(_TEXT)  # upstream redacts before the cap: counts are the clean text's
    raw_inline, _ = code_execution_tool._truncate_stdout_text(clean)
    assert inline == raw_inline  # the secret sits in the omitted middle; head/tail are all "x"
    total = len(clean.encode("utf-8"))
    assert meta["stdout_bytes_total"] == total
    assert meta["stdout_bytes_omitted"] == total - code_execution_tool.MAX_STDOUT_BYTES
    assert f"{total:,} total" in inline


def test_spill_without_secret_is_byte_identical():
    text = "".join(f"line {i:06d} plain output\n" for i in range(4000))
    _, meta = _clean_output(text)
    with open(meta["stdout_spill_path"], "rb") as f:
        assert f.read() == text.encode("utf-8")


def test_secret_straddling_the_spill_cap_is_redacted(monkeypatch):
    """A PEM key cut by the spill cap is still masked in the capped file."""
    monkeypatch.setattr(code_execution_tool, "MAX_SPILLED_STDOUT_BYTES", 60_000)
    body_line = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7" + "Q" * 12
    pem = ("-----BEGIN " + "PRIVATE KEY-----\n" + (body_line + "\n") * 8 + "-----END PRIVATE KEY-----\n")
    text = "x" * 59_800 + "\n" + pem + "x" * 1000  # the cap falls inside the key body
    _, meta = _clean_output(text)
    body = _spill(meta)
    assert "MIIEvQIBADAN" not in body and "spill capped at 60,000 bytes" in body


@pytest.fixture
def _local_kernel(monkeypatch):
    from tools.code_kernel import shutdown_all_kernels
    monkeypatch.setenv("TERMINAL_ENV", "local")
    shutdown_all_kernels()
    with patch("tools.code_execution_tool._load_config", return_value={"mode": "strict", "timeout": 60}):
        yield
    shutdown_all_kernels()


def test_session_kernel_spill_is_redacted(_local_kernel):
    code = f"print('x' * 3_000_000)\nprint('API_KEY={_SECRET}')\nprint('y' * 3_000_000)"
    result = json.loads(code_execution_tool.execute_code(code, task_id="spill-redact-test"))
    assert result["status"] == "success", result.get("error")
    path = result["stdout_spill_path"]
    with open(path, encoding="utf-8-sig") as f:
        body = f.read()
    assert "x" * 1000 in body and "sk-aaaa" not in body


def test_card_number_in_omitted_middle_is_masked_in_spill():
    """The inline result gets the card mask at transcript entry; read_file of the spill is exempt from it."""
    _, meta = _clean_output("x" * 30000 + "\nvisa " + _CARD + "\n" + "x" * 30000)
    assert _CARD not in _spill(meta)


def test_db_password_whose_delimiter_sits_past_the_spill_cap_is_not_written(monkeypatch):
    """Prism 78b992e035d6: the cap lands right before the URL's '@', which the DB-URL rule needs."""
    monkeypatch.setattr(code_execution_tool, "MAX_SPILLED_STDOUT_BYTES", 60_000)
    url = "postgresql://demo:" + "fixture-password" + "@db.example/test"
    filler = "".join(f"filler {i:05d}\n" for i in range(6000))[:60_000 - url.index("@")]
    text = filler + url + "\n" + "z" * 31_000
    assert text.index("@db.example") == 60_000
    inline, meta = _clean_output(text)
    body = _spill(meta)
    assert "fixture-password" not in body and "fixture-password" not in inline
    assert "spill capped at 60,000 bytes" in body


def test_capped_spill_ends_at_a_full_line(monkeypatch):
    monkeypatch.setattr(code_execution_tool, "MAX_SPILLED_STDOUT_BYTES", 60_000)
    text = "".join(f"row {i:06d} value\n" for i in range(10_000))
    body = _spill(_clean_output(text)[1])
    head, marker = body.split("\n\n[... spill capped", 1)
    assert text.startswith(head) and head.endswith("value\n") and len(head) <= 60_000


def test_cell_spill_ignores_a_path_that_is_not_this_cells_spill(tmp_path):
    """Prism d895d9b0ce4a: a reply naming another file must not read, rewrite or remove it."""
    from tools.code_kernel import _sanitize_cell_spill
    kdir = tmp_path / "kernel"
    kdir.mkdir()
    other = tmp_path / "unrelated.bin"
    other.write_bytes(b"\xff")

    class _K:
        tmpdir = str(kdir)
        execution_count = 3

    assert _sanitize_cell_spill(_K(), str(other)) == ""
    assert other.read_bytes() == b"\xff"
    # A symlink at the expected name is not followed, and its target is left alone.
    link = kdir / "cell_000003_stdout.txt"
    link.symlink_to(other)
    assert _sanitize_cell_spill(_K(), str(link)) == ""
    assert other.read_bytes() == b"\xff"
    link.unlink()
    link.write_text("API_KEY=" + _SECRET + "\n", encoding="utf-8")
    published = _sanitize_cell_spill(_K(), str(link))
    assert published and published != str(link) and not link.exists()  # republished; the raw copy is gone
    with open(published, encoding="utf-8-sig") as f:
        assert "sk-aaaa" not in f.read()


def test_capped_single_line_spill_keeps_the_capped_head(monkeypatch):
    """Prism 78b992e035d6 (round 2): one line longer than the cap must not spill an empty body."""
    monkeypatch.setattr(code_execution_tool, "MAX_SPILLED_STDOUT_BYTES", 60_000)
    body = _spill(_clean_output("x" * 100_000)[1])
    head, _ = body.split("\n\n[... spill capped", 1)
    assert head == "x" * 60_000


def test_cell_spill_keeps_line_endings_byte_for_byte(tmp_path, monkeypatch):
    """Prism 5cec4fe075de: no newline translation at the runner-to-host boundary. The redactor sees
    the cell's CRLF as printed (so a registered CRLF value matches) and the published copy keeps it."""
    from tools.code_kernel import _sanitize_cell_spill
    seen = []
    real = code_execution_tool._redact_spill_text
    monkeypatch.setattr(code_execution_tool, "_redact_spill_text", lambda t: seen.append(t) or real(t))

    class _K:
        tmpdir = str(tmp_path)
        execution_count = 1

    spill = tmp_path / "cell_000001_stdout.txt"
    spill.write_bytes(b"first\r\nsecond\nthird\r\n")
    published = _sanitize_cell_spill(_K(), str(spill))
    assert seen == ["first\r\nsecond\nthird\r\n"]
    with open(published, "rb") as f:
        assert f.read() == b"first\r\nsecond\nthird\r\n"


def test_session_kernel_spill_masks_a_registered_crlf_vault_value(_local_kernel):
    """Prism 5cec4fe075de repro: a CRLF vault value printed past the runner's capture cap."""
    from agent.redact import clear_vault_redaction_values, register_vault_redaction_value
    register_vault_redaction_value("opaque-first\r\nopaque-second")
    try:
        code = "import sys\nsys.stdout.write('f' * 1_100_000 + 'opaque-first\\r\\nopaque-second\\n')"
        result = json.loads(code_execution_tool.execute_code(code, task_id="spill-redact-crlf"))
        assert result["status"] == "success", result.get("error")
        with open(result["stdout_spill_path"], "rb") as f:
            body = f.read()
        assert b"f" * 1000 in body
        assert b"opaque-first" not in body and b"opaque-second" not in body
    finally:
        clear_vault_redaction_values()


def test_single_line_longer_than_the_redaction_window_is_withheld(monkeypatch):
    """Prism 78b992e035d6 (round 3): the PAN that masks a labelled CVC sits past the redactor's
    window on the same line, so the line's head is not written."""
    monkeypatch.setattr(code_execution_tool, "MAX_SPILLED_STDOUT_BYTES", 60_000)
    window = 60_000 + code_execution_tool._SPILL_REDACT_LOOKAHEAD
    text = "x" * 1000 + " cvv=321 " + "y" * window + " " + _CARD
    body = _spill(_clean_output(text)[1])
    assert "cvv=321" not in body and _CARD not in body
    assert "spill capped at 60,000 bytes" in body
