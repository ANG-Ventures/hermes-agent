W='.github/workflows/'
def rep(p,*prs):
    p=W+p+'.yml'; s=open(p,encoding='utf-8').read()
    for a,b in prs:
        assert s.count(a)==1,(p,s.count(a),a); s=s.replace(a,b)
    open(p,'w',encoding='utf-8').write(s)
def cut(p,a,b,new):
    p=W+p+'.yml'; s=open(p,encoding='utf-8').read(); i=s.index(a); j=s.index(b,i); open(p,'w',encoding='utf-8').write(s[:i]+new+s[j:])
G=lambda x:"# t_868e850a: public mirror load guard -- self-triggers removed (%s); dispatch-only until re-enabled on a card.\non:\n"%x
cut('sandbox-image','# t_868e850a','on:\n',G('pull_request, workflow_run, schedule')[:-4])
cut('deploy-docs-vercel','on:\n','  workflow_dispatch:',G('push'))
cut('desktop-deps-warm','on:\n','  workflow_dispatch:',G('schedule, push'))
cut('sign-pm-inputs','on:\n','  workflow_call:',G('push'))
cut('docker-preview','on:\n','\n# Every job asks',"# t_868e850a: public mirror load guard -- self-triggers removed (issue_comment); dispatch-only until re-enabled on a card.\n# A hand dispatch carries no comment, so `auth` refuses it and nothing runs.\non:\n  workflow_dispatch:\n")
rep('desktop-release-publish',("    needs: validate\n    runs-on: ubuntu-24.04\n","    needs: validate\n    # fork 2026-10-01: upstream's paid larger-runner pool is absent in this org (queues forever)\n    runs-on: ubuntu-latest\n"),
 ("    continue-on-error: true\n    runs-on: windows-latest\n","    continue-on-error: true\n    # fork 2026-10-01: upstream's paid larger-runner pool is absent in this org (queues forever)\n    runs-on: windows-latest\n"))
rep('stable-release',("it as a GET, and the commit 404s (v0.22.3 rc.1-rc.4).\n    runs-on: ubuntu-24.04\n","it as a GET, and the commit 404s (v0.22.3 rc.1-rc.4).\n    runs-on: ubuntu-latest\n"))
rep('desktop-bundled-release',("if: contains(inputs.tag, '+canary.') && inputs","if: startsWith(inputs.tag, 'canary.') && inputs"),
 ("        # disposable input is not a plain canary build: admission must judge it.\n","        # disposable input is not a plain canary build: admission must judge it.\n        # Covers a canary tag dispatched here by hand. The canary pipeline is guarded where\n        # it starts, in canary-release.yml.\n"))
rep('canary-release',("jobs:\n  tag:\n","""jobs:
  # Fork: a repository whose release-signing environment carries NO R2 secret or var at all cannot
  # stage a canary, and the Stable Release run it starts would fail at its archive step. Such a
  # canary is not cut and this run ends green. Partial R2 config still cuts it and fails loudly.
  r2:
    name: Look for the release bucket
    if: github.ref_name == github.event.repository.default_branch
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    environment: release-signing
    permissions: {}
    outputs:
      skip: ${{ steps.r2.outputs.skip }}
    steps:
      - id: r2
        env:
          CLOUDFLARE_R2_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_R2_ACCOUNT_ID }}
          CLOUDFLARE_R2_ACCESS_KEY_ID: ${{ secrets.CLOUDFLARE_R2_ACCESS_KEY_ID }}
          CLOUDFLARE_R2_SECRET_ACCESS_KEY: ${{ secrets.CLOUDFLARE_R2_SECRET_ACCESS_KEY }}
          CLOUDFLARE_R2_BUCKET: ${{ vars.CLOUDFLARE_R2_BUCKET }}
          CLOUDFLARE_R2_PUBLIC_URL: ${{ vars.CLOUDFLARE_R2_PUBLIC_URL }}
        run: |
          if [ -z "${CLOUDFLARE_R2_ACCOUNT_ID}${CLOUDFLARE_R2_ACCESS_KEY_ID}${CLOUDFLARE_R2_SECRET_ACCESS_KEY}${CLOUDFLARE_R2_BUCKET}${CLOUDFLARE_R2_PUBLIC_URL}" ]; then
            echo '::notice title=Canary skipped::skipped: R2 not provisioned (no CLOUDFLARE_R2_* secret or var in release-signing)'
            echo 'skipped: R2 not provisioned' >> "$GITHUB_STEP_SUMMARY"
            echo 'skip=true' >> "$GITHUB_OUTPUT"
          else
            echo 'skip=false' >> "$GITHUB_OUTPUT"
          fi

  tag:
"""),("    name: Tag, draft, and start the canary build\n","    name: Tag, draft, and start the canary build\n    needs: r2\n"),
 ("      - name: Tag and draft\n","      - name: Tag and draft\n        if: needs.r2.outputs.skip != 'true'\n"))
