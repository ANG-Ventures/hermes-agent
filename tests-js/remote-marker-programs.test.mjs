/**
 * The update-marker gate an SSH remote runs exists twice: Hermes and the Desktop app each ship it.
 * The Electron main process starts without the Python package and updates on its own clock, so it
 * carries its own copy. Both must stay the same program, constants included.
 *
 * Here and not in apps/desktop: those suites are off in CI by default, and an edit of either copy
 * selects this one (`_FRONTEND_FILES` in scripts/ci/classify_changes.py).
 */
import assert from 'node:assert/strict'
import { execFileSync, spawn, spawnSync } from 'node:child_process'
import { once } from 'node:events'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { test } from 'vitest'

import { REMOTE_MARKER_GATE_PY, REMOTE_MARKER_JUDGE_PY } from '../apps/desktop/electron/remote-update-marker-programs.ts'

const python = process.env.HERMES_PYTHON || 'python3'

function hermesPrograms() {
  const script =
    'import json; from hermes_cli import gateway_connections_ssh_programs as p; ' +
    'print(json.dumps({"judge": p.REMOTE_MARKER_JUDGE_PY, "gate": p.REMOTE_MARKER_GATE_PY}))'

  return JSON.parse(execFileSync(python, ['-c', script], { cwd: path.resolve(import.meta.dirname, '..'), encoding: 'utf8' }))
}

test('the Desktop and Hermes ship the same remote marker programs', () => {
  const hermes = hermesPrograms()

  assert.deepEqual(REMOTE_MARKER_JUDGE_PY.split('\n'), hermes.judge.split('\n'))
  assert.deepEqual(REMOTE_MARKER_GATE_PY.split('\n'), hermes.gate.split('\n'))
})

// /proc/<pid>/stat holds the process name as raw bytes: a strict decode ended the gate in a traceback.
test.skipIf(process.platform !== 'linux')('a live owner whose name is not UTF-8 is judged live', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-marker-name-'))
  const marker = path.join(dir, '.hermes-update-in-progress')
  const rename = String.raw`open('/proc/self/comm','wb').write(b'caf\xe9');print(flush=True);input()`
  const owner = spawn(python, ['-c', rename], { stdio: ['pipe', 'pipe', 'inherit'] })
  const exited = once(owner, 'exit')

  try {
    await once(owner.stdout, 'data')
    const stat = fs.readFileSync(`/proc/${owner.pid}/stat`)
    assert.ok(stat.includes(Buffer.from('(caf\xe9)', 'latin1')))
    const ticks = Number(stat.toString('latin1').split(')').pop().trim().split(/\s+/)[19])
    const btime = Number(/^btime (\d+)$/m.exec(fs.readFileSync('/proc/stat', 'utf8'))[1])
    const created = btime + ticks / Number(execFileSync('getconf', ['CLK_TCK'], { encoding: 'utf8' }))

    // Claimed past the 1200 s age ceiling: only a creation time read from that stat line proves it live.
    fs.writeFileSync(marker, `${owner.pid}\n${Math.floor(Date.now() / 1000) - 9999}\nct:${created.toFixed(3)}\n`)
    const gate = spawnSync(python, ['-c', REMOTE_MARKER_GATE_PY, marker], { encoding: 'utf8' })

    assert.deepEqual([gate.status, gate.stdout, gate.stderr], [0, `LIVE:${owner.pid}\n`, ''])
  } finally {
    owner.kill('SIGKILL')
    await exited
    fs.rmSync(dir, { recursive: true, force: true })
  }
})
