Read-only replay and measurement scripts for card t_0a6c1817 (PR ANG-Ventures/hermes-agent#850). Not for merge.
No query or fact text is stored here; the replay data stayed on ace-media /srv/ci/scratch/t_0a6c1817.
Order: t0a6_unreadable.py (finding b); t0a6_replay_pull.py; t0a6_mk_recover.py + t0a6_query_recover.py; t0a6_titles.py; t0a6_match.py; t0a6_replay.py; t0a6_packet.py; grading (grader_prompt_head.md, grader1_out.txt, grader2_out.txt); t0a6_grades.py.
Round 2 (after Prism 5baf15957cae): t0a6_next.py finds the receiving turn; replay rechecks facts against it; grades grader1_r2.txt / grader2_r2.txt with grader_prompt_head2.md. grader1_out.txt / grader2_out.txt are round 1 (graded against the searched turn).
Round 3 (after Prism 2bd2a2a930a4): replay rerun; t0a6_carry.py carries round-2 grades to the 10 unchanged items (grader1_r3.txt / grader2_r3.txt).
