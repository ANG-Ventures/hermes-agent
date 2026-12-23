set -eu
W=/Volumes/fleet-scratch/workspaces/default/t_73425a23
cd "$W/tt"
python3 - "$1" > /tmp/t73_scaffold_ok <<'PY'
import re,sys
b=open('/Volumes/fleet-scratch/workspaces/default/t_73425a23/brief.md').read()
i=b.index("    import json, os, subprocess\n"); j=b.index("\n    PY\n",i)
open('/Volumes/fleet-scratch/workspaces/default/t_73425a23/scaffold_body.py','w').write("\n".join(l[4:] for l in b[i:j].split("\n"))+"\n")
PY
git show 8bab25f607:docs/sync/review/LANES-20261222-s3.json > "$(git rev-parse --git-dir)/lanes.json"
sed -i 's/FETCH_HEAD:/8bab25f607:/' ../scaffold_body.py
LANE="$1" python3 ../scaffold_body.py
