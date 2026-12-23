exec(open('../step2.py').read().split("for f in ['sandbox-image'")[0].split("exec(open")[0])
W='.github/workflows/'
def rep(p,*prs):
    p=W+p+'.yml'; s=open(p,encoding='utf-8').read()
    for a,b in prs:
        assert s.count(a)==1,(p,s.count(a),a); s=s.replace(a,b)
    open(p,'w',encoding='utf-8').write(s)
G="# t_868e850a: public mirror load guard -- self-triggers removed (%s); dispatch-only until re-enabled on a card.\n"
UP="https://github.com/NousResearch/hermes-agent.git"
rep('install-e2e',
 ("            scripts/releases/pick_tags.py\n            .github/actions/retry/action.yml\n","            scripts/releases/pick_tags.py\n"),
 ("      - id: pick\n        env:\n","""      - name: Read release tags from upstream
        # Fork: releases (vX.Y.Z) are cut on NousResearch/hermes-agent, and this repo's own
        # tag list can lag it by months, so the picked OLD baseline was once a 5-month-old
        # release whose install never finished inside the job wall (seven #1624 runs, e.g.
        # 37116332959). Upstream's newest release is the N-1 a user actually has. The pick
        # step lists and fetches tags from `origin`, after every check that reads this repo's
        # own refs. A release run names its candidate tag, which exists only here: it keeps origin.
        if: github.repository != 'NousResearch/hermes-agent' && inputs.exclude-ref == ''
        run: git remote set-url origin https://github.com/NousResearch/hermes-agent.git
      - id: pick
        env:
"""))
for f in ('install-e2e-run','install-e2e-macos-run','install-e2e-windows-run'):
    rep(f,("        # Fork: release tags (v2026.*) are cut on NousResearch/hermes-agent and this\n        # repo's own tag list stops at v2026.5.7, so the picked OLD baseline was a\n        # 5-month-old release whose install never finished inside the job wall (seven\n        # #1624 runs, e.g. 37116332959). Upstream's newest release is the N-1 a user\n        # actually has. Same step as tests.yml e2e-upgrade.\n",
"        # Fork: releases (vX.Y.Z) are cut on NousResearch/hermes-agent and this repo's own\n        # tag list can lag it by months (seven #1624 runs updated from a 5-month-old release,\n        # e.g. 37116332959). The picked OLD baseline is upstream's tag, so fetch it from there.\n"),
    ("'+refs/tags/v20*:refs/tags/v20*'","'+refs/tags/v*:refs/tags/v*'"))
TRIM="""      # Evidence policy (Ace 2026-10-16, t_fccbe101): the recording is kept ONLY when the leg failed.
      # A green leg's proof is the passing assertions; its 30-60 MB video was 95% of the artifact bytes
      # that hit the org quota. Text logs are always kept (7 d). job.status is the leg's own outcome.
      - name: Trim evidence on success (keep the recording only for a failed leg)
        if: ${{ always() && job.status == 'success' }}
        run: |
          set -euo pipefail
          d="${{ runner.temp }}/e2e-logs"
          if [ -d "$d" ]; then
            find "$d" -type f \\( -name 'recording.mp4' -o -name 'recording.mkv' -o -name '*.png' \\) -print -delete | sed 's/^/trimmed: /'
            echo "leg passed: recording dropped; text logs kept" > "$d/evidence-policy.txt"
          fi

"""
EV="        # Evidence, not a deliverable: an artifact-quota hit must not red a leg that passed.\n        continue-on-error: true\n"
UA="        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2\n"
rep('install-e2e-macos-bundled',
 ("""              -c copy "${{ runner.temp }}/e2e-logs/recording.mp4"
          fi

""","""              -c copy "${{ runner.temp }}/e2e-logs/recording.mp4"
            # Same stream; playback.html prefers the mp4. set -e keeps the mkv when the remux fails.
            rm -f "${{ runner.temp }}/e2e-logs/recording.mkv"
          fi

"""+TRIM),
 ("        if: always()\n"+UA,"        if: always()\n"+EV+UA),
 ("retention-days: 14","retention-days: 7"),
 ("    # Stays on the fast Blacksmith Mac by default (#155283: the OLD app's 120 s update window);\n    # repository variable MACOS_E2E_RUNNER moves it while that fleet is unhealthy.\n",
  "    # Fork: hosted macos-15; no Blacksmith Mac pool in this org. Upstream keeps this leg on a fast\n    # Mac (#155283: the OLD app's 120 s update window); variable MACOS_E2E_RUNNER can move it.\n"))
rep('install-e2e-windows-bundled',
 ("      - name: Upload native acceptance evidence\n        if: always()\n"+UA,"""      # Evidence policy (Ace 2026-10-16, t_fccbe101): recording kept ONLY for a failed (or known-failure) leg; logs always, 7 d.
      - name: Trim evidence on success (keep the recording only for a failed leg)
        if: ${{ always() && job.status == 'success' && steps.leg.outputs.known_failure == '' }}
        shell: pwsh
        run: |
          Remove-Item -LiteralPath "${{ runner.temp }}/hermes-bundled-update-recording.mkv" -Force -ErrorAction SilentlyContinue
          Get-ChildItem -LiteralPath "${{ runner.temp }}/hermes-bundled-update/proof" -Recurse -Include *.png -ErrorAction SilentlyContinue | Remove-Item -Force
          "leg passed: recording dropped; text logs kept" | Set-Content "${{ runner.temp }}/hermes-bundled-update/evidence-policy.txt"
      - name: Upload native acceptance evidence
        if: always()
"""+EV+UA),
 ("            ${{ runner.temp }}/hermes-bundled-update-recording.mkv\n          if-no-files-found: error\n          retention-days: 14\n",
  "            ${{ runner.temp }}/hermes-bundled-update/evidence-policy.txt\n            ${{ runner.temp }}/hermes-bundled-update-recording.mkv\n          if-no-files-found: error\n          retention-days: 7\n"),
 ("          if-no-files-found: error\n          retention-days: 14","          if-no-files-found: error\n          # Read by this run's report job only (generate-e2e-matrix.mjs).\n          retention-days: 2"),
 ("    # GitHub-hosted on purpose:","    # Fork: no 32-core Windows pools in this org.\n    # GitHub-hosted on purpose:"))
