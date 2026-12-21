requires: none
Repo: ANG-Ventures/hermes-home

Fix the flaky retry test in scripts/tests/test_fleet_cap.py and open a PR. The PAT lives in `github-login`;
this is API and terminal work only. Do NOT open a browser: your host has none. Read the skills
coding-guardrails and test-driven-development first.
Test command: python3 -m pytest scripts/tests/test_fleet_cap.py -q
