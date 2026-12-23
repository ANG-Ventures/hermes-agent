import json,sys
d=json.load(open('/Volumes/fleet-scratch/workspaces/default/t_35cc7b7f/s3/LANES-20261222-s3.json'))
for p in sys.argv[1:]:
    r=[(l['lane'],k) for l in d['lanes'] for k in('files','extra_edits') if p in l.get(k,[])]
    if p in d['lane_00'].get('resolved',[]): r.append('lane00')
    print(p,r or 'UNOWNED')
