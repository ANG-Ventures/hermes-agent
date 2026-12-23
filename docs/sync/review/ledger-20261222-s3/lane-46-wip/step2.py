import re,subprocess,json
W='.github/workflows/'
lane=[x for x in json.load(open('../lanes.json'))['lanes'] if x['lane']=='46'][0]
exec(open('../resolve.py').read().split("for p in sys.argv[1:]")[0])
DG="(github.event_name != 'pull_request' || !github.event.pull_request.draft || vars.CI_RUN_ON_DRAFTS == '1')"
# redo files whose choices change
C[W+'sandbox-image.yml']={1:'o',2:"    if: >-\n      "+DG+" &&\n"+"      github.repository == 'NousResearch/hermes-agent' &&\n      (github.event_name != 'workflow_run' ||\n       (github.event.workflow_run.conclusion == 'success' &&\n        github.event.workflow_run.head_repository.full_name == github.repository &&\n        startsWith(github.event.workflow_run.display_title, 'Stable release ')))\n",3:'o'}
C[W+'stable-release-publication.yml']={1:"  # failed run needs this pass: it records a run green with auto-waived test legs (held for\n  # `release.py publish --accept-waived`) and reruns an infrastructure red once.\n"}
C[W+'install-e2e.yml']={
 2:lambda o,t:t.replace("""    if: >-
      inputs.windows-bundle-manifest != ''
      || inputs.macos-bundle-manifest != ''
      || contains(fromJSON('["bundled", "windows-bundled", "macos-bundled"]'), inputs.route)
""","""    if: >-
      github.event_name != 'pull_request'
      && (inputs.windows-bundle-manifest != ''
      || inputs.macos-bundle-manifest != ''
      || contains(fromJSON('["bundled", "windows-bundled", "macos-bundled"]'), inputs.route))
"""),
 3:lambda o,t:o.split('\n')[0]+'\n'+t.split('\n',1)[1],
 4:lambda o,t:o.split('\n')[0]+'\n'+t.split('\n',1)[1]}
C[W+'install-e2e-macos-run.yml']={2:lambda o,t:o+t}
C[W+'desktop-bundle-smoke.yml']={2:lambda o,t:o.split('\n')[0]+'\n'}
C[W+'windows-bundle-sdk.yml']={1:"        runner: [windows-latest, windows-11-arm]\n"}
OP="t_868e850a: public mirror load guard"
C[W+'windows-install-update-e2e.yml']={
 1:lambda o,t:t.replace("    runs-on: blacksmith-4vcpu-windows-2025\n    timeout-minutes: 45\n",
"""    # Fork: windows-latest, the 4-vCPU hosted runner; no Blacksmith Windows pool in this org.
    runs-on: windows-latest
    # Fork: the hosted runner is slower than the one measured above. install.ps1 alone took
    # 650-1212 s, and the slowest one-file leg (two installs) ran up to 1795 s over 159 green
    # runs. The per-file timeout below plus the cold setup (up to 565 s) stays under this wall,
    # so a stuck journey is killed and named before the job wall cancels it blind.
    timeout-minutes: 74
"""),
 3:"""          # Fork: twice the slowest measured one-file leg on the hosted runner (1795 s). A
          # test_crash_cells.py journey (install, two crash cells) is the unmeasured one here.
          HERMES_TEST_FILE_TIMEOUT: '3600'
          # A journey is one module-scoped fixture (install -> update -> turns) that runs BEFORE
          # its first cell can print, so pytest is silent for the whole walk. The fork's idle hang
          # detector (scripts/run_tests_parallel.py --idle-timeout; upstream has none on this job)
          # killed all six at 269 s (240 s, run 37081194693) and again at 1229 s (1200 s, run
          # 37094436303). Silence is not a hang signal here: the wall ceiling alone gates it.
          CI_TEST_IDLE_TIMEOUT: '3900'
"""}
for f in ['sandbox-image','stable-release-publication','install-e2e','install-e2e-macos-run','desktop-bundle-smoke','windows-bundle-sdk','windows-install-update-e2e']:
    p=W+f+'.yml'; subprocess.check_call(['git','checkout','-q','--conflict=diff3','--',p]); run(p)

PINS={ # upstream pin -> fork pin
 r'docker/setup-buildx-action@8d2750c\S+(\s+)# v3\b':r'docker/setup-buildx-action@f87e5991a6d7451dcb8d9637bfbc97413f497069\1# v4.4.1',
 r'docker/login-action@4907a6d\S+(\s+)# v4\.1\.0':r'docker/login-action@8aa5831fb8d48d8f76594c7ddde61ae58019f550\1# v4.8.0',
 r'actions/upload-artifact@043fb46\S+(\s+)# v7\.0\.1':r'actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9\1# v7.0.2',
 r'actions/download-artifact@3e5f45b\S+(\s+)# v8\.0\.1':r'actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333\1# v8.0.2',
 r'azure/login@f5d393a\S+(\s+)# v3\.0\.1':r'azure/login@a641126d1b8aa4d1fa005f4f92df94a3a4c4c906\1# v3.1.0',
 r'actions/setup-python@5fda3b9\S+(\s+)# v7\.0\.0':r'actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0\1# v7.1.0'}
LATEST={'docker','sandbox-image','stable-release-publication','install-e2e','install-e2e-red','install-e2e-run','install-e2e-macos-run','install-e2e-windows-run','windows-install-update-e2e','desktop-perf','canary-e2e'}
def sub(p,f):
    s=open(p,encoding='utf-8').read(); n=f(s); assert n!=s,p; open(p,'w',encoding='utf-8').write(n)
def rep(p,*prs):
    s=open(p,encoding='utf-8').read()
    for a,b in prs:
        assert s.count(a)==1,(p,s.count(a),a); s=s.replace(a,b)
    open(p,'w',encoding='utf-8').write(s)
for p in lane['files']+lane['extra_edits']:
    if not p.startswith(W): continue
    n=p[len(W):-4]; s=open(p,encoding='utf-8').read()
    for a,b in PINS.items(): s=re.sub(a,b,s)
    u='ubuntu-latest' if n in LATEST else 'ubuntu-24.04'
    s=re.sub(r'blacksmith-\d+vcpu-ubuntu-2404-arm','ubuntu-24.04-arm',s)
    if n in('deploy-site','deploy-docs-vercel'):
        s=re.sub(r'runs-on: blacksmith-\d+vcpu-ubuntu-2404',"runs-on: ${{ fromJSON(vars.CI_RUNNER_LABELS || '[\"ubuntu-latest\"]') }}",s)
    s=re.sub(r'blacksmith-\d+vcpu-ubuntu-2404',u,s)
    s=re.sub(r'blacksmith-\d+vcpu-macos-15','macos-15',s)
    s=re.sub(r'blacksmith-\d+vcpu-macos-latest','macos-latest',s)
    s=re.sub(r'blacksmith-\d+vcpu-windows-2025','windows-latest',s)
    s=re.sub(r'windows-latest-(32-arm-core|8-core-arm)','windows-11-arm',s)
    s=s.replace("|| 'windows-2025'","|| 'windows-latest'")
    open(p,'w',encoding='utf-8').write(s)
