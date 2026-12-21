requires: none
Repo: ANG-Ventures/hermes-skills

Ace asked for this card (Discord message <discord-msg>): work out what is wrong with Google Lens for agents and fix it, so reverse image search stops being a papercut.

WHAT HAPPENED (2026-12-21, read the worker transcript on the Studio over its lane: ~/.hermes/cache/delegation/live/deleg_61d121d3/task-0.log): a worker needed to reverse-search six local screenshots. Google Lens returned HTTP 403 on both upload attempts. Yandex visual search worked when the image was served from a temporary local web page, but identified only one of six. The worker saved its Yandex method as a local skill at ~/.hermes/skills/reverse-image-search-local-file on the Studio.

DO
1. Reproduce and attribute the Lens 403: which request fails (the upload POST, the results page, a consent or sign-in wall), from which browser lane and which egress address, with the response body. Try in this order and record each: the plain fleet browser, a signed-in Google identity container (skills fleet-browser-identity-ops and google-login; read-only lease), the uploadbyurl form with a publicly reachable image URL (skill doc-share or here.now can host a throwaway image; never use an image of a person or a private document for the test), and a different egress lane (skill egress-lanes).
2. Measure alternatives on the SAME six test images and a control set of 6 product photos whose source page you know: Google Lens (whichever route works), Bing visual search, Yandex, TinEye, and Google Cloud Vision web detection through an API key if the fleet already holds one (check 1Password by name through op-index; do not create a paid account). Score: exact source page found, yes or no, per image.
3. Ship the winner as the fleet skill: move reverse-image-search-local-file out of the Studio's local tree into hermes-skills by PR (run skill-hygiene first), with one script that takes a local file and prints candidate source pages from the best route, falling back in measured order, and an offline test for its parsers on saved result pages.

RAILS: read-only on every Google account (no settings changes, no uploads of private images). No new paid service. If Lens only works signed in, say which identity and what it exposes (uploads land in that account's Lens history), and let Apollo rule before making it the default.
Test command: the skill's own offline parser test (name it in the handback)
