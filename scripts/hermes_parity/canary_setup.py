"""Provision optional tools by files shard, never select or skip a test."""
import json
import os
import re
import subprocess
from pathlib import Path

from . import canary_lane as lane
from .parity_pr_check import is_parity_pr

# Only leaf changes reviewed as unrelated to the CLI/TUI and extraction fixtures.
_LEAF = re.compile(r"(?:hermes_cli/kanban_|tests/hermes_cli/test_kanban_)[a-z_]+\.py")


def files_for_part(repo, part):
    result = lane.LaneResult()
    ids = lane.registry_nodeids(repo / lane.forkdelta.DEFAULT_MANIFEST, result) + lane.lane_manifest_nodeids(repo, result)
    files = {f: [] for f in lane.registered_test_files(ids)
             if f != lane.CANARY_DIR and not f.startswith(lane.CANARY_DIR + '/') and not lane.needs_ptb(repo, f)}
    if not result.ok or not all((repo / f).is_file() for f in files):
        raise ValueError('unknown canary inputs')
    return lane.select_part(repo, files, part)


def plan(repo, part, paths, *, title, head, commits):
    if (not title or not head or commits <= 0 or head.lower().startswith(('sync/', 'parity/'))
            or is_parity_pr(title, head, commits) or not paths or not all(map(_LEAF.fullmatch, paths))):
        return True, True
    files = files_for_part(repo, part)
    if not files:
        return True, True
    ink = any(f.startswith('tests/e2e/core/tui_pty/') for f in files)
    apt = ink or any(f.startswith('tests/e2e/core/cli_tmux/') or f in {
        'tests/agent/test_redact_cards.py', 'tests/tools/test_web_extract_local_pdf.py',
    } for f in files)
    # Keep provisioning for new direct consumers as well as the fixture users above.
    for file in files:
        source = (repo / file).read_text().lower()
        if any(word in source for word in ('tui_pty', 'prebuilt_tui', 'pnpm', 'entry.js', 'require_tui')):
            ink = True
        if any(word in source for word in ('tmux', 'tesseract', 'pdftotext', 'poppler')):
            apt = True
    return apt, ink


if __name__ == '__main__':
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())['pull_request']
    diff = subprocess.check_output(['git', 'diff', '--no-renames', '--name-only', '-z', event['base']['sha'], 'HEAD'],
                                   stdin=subprocess.DEVNULL)
    part = tuple(map(int, os.environ['LANE'].split()[1].split('/')))
    apt, ink = plan(Path('.'), part, diff.decode().split('\0')[:-1], title=event['title'],
                    head=event['head']['ref'], commits=event['commits'])
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        for tool, needed in [('apt', apt), ('ink', ink)]:
            if not needed:
                print(f'{tool}=omit', file=out)