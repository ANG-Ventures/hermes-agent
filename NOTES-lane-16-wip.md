# Lane 16 (media) WIP, card t_88e86c34. PARKED by operator 2026-12-23. Not the final lane commit.

Plain commit on 3307790714c3. Files are taken from the staged merge with 8868ca718caa (fingerprint cfc9b604 matched).
The final branch `parity/s3/lane-16` does not exist yet. Delete this NOTES file from it.

## Files done: all 20 lane files resolved
No markers, all parse. Every fork-only and upstream-only name was compared with both sides; the only names gone are three
`TestElementTokenAttachment` cases in tests/tools/test_computer_use.py (class dropped because upstream moved it to
test_computer_use_window_elements.py). STILL TO CHECK: that each of those three cases has an equivalent there:
index_kept_when_schema_accepts_both, index_stripped_when_schema_is_token_only, refused_when_token_only_schema_has_no_token_for_index.

## Other files changed (7)
- broken_test_importers: tests/gateway/test_voice_stt_provider_envelopes.py (new module paths, "Mistral Voxtral" wording)
- tests of fork names in my files: test_crash_backoff.py, test_host_cap.py (now use resolve_server/start_edit_check),
  test_fal_param_coercion.py (mock gained iter_events), test_rail_preflight.py (bots.desktop, approval.context, device_task arg)
- tests/speech/test_transcription_tools.py: new upstream file, no fork copy. One Mistral case changed: the fork envelope hides
  the response body, upstream shows it. The manifest does not give it to a lane; list it under extra_edits.
- tests/tools/test_vision_path_alias_args.py: new, covers path aliases (#314)

moved_functions: LSPService.enabled_for -> resolve_server(...).runnable; _mark_broken_for_file -> _detach_broken /
_mark_broken_for_file_async. Registry row 83 (per-host cap) survives in manager.py and eventlog.py.

## Tests run (half-merged scaffold tree, msa2-4, one pytest process per file)
- Pass 1: 211 files that name my modules, 144 exit 0. Most reds were fork names missing from other lanes' scaffold files.
- Pass 2: 67 files (the reds plus the Mistral envelope test), with some missing fork names filled in, beside a control tree
  holding upstream's copy of my 20 files. Red in mine and not in control:
  - test_host_cap::test_config_default_cap_reaches_the_service: KeyError max_servers_per_host, hermes_cli/config_defaults.py (lane 03)
  - test_image_routing::test_profile_native_images_over_aux_vision_lifts_the_aux_rule: ProviderProfile field, providers/base.py (lane 20)
  - test_sdk_profile_services, test_webapp_socket_tickets: setup error on kanban_db_dispatch._RESPAWN_GUARD_*, seen in both
    trees with different counts; not a comparison
  The control does not clear files red in both trees.
- Pass 3: 69 files, STOPPED for the park. 16 finished, 14 exit 0; the two reds are test_host_cap (above) and
  test_auxiliary_client (2 failed, the same two as pass 2, also red in control).
- NOT verified: test_rail_preflight.py after its last edits (18 failed in pass 2, before them); test_voice_stt_provider_envelopes.py
  (10 setup errors in pass 2, `_STT_RETRY_DELAYS_S` missing from gateway/run_inbound_transcription.py, lane 04);
  the new test_vision_path_alias_args.py has never run; the edited assertion in test_host_cap ran only in pass 3.
- Ruff F,E9 before the last small fixes: one undefined name (Path in test_voice_mode.py, since fixed), the rest unused imports. Not rerun.

## Left
1. Finish pass 3 (at least test_rail_preflight, test_vision_path_alias_args, test_voice_stt_provider_envelopes and the lane's own test files); sort the reds.
2. Check the three element-token cases above.
3. Write docs/sync/review/ledger-20261222-s3/lane-16.md and lane-16.json (resolved, deleted, extra_edits, followups).
4. One commit on 3307790714c3, branch parity/s3/lane-16, push, hand off.

Workspace on msa2-4, if it survives: /Volumes/fleet-scratch/workspaces/default/t_88e86c34. `repo/` = staged merge plus scaffold fills
(never commit from it), `ctl/` = control tree, `l3.txt` = pass 3 list, `one.sh`/`runall.sh` = runner, `cmp.py`/`sig.py` = readers, `res*/` = logs.
