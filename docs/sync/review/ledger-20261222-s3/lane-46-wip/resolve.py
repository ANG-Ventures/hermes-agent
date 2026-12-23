import re,sys
# choose per hunk: dict file-> {idx: 'o'|'t'|callable(ours,theirs)|str}; default 't'
FORK_IF="(github.event_name != 'pull_request' || !github.event.pull_request.draft || vars.CI_RUN_ON_DRAFTS == '1')"
W='.github/workflows/'
def nl(s): return s
C={
W+'docker.yml':{
 1:"  group: docker-${{ inputs.release-phase && github.run_id || github.event.pull_request.number || github.ref }}-${{ inputs.release-phase || 'standalone' }}\n  cancel-in-progress: ${{ github.event_name == 'pull_request' || github.event_name == 'merge_group' }}\n",
 2:lambda o,t:"    if: ${{ github.event_name != 'pull_request' || !github.event.pull_request.draft || vars.CI_RUN_ON_DRAFTS == '1' }}\n"+t,
 4:lambda o,t:o.replace('needs: [mode, detect]','needs: [mode]').replace('needs.detect.outputs.build','needs.mode.outputs.build'),
 5:'o',6:'o',7:'o',8:'o',
 9:lambda o,t:o.split('\n')[0]+'\n'+''.join(l+'\n' for l in t.split('\n')[1:-1]),
},
W+'desktop-bundled-release.yml':{1:"        if: steps.r2.outputs.skip != 'true' && inputs.skip-archive-inputs != true && inputs.disposable_run == '' && inputs.disposable_channel == '' && (inputs.release-phase == '' || inputs.release-phase == 'candidate')\n"},
W+'sandbox-image.yml':{},
W+'deploy-site.yml':{1:'o'},
W+'stable-release-publication.yml':{1:'o'},
W+'desktop-bundle-smoke.yml':{},
W+'pm-bundle.yml':{1:'o',2:lambda o,t:''.join(l+'\n' for l in t.split('\n')[:3])+o},
W+'windows-bundle-sdk.yml':{1:'o'},
}
def run(path):
    s=open(path,encoding='utf-8').read(); i=0; out=[]
    pat=re.compile(r'^<<<<<<< ours\n(.*?)^\|\|\|\|\|\|\| base\n(.*?)^=======\n(.*?)^>>>>>>> theirs\n',re.S|re.M)
    ch=C.get(path,{})
    def f(m):
        nonlocal i; i+=1
        o,b,t=m.groups(); c=ch.get(i,'t')
        return o if c=='o' else t if c=='t' else c(o,t) if callable(c) else c
    r=pat.sub(f,s); assert not re.search(r'^(<<<<<<<|\|\|\|\|\|\|\||>>>>>>>)',r,re.M)
    open(path,'w',encoding='utf-8').write(r); print(path,i)
for p in sys.argv[1:]: run(p)
