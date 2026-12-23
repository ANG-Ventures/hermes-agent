import sys; sys.path.insert(0,'..')
import shutil
from res import resolve
from cs import hunks
p='../jobs_w.py'; shutil.copy('../jobs_m.py',p)
n=len(hunks(p)[1])
P=['o']*n
def h1(h):
    o=h['o']; return h['t'][:3]+o
P[0]=h1
P[2]=lambda h:h['o'][:h['o'].index('def _normalize_job_optional_text(')]
P[3]='ot'
P[4]=lambda h:h['t'][:4]+h['o'][:-4]+['            **({SKIP_MISSED_ON_RESUME: True} if skip_missed else {}),']+h['o'][-4+0:][-2:]
P[5]=lambda h:h['t'][:1]+h['o']
P[6]=lambda h:h['t'][:1]+h['o'][1:]
P[7]=lambda h:h['t'][:2]+h['o']
P[9]='ot'
P[10]=lambda h:['        from cron.occurrences import redelivered_occurrence_taken']+h['o']
P[11]=lambda h:h['t'][:2]+h['o']
resolve(p,P); shutil.copy(p,'cron/jobs.py')
