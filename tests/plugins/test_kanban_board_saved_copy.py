"""The board page's saved copy, its marks, and one request per load (t_1c3c0f20)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
@pytest.mark.parametrize("case", [
    "one_request_per_load",
    "saved_copy_shows_at_once_and_is_marked",
    "copy_is_of_one_user_and_one_board",
    "failed_refresh_keeps_the_mark",
    "sign_out_wipes_the_copy",
    "actions_wait_for_the_server_board",
    "no_copy_without_a_sign_in",
    "copy_is_of_one_dashboard",
    "copy_that_never_fits_leaves_the_others",
    "selection_from_an_old_board_is_checked",
    "card_is_checked_again_after_the_question",
    "card_is_checked_again_after_archive_instead",
    "card_is_checked_again_after_the_prompt",
    "open_card_is_checked_again_after_its_questions",
    "open_card_shows_why_a_save_was_refused",
    "editor_closes_only_after_a_save_that_worked",
    "escape_cancels_a_one_line_editor_only",
    "escape_keeps_a_description_being_edited",
    "escape_keeps_a_half_written_comment",
    "escape_closes_the_panel_with_nothing_open",
    "held_escape_cancels_the_editor_only",
    "click_beside_the_panel_keeps_text_being_edited",
    "editor_starts_from_the_newest_card_and_keeps_newer_text",
    "each_card_has_its_own_panel",
    "only_the_newest_save_shows_its_refusal",
    "open_card_that_a_filter_hides_is_checked_too",
    "only_the_newest_request_answers",
    "late_write_leaves_the_new_board_alone",
    "hidden_card_is_checked_too",
    "forms_wait_for_the_board_settings",
    "forms_start_from_the_board_settings",
    "undrawn_card_can_be_found_focused_and_dragged",
])
def test_saved_copy(case):
    probe = ROOT / "tests/plugins/fixtures/kanban_saved_copy_probe.js"
    bundle = ROOT / "plugins/kanban/dashboard/dist/index.js"
    r = subprocess.run(["node", str(probe), str(bundle), case], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "PASS" in r.stdout, r.stdout + r.stderr
