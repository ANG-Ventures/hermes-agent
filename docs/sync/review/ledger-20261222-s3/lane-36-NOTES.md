# Lane 36 WIP notes (card t_facccf29, parked on the operator's order 2026-12-23)

Base 3307790714c3. This commit holds the lane's full content, not a partial one.

Files done: all 17 lane files (list `resolved` in lane-36.json), 9 extra test files (`extra_edits`), ledger lane-36.md/.json.
Files left: none.

Tests run (msa2-3, staged merge with scaffold and stand-ins; results and blocked tests by lane are in lane-36.md):
- wide set: 1324 passed, 24 failed, 2 errors, 1 xfailed. One failure was this lane's (haiku-5 stale row), fixed after that run.
- after the fix, six metadata files: 289 passed, 1 failed (blocked by lane 20).
- not run: the wide set again after the fix; nothing was run from this branch checkout itself (only py_compile there).

Left for the next run:
1. Optional: rerun the wide set once after the haiku-5 fix (needs the scaffold; see the brief).
2. Read `git show --stat`, delete this NOTES file, and deliver as ONE commit on 3307790714c3 to `parity/s3/lane-36`
   (not pushed yet). Subject must contain t_facccf29.
3. Hand back with the five FOLLOWUPs and the one OPERATOR-DECISION from lane-36.md.
