import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { PassThrough } from 'node:stream'

import { renderSync, Text } from '@hermes/ink'
import React from 'react'
import { expect, it, vi } from 'vitest'

import { patchUiState, resetUiState } from '../app/uiStore.js'
import { useComposerState } from '../app/useComposerState.js'

const editor = vi.hoisted(() => ({ run: (_file: string) => {} }))

vi.mock('node:child_process', async importOriginal => ({
  ...(await importOriginal<object>()),
  spawnSync: (_cmd: string, args: string[]) => {
    editor.run(args.at(-1)!)

    return { status: 0 }
  }
}))

vi.mock('@hermes/ink', async importOriginal => ({
  ...(await importOriginal<object>()),
  withInkSuspended: (run: () => Promise<void>) => run()
}))

it('text edited for a draft that changed meanwhile is queued with the chips it was written with', async () => {
  const home = mkdtempSync(join(tmpdir(), 'ink-editor-stale-'))
  vi.stubEnv('HERMES_HOME', home)
  resetUiState()
  patchUiState({ sid: 'session' })
  let composer!: ReturnType<typeof useComposerState>

  function Harness() {
    composer = useComposerState({ gw: { request: vi.fn(() => Promise.resolve({})) }, submitRef: { current: vi.fn() }, sys: vi.fn() } as any)

    return <Text>composer</Text>
  }

  const instance = renderSync(<Harness />, { stdin: new PassThrough() as any,
    stdout: Object.assign(new PassThrough(), { columns: 80, rows: 20, isTTY: false }) as any,
    stderr: new PassThrough() as any, patchConsole: false })

  try {
    const chip = { kind: 'paste' as const, label: '[[ {!echo x} end [2 lines] ]]', text: '{!echo x}\nend' }
    composer.actions.setComposerTokens([chip])
    editor.run = file => {
      writeFileSync(file, `edited ${chip.label}`)
      composer.actions.setInput('typed on')
    }
    await composer.actions.openEditor()
    expect(composer.refs.queueRef.current).toMatchObject([{ chips: [chip], display: `edited ${chip.label}`, text: `edited ${chip.text}`, typed: true }])
  } finally {
    instance.unmount()
    resetUiState()
    vi.unstubAllEnvs()
    rmSync(home, { recursive: true, force: true })
  }
})
