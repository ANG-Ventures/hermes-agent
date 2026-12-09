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
    with open(meta["stdout_spill_path"], encoding="utf-8") as f:
        return f.read()


def test_secret_in_omitted_middle_is_redacted_in_spill():
    inline, meta = _clean_output(_TEXT)
    assert meta["stdout_truncated"]
    assert "sk-aaaa" not in _spill(meta)
    assert "sk-aaaa" not in inline


def test_inline_preview_and_byte_counts_unchanged():
    inline, meta = _clean_output(_TEXT)
    raw_inline, _ = code_execution_tool._truncate_stdout_text(_TEXT)
    assert inline == raw_inline  # the secret sits in the omitted middle; head/tail are all "x"
    total = len(_TEXT.encode("utf-8"))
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
    pem = ("-----BEGIN PRIVATE KEY-----\n" + (body_line + "\n") * 8 + "-----END PRIVATE KEY-----\n")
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
    with open(path, encoding="utf-8") as f:
        body = f.read()
    assert "x" * 1000 in body and "sk-aaaa" not in body


def test_card_number_in_omitted_middle_is_masked_in_spill():
    """The inline result gets the card mask at transcript entry; read_file of the spill is exempt from it."""
    _, meta = _clean_output("x" * 30000 + "\nvisa " + _CARD + "\n" + "x" * 30000)
    assert _CARD not in _spill(meta)
