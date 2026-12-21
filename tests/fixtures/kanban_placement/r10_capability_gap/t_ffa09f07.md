requires: none
Repo: ANG-Ventures/hermes-skills

Ace asked for this card (Discord message <discord-msg>): run the one test that settles whether page reads could move from paid Firecrawl cloud to self-hosted Firecrawl Local at the 2027 renewal.

BACKGROUND (read first): ~/.hermes/var/oneshot/notes-inbox/mining/out-firecrawl.md on the Studio (read it over the Studio lane: ssh -n studio 'cat PATH'). Its section 5 is the test design. Plan today: $990 a year prepaid to 2027-10-09; about 74% of credits go to search, which Local cannot do; this test is about page reads (scrape) only.

DO
1. Get about 200 recent real scrape URLs. The Firecrawl dashboard Activity Logs CSV export is the source; our agent logs record counts, not URLs. If the export needs a signed-in browser you do not have, stop and hand back exactly what is needed; do not invent a URL sample.
2. Run Firecrawl Local per https://docs.firecrawl.dev/quickstarts/firecrawl-local in a throwaway container on your pool host with FIRECRAWL_CLOUD=off, so nothing falls back to cloud and no credits are spent. Run the external-code-ingest audit (skill external-code-ingest-audit) on what you install first. Do not install anything on the Studio.
3. Replay the same URLs through Local, and fetch the cloud result for the same URLs only from the cached export if it is there; do not spend cloud credits re-scraping.
4. Grade each on real content: a marker string you expect on that page is present and the page is not a challenge or block page. Never grade on HTTP 200.

REPORT (in the handback): local pass rate, share that would have fallen back to cloud, content length and quality difference against cloud where known, latency, the list of sites Local failed on grouped by reason, and the egress address the fetches left from. Decision rule is already set: 90% or better with equal quality means page reads can move local at renewal; below about 80% closes the question. State which side it landed and add a standing verdict row to skill third-party-tool-adopt-vs-mine by PR.

RAILS: no config change to the fleet web tools, no new subscription, tear the container down at the end.
Test command: none (measurement card; the report table is the deliverable)
