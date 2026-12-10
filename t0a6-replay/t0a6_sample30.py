"""t_0a6c1817 replay: re-identify the 30 searches graded on t_bee69836 (comment 589199 per-item list: first words +
router page) among the recovered candidates. Writes sample30.json (event id -> query, Qnn, t_bee69836 grades)."""
import json, math, re
D = "/srv/ci/scratch/t_0a6c1817"
pull = json.load(open(D + "/pull.json"))
rec = json.load(open(D + "/recover.json"))
lines = [l for l in open(D + "/mcplog.txt").read().splitlines() if l.startswith("[")]
mcp = sorted([m for m in json.loads(lines[0]) if m["agent"] == "rail-prod" and m["op"] == "search"], key=lambda m: m["ts"])
CUT = 1796869140  # 2026-12-10 02:19Z, end of the t_bee69836 window

ITEMS = [  # (Q, first words, page key, G1, G2)  from comment 589199
    (1, "<link> <link> did we handle alerts", "daemonarchy", "R", "R"),
    (2, "child surfaced t_96256a69", "daemonarchy", "N", "N"),
    (3, "A background fan-out unit", "frigate", "N", "N"),
    (4, "[The user sent an image", "pipecat-track-b", "R", "NEEDED"),
    (5, "<link>", "daemonarchy", "N", "R"),
    (6, "Why are CI runners backed up", "cpu", "NEEDED", "NEEDED"),
    (7, "child surfaced t_456891c1", "person-ace", "R", "R"),
    (8, "child surfaced t_cd4b32dd", "ace-media-homelab", "R", "R"),
    (9, "[The user sent an image", "capture-journal/2026-12-05-11", "R", "R"),
    (10, "<link>", "daemonarchy", "N", "R"),
    (11, "So is there two bags of", "capture-journal/2026-10-26-09", "R", "R"),
    (12, "Oh man, that would really suck", "nexus-pc", "N", "N"),
    (13, "<link>", "daemonarchy", "N", "R"),
    (14, "Handle this kanban card event per", "daemonarchy", "N", "R"),
    (15, "child surfaced t_24513a3b", "capture-journal/2026-09-05-01", "N", "N"),
    (16, "1. Pramiracetam powder: 6 kg", "capture-journal/2026-10-26-08", "R", "NEEDED"),
    (17, "work kanban task t_73067e02", "thunderbolt", "N", "N"),
    (18, "Goal: The software factory (Linear FAC", "service-github", "R", "NEEDED"),
    (19, "also what do these go for?", "capture-journal/2026-10-28-02", "N", "N"),
    (20, "child surfaced t_4e6d8eba", "capture-journal/2026-12-05-03", "N", "N"),
    (21, "[Replying to your previous message: Echo", "capture-journal/2026-09-23-01", "R", "R"),
    (22, ">About $300 of it is still", "skill-domain-personal", "R", "NEEDED"),
    (23, "Hey, the Starlink call went great", "starlink", "R", "NEEDED"),
    (24, "[Replying to your previous message: No.", "service-google-gemini", "N", "R"),
    (25, "Hey, so we have another order", "capture-journal/2026-10-28-07", "R", "NEEDED"),
    (26, "A background fan-out unit", "daemonarchy", "N", "N"),
    (27, ">33 open. what are these", "open", "N", "NEEDED"),
    (28, "So i am starting to think", "capture-journal/2026-12-05-03", "R", "R"),
    (29, "Goal: The upstream extract-taste issue", "kimi", "N", "N"),
    (30, ">Six 2025 entries have no invoice", "amazon", "N", "R"),
]
URL = re.compile(r"(<)?https?://\S+?(>)?(?=\s|$)")


def norm(t):
    return " ".join(URL.sub("<link>", t).split()).lower()


def bucket(q):
    return int(math.ceil(len(json.dumps({"query": q, "limit": 3}).encode()) / 1024.0) * 1024)


if __name__ == "__main__":
    out, report = {}, []
    used = set()
    for q, words, key, g1, g2 in ITEMS:
        w = norm(words)
        hits = []
        for e in pull["events"]:
            if e["client"] != "rail-prod" or e["ts"] > CUT or e["id"] in used:
                continue
            if not any(p["router"] and key in p["slug"] for p in (e["pages"] or [])):
                continue
            near = min(mcp, key=lambda m: abs(m["ts"] - e["ts"]))
            start = near["ts"] - near["lat"] / 1000.0
            texts = set()
            for src in ("log", "db"):
                for x in rec[e["id"]][src]:
                    s_gap = start - (e["ts"] - x["gap"])
                    if -1.0 <= s_gap <= 8 and norm(x["text"]).startswith(w):
                        texts.add(x["text"])
            if w == "<link>":  # Q05/10/13: the whole query is one link
                texts = {t for t in texts if norm(t) == "<link>"}
            for t in texts:
                hits.append((e["id"], t, bucket(t) == near["bytes"]))
        fit = [h for h in hits if h[2]] or hits
        ids = sorted({h[0] for h in fit})
        report.append((q, len(ids)))
        if ids:
            eid = ids[0]
            used.add(eid)
            t = sorted({h[1] for h in fit if h[0] == eid})[0]
            out[eid] = {"Q": q, "query": t, "g1_prev": g1, "g2_prev": g2, "page_key": key, "n_candidates": len(ids)}
    json.dump(out, open(D + "/sample30.json", "w"))
    print("identified", len(out), "of 30;", "per Q (events matching):", report)
