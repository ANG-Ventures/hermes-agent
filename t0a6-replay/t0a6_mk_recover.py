import json, sys
D = "/srv/ci/scratch/t_0a6c1817"
d = json.load(open(D + "/pull.json"))
ev = [{"id": e["id"], "ts": e["ts"]} for e in d["events"]]
s = open("/Volumes/fleet-scratch/workspaces/default/t_0a6c1817/t0a6_query_recover.py").read().replace("EVENTS_JSON", json.dumps(ev))
open(D + "/recover_run.py", "w").write(s)
print(len(ev))
