"""Test scaffold: upstream side everywhere, then overlay other lanes' WIP branches that keep the imports working."""
import json, os, re, subprocess
from concurrent.futures import ThreadPoolExecutor

g = lambda *a: subprocess.run(['git', *a], capture_output=True)
B = '3307790714c3'
W = '/Volumes/fleet-scratch/workspaces/default/t_2f5d4cfa'
mine = [l for l in json.load(open('../lanes.json'))['lanes'] if l['lane'] == '19'][0]['files'] + [
    'cron/extra_fire.py', 'cron/script_findings.py', 'tests/cron/test_lifecycle_guard_interpreter_mentions.py',
    'tests/cron/test_lifecycle_guard_reader_process.py']
unm = {l.split('\t')[1] for l in g('ls-files', '-u').stdout.decode().splitlines()}
idx = set(g('ls-files').stdout.decode().splitlines())


def files(r):
    o = []
    for l in g('diff', '--name-status', '--no-renames', B, r).stdout.decode().splitlines():
        st, p = l.split('\t', 1)
        if p.startswith('docs/') or 'wip' in p.lower() or p in mine:
            continue
        t = None if st == 'D' else g('show', f'{r}:{p}').stdout
        if t and re.search(rb'^(<<<<<<< |>>>>>>> |\|\|\|\|\|\|\| )', t, re.M):
            continue
        o.append((p, t))
    return o


def put(p, t):
    if t is None:
        if os.path.exists(p):
            os.remove(p)
    else:
        os.makedirs(os.path.dirname(p) or '.', exist_ok=True)
        open(p, 'wb').write(t)


refs = {re.search(r'lane-(\d+)', r).group(1): r for r in
        g('for-each-ref', '--format=%(refname:short)', 'refs/remotes/origin/parity/s3').stdout.decode().split()}
del refs['00'], refs['19']
F = {n: files(r) for n, r in refs.items()}
for n in F:
    for p, _ in F[n]:
        if p in unm:
            continue
        if p in idx:
            subprocess.run(['git', 'checkout-index', '-f', '--', p])
        elif os.path.exists(p):
            os.remove(p)
g('fetch', '-q', 'origin', 'parity/s3/lane-00-prepass')
subprocess.run(['bash', '../scaffold.sh', '19'], check=True)
MODS = ('run_agent cron.scheduler gateway.run gateway.session_cron hermes_cli.kanban_db hermes_cli.main '
        'tools.terminal_tool approval.gate tools.cronjob_tools agent.shell_hooks model_tools hermes_cli.cron '
        'hermes_cli.web_server hermes_cli.gateway tools.process_registry hermes_cli.kanban_identity '
        'cron.script_runner cron.store_pair tests.conftest hermes_state hermes_cli.backup').split()
env = {k: v for k, v in os.environ.items() if k != 'HERMES_HOME'} | {'HOME': W + '/tmp/h'}


def imp():
    f = lambda m: (m, subprocess.run(['.venv/bin/python', '-c', f'import {m}'], env=env, capture_output=True))
    with ThreadPoolExecutor(6) as e:
        r = list(e.map(f, MODS))
    return {m: (x.stderr.decode().strip().splitlines() or ['?'])[-1][:150] for m, x in r if x.returncode}


bad = imp()
print('base bad', bad, flush=True)
first = '30 34 13 02 04 26 21 05 12 32 09'.split()
kept = []
for n in first + sorted(set(F) - set(first)):
    if n not in F:
        continue
    save = [(p, open(p, 'rb').read() if os.path.exists(p) else None) for p, _ in F[n]]
    for p, t in F[n]:
        put(p, t)
    nb = imp()
    if set(nb) - set(bad):
        print(n, 'REVERT', {k: v for k, v in nb.items() if k not in bad}, flush=True)
        for p, t in save:
            put(p, t)
    else:
        bad = nb
        kept.append(n)
        print(n, 'kept', flush=True)
print('kept', kept, 'bad', bad)
