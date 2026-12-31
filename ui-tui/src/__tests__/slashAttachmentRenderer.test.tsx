import { chmodSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { PassThrough } from 'node:stream'

import { renderSync, Text } from '@hermes/ink'
import React from 'react'
import { expect, it, vi } from 'vitest'

import { createSlashHandler } from '../app/createSlashHandler.js'
import { getUiState, patchUiState, resetUiState } from '../app/uiStore.js'
import { useComposerState } from '../app/useComposerState.js'
import { useSubmission } from '../app/useSubmission.js'
import * as pendingInputs from '../lib/pendingInputs.js'

const flush = () => new Promise<void>(resolve => setImmediate(resolve))

function mount(canonical = false, extra: (method: string, params: any) => unknown = () => undefined) {
  const home = mkdtempSync(join(tmpdir(), 'ink-slash-attachment-'))
  vi.stubEnv('HERMES_HOME', home)
  resetUiState()
  patchUiState({ sid: 'owner' })
  const images = new Map<string, string[]>()
  const pending: Array<{ sid: string; finish: (path: string) => void }> = []

  const request = vi.fn((method: string, params: any) => {
    const handled = extra(method, params)

    if (handled !== undefined) { return Promise.resolve(handled) }

    if (method === 'prompt.submit' && canonical) { return Promise.resolve({ status: 'started' }) }

    if (method === 'image.attach' || method === 'clipboard.paste') {
      return new Promise(resolve => {
        pending.push({ sid: params.session_id, finish(path) {
          images.set(params.session_id, [...(images.get(params.session_id) ?? []), path])
          resolve({ attached: true, name: 'image.png', path })
        } })
      })
    }

    if (method === 'image.detach') {
      images.set(params.session_id, (images.get(params.session_id) ?? []).filter(path => path !== params.path))
    } else if (!method.startsWith('complete.') && !['command.observe', 'shared_metrics.slash_command'].includes(method)) {
      throw new Error(`Unexpected RPC: ${method}`)
    }

    return Promise.resolve({})
  })

  const gw = { request, isCanonical: canonical } as any
  const submitRef = { current: (_value: string) => {} }
  const slashRef = { current: (_value: string) => false }
  const slashFlightRef = { current: 0 }
  const sys = vi.fn()
  let composer!: ReturnType<typeof useComposerState>
  let submission!: ReturnType<typeof useSubmission>
  const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 20, isTTY: false })
  let output = ''
  stdout.on('data', chunk => { output += chunk.toString() })

  function Harness() {
    composer = useComposerState({ gw, submitRef, sys })
    submission = useSubmission({ gw, submitRef, slashRef, sys, composerActions: composer.actions,
      composerRefs: composer.refs, composerState: composer.state, appendMessage: vi.fn(), setLastUserMsg: vi.fn() })
    slashRef.current = createSlashHandler({ gateway: { gw }, local: {}, transcript: { sys, send: submission.send },
      composer: composer.actions, slashFlightRef } as any)

    return <Text>{composer.state.input}</Text>
  }

  const instance = renderSync(<Harness />, { stdin: new PassThrough() as any, stdout: stdout as any,
    stderr: new PassThrough() as any, patchConsole: false })

  return {
    home, images, pending, request, sys,
    get composer() { return composer },
    get output() { return output },
    async submit(command: string) {
      composer.actions.setInput(command)
      await flush()
      submission.submit(command)
      await flush()
    },
    close() {
      instance.unmount()
      instance.cleanup()
      resetUiState()
      vi.unstubAllEnvs()
      rmSync(home, { recursive: true, force: true })
    }
  }
}

it('canonical slash images submit staged bytes and deleting tokens removes payload without RPC detach', async () => {
  const h = mount(true)
  vi.stubEnv('HERMES_TUI_GATEWAY_URL', '')
  const path = join(h.home, 'shot.png')
  const bytes = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nL8AAAAASUVORK5CYII=', 'base64')
  writeFileSync(path, bytes)

  try {
    await h.submit(`/image ${path}`)
    await vi.waitFor(() => expect(h.composer.state.input).toContain('[[ Image 1 ]]'))
    const token = h.composer.refs.tokensRef.current[0]!
    expect(token).toMatchObject({ mime: 'image/png' })
    expect(readFileSync(token.path!)).toEqual(bytes)
    await h.submit('caption [[ Image 1 ]]')
    await vi.waitFor(() => expect(h.request.mock.calls.some(([method]) => method === 'prompt.submit')).toBe(true))
    const wire = h.request.mock.calls.find(([method]) => method === 'prompt.submit')![1]
    expect(wire.attachments).toEqual([{ path: token.path, mime: 'image/png' }])
    expect(wire.text).toBe('caption')
    expect(h.request.mock.calls.some(([method]) => method === 'image.attach')).toBe(false)
    await h.submit(`/image ${path}`)
    await vi.waitFor(() => expect(h.composer.refs.tokensRef.current).toHaveLength(1))
    h.composer.actions.syncTokens('')
    expect(h.composer.refs.tokensRef.current).toEqual([])
    expect(h.request.mock.calls.some(([method]) => method === 'image.detach')).toBe(false)
  } finally { h.close() }
})

it('slash attachment submission leaves a visible removable image in the cleared composer', async () => {
  for (const command of ['/image /owned.png', '/paste']) {
    const h = mount()

    try {
      await h.submit(command)
      expect(h.pending).toHaveLength(1)
      // The composer clears only after the pending-input journal write settles (F36).
      await vi.waitFor(() => expect(h.composer.state.input).toBe(''))
      h.pending[0]!.finish('/owned.png')
      await flush()
      await vi.waitFor(() => expect(h.composer.state.input).toContain('[[ Image 1 ]]'))
      expect(h.output).toContain('[[ Image 1 ]]')
      expect(h.composer.refs.tokensRef.current).toEqual([
        expect.objectContaining({ kind: 'image', path: '/owned.png' })
      ])
      expect(h.images.get('owner')).toEqual(['/owned.png'])
      h.composer.actions.syncTokens('')
      h.composer.actions.setInput('')
      await flush()
      expect(h.images.get('owner')).toEqual([])
    } finally { h.close() }
  }
})

it('stale attachment cleanup uses its captured owner and preserves a concurrent valid image', async () => {
  for (const command of ['/image /owned.png', '/paste', 'drop']) {
    for (const navigation of [false, true]) {
      for (const samePath of [false, true]) {
        for (const staleFirst of [false, true]) {
          const h = mount()

          try {
            if (command === 'drop') {
              void h.composer.actions.handleTextPaste({ text: '/owned.png', value: '', cursor: 0 })
            } else {
              await h.submit(command)
            }

            h.composer.actions.setInput('user edit')

            if (navigation) {
              patchUiState({ sid: 'other' })
              h.composer.actions.clearIn()
            }

            await h.submit('/image /valid.png')
            expect(h.pending).toHaveLength(2)
            const validPath = samePath ? '/owned.png' : '/valid.png'
            const first = staleFirst ? 0 : 1
            h.pending[first]!.finish(first === 0 ? '/owned.png' : validPath)
            await flush()
            h.pending[1 - first]!.finish(first === 0 ? validPath : '/owned.png')
            await flush()
            const sid = getUiState().sid!
            await vi.waitFor(() => expect(h.composer.state.input).toBe('[[ Image 1 ]]'))
            expect(h.composer.refs.tokensRef.current).toEqual([
              expect.objectContaining({ kind: 'image', path: validPath })
            ])
            expect(h.images.get(sid)).toContain(validPath)
            const detach = h.request.mock.calls.filter(([method]) => method === 'image.detach')

            if (samePath && !navigation) {
              expect(detach).toEqual([])
            } else {
              expect(detach).toEqual([['image.detach', { session_id: 'owner', path: '/owned.png' }]])
              expect(h.images.get('owner')).not.toContain('/owned.png')
            }
          } finally { h.close() }
        }
      }
    }
  }
})

it('a skill slash command keeps the staged image descriptors through the expanded skill send', async () => {
  const skill = (method: string, params: any) => method === 'slash.exec'
    ? { type: 'skill', name: 'review', message: `SKILL BODY\n\nUser request: ${params.command.replace(/^review\s*/, '')}`, display: `/${params.command}` }
    : undefined
  const h = mount(true, skill)
  vi.stubEnv('HERMES_TUI_GATEWAY_URL', '')
  const path = join(h.home, 'shot.png')
  writeFileSync(path, Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nL8AAAAASUVORK5CYII=', 'base64'))

  try {
    await h.submit(`/image ${path}`)
    await vi.waitFor(() => expect(h.composer.state.input).toContain('[[ Image 1 ]]'))
    const token = h.composer.refs.tokensRef.current[0]!
    await h.submit('/review this screenshot [[ Image 1 ]]')
    await vi.waitFor(() => expect(h.request.mock.calls.some(([method]) => method === 'prompt.submit')).toBe(true))
    const wire = h.request.mock.calls.find(([method]) => method === 'prompt.submit')![1]
    expect(wire.attachments).toEqual([{ path: token.path, mime: 'image/png' }])
    expect(wire.text).toContain('SKILL BODY')
    expect(wire.text).not.toContain('[[ Image')
    expect(h.composer.refs.tokensRef.current).toEqual([])
  } finally { h.close() }
})

it('a goal resume sends its token, and the retry after a lost reply sends it again from the journal', async () => {
  const message = '[Continuing toward your standing goal]\nGoal: ship it'
  let submits = 0

  const h = mount(true, method => {
    if (method === 'slash.exec') { return { type: 'send', message, goal_resume: 'resume-token' } }

    return method === 'prompt.submit' && ++submits === 1 ? Promise.reject(new Error('lost reply')) : undefined
  })

  const sent = () => h.request.mock.calls.filter(([method]) => method === 'prompt.submit').map(([, params]) => params)

  try {
    await h.submit('/goal resume')
    await vi.waitFor(() => expect(h.composer.refs.queueRef.current[0]?.failed).toBe(true))
    expect(sent()).toEqual([expect.objectContaining({ text: message, goal_resume: 'resume-token' })])
    const [saved] = pendingInputs.loadPendingInputs(h.composer.refs.queueRef.current[0]!.destination!)
    expect(saved).toMatchObject({ text: message, goalResume: 'resume-token' })

    // Only what the journal kept: the row as a restarted TUI loads it.
    h.composer.refs.queueRef.current.splice(0, 1, saved!)
    patchUiState({ busy: false })
    await h.submit('')
    await h.submit('')
    await vi.waitFor(() => expect(sent()).toHaveLength(2))
    expect(sent()[1]).toMatchObject({ text: message, goal_resume: 'resume-token', submission_id: saved!.submissionId })

    // A person's own prompt carries none.
    await h.submit('hello')
    await vi.waitFor(() => expect(sent()).toHaveLength(3))
    expect(sent()[2]).not.toHaveProperty('goal_resume')
  } finally { h.close() }
})

it('keeps the caption and its image token in the composer when the pending-input journal cannot be written', async () => {
  const h = mount(true)
  vi.stubEnv('HERMES_TUI_GATEWAY_URL', '')
  const path = join(h.home, 'shot.png')
  writeFileSync(path, Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nL8AAAAASUVORK5CYII=', 'base64'))
  const journal = join(h.home, 'tui-pending-inputs')
  mkdirSync(journal, { recursive: true })

  try {
    await h.submit(`/image ${path}`)
    await vi.waitFor(() => expect(h.composer.state.input).toContain('[[ Image 1 ]]'))
    chmodSync(journal, 0o500)
    await h.submit('caption [[ Image 1 ]]')
    expect(h.request.mock.calls.some(([method]) => method === 'prompt.submit')).toBe(false)
    expect(h.composer.state.input).toBe('caption [[ Image 1 ]]')
    expect(h.composer.refs.tokensRef.current).toEqual([expect.objectContaining({ kind: 'image', mime: 'image/png' })])
    expect(getUiState().status).toBe('input not saved')
    chmodSync(journal, 0o700)
    await h.submit('caption [[ Image 1 ]]')
    await vi.waitFor(() => expect(h.request.mock.calls.some(([method]) => method === 'prompt.submit')).toBe(true))
    expect(h.request.mock.calls.find(([method]) => method === 'prompt.submit')![1].attachments).toHaveLength(1)
  } finally { chmodSync(journal, 0o700); h.close() }
})

it('keeps `/queue` text in the composer until the pending-input journal holds it', async () => {
  const h = mount(true)
  const journal = join(h.home, 'tui-pending-inputs')
  mkdirSync(journal, { recursive: true })

  try {
    chmodSync(journal, 0o500)
    await h.submit('/queue later please')
    expect(h.composer.state.input).toBe('/queue later please')
    expect(h.composer.refs.queueRef.current).toEqual([])
    expect(getUiState().status).toBe('input not saved')
    chmodSync(journal, 0o700)
    await h.submit('/queue later please')
    expect(h.composer.state.input).toBe('')
    expect(h.composer.refs.queueRef.current.map(item => item.text)).toEqual(['later please'])
  } finally { chmodSync(journal, 0o700); h.close() }
})

it('a failed attempt write leaves the queue head claimable instead of wedged in flight', async () => {
  const h = mount(true)
  const journal = join(h.home, 'tui-pending-inputs')

  try {
    h.composer.actions.enqueue('later please')
    chmodSync(journal, 0o500)
    expect(h.composer.actions.dequeue()).toBeUndefined()
    expect(h.composer.refs.queueRef.current[0]).toMatchObject({ text: 'later please' })
    expect(h.composer.refs.queueRef.current[0]!.inFlight).toBeFalsy()
    chmodSync(journal, 0o700)
    const claimed = h.composer.actions.dequeue()
    expect(claimed).toMatchObject({ text: 'later please', inFlight: true })
    expect(typeof claimed!.settle).toBe('function')
  } finally { chmodSync(journal, 0o700); h.close() }
})

it('`/queue` with an image journals its attachment in the first durable write', async () => {
  // A second (attachments) write that fails must never leave a queued row whose durable retry lacks
  // the image while the composer also keeps the input (a duplicate send on the next Enter).
  const h = mount(true, method => method === 'prompt.submit' ? new Promise(() => {}) : undefined)
  vi.stubEnv('HERMES_TUI_GATEWAY_URL', '')
  const path = join(h.home, 'shot.png')
  writeFileSync(path, Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nL8AAAAASUVORK5CYII=', 'base64'))
  const real = pendingInputs.savePendingInput
  let writes = 0

  const save = vi.spyOn(pendingInputs, 'savePendingInput').mockImplementation(item => {
    writes += 1

    if (writes === 2) { throw new Error('disk full') }

    return real(item)
  })

  try {
    await h.submit(`/image ${path}`)
    await vi.waitFor(() => expect(h.composer.state.input).toContain('[[ Image 1 ]]'))
    patchUiState({ busy: true })
    await h.submit('/queue caption [[ Image 1 ]]')
    const queued = h.composer.refs.queueRef.current
    expect(h.composer.state.input !== '' && queued.length > 0).toBe(false)
    expect(queued).toHaveLength(1)
    const journal = join(h.home, 'tui-pending-inputs')
    const entries = readdirSync(journal, { recursive: true }).map(String).filter(name => name.endsWith('.json'))
    expect(entries.map(name => JSON.parse(readFileSync(join(journal, name), 'utf8')).attachments)).toEqual([
      [expect.objectContaining({ mime: 'image/png' })]])
  } finally { save.mockRestore(); h.close() }
})

const queuedText = (h: ReturnType<typeof mount>) => h.composer.refs.queueRef.current.map(item => item.text)

const lastNotice = (h: ReturnType<typeof mount>) => h.sys.mock.calls.at(-1)?.[0]

it('does not queue the words list or clear when those /queue verbs are used', async () => {
  const h = mount(true)

  try {
    h.composer.actions.enqueue('one')
    h.composer.actions.enqueue('two')
    const destination = h.composer.refs.queueRef.current[0]!.destination!

    await h.submit('/queue list')
    expect(queuedText(h)).toEqual(['one', 'two'])
    expect(lastNotice(h)).toBe('Queue (2 pending):\n  1. one\n  2. two')
    await h.submit('/queue clear')
    expect(queuedText(h)).toEqual([])
    expect(lastNotice(h)).toBe('Cleared 2 queued prompts.')
    expect(pendingInputs.loadPendingInputs(destination)).toEqual([])
    await h.submit('/queue clear the logs')
    expect(queuedText(h)).toEqual(['clear the logs'])
  } finally { h.close() }
})

it('edits, removes, and reorders queued prompts instead of sending the verb', async () => {
  const h = mount(true)

  try {
    h.composer.actions.enqueue('one')
    h.composer.actions.enqueue('two')
    await h.submit('/queue edit 2 replacement')
    expect(queuedText(h)).toEqual(['one', 'replacement'])
    expect(lastNotice(h)).toBe('Updated queue item 2: replacement')
    await h.submit('/queue move 2 1')
    expect(queuedText(h)).toEqual(['replacement', 'one'])
    const destination = h.composer.refs.queueRef.current[0]!.destination!

    expect(pendingInputs.loadPendingInputs(destination).map(item => item.text)).toEqual(['replacement', 'one'])
    await h.submit('/queue rm 1')
    expect(queuedText(h)).toEqual(['one'])
    expect(pendingInputs.loadPendingInputs(destination).map(item => item.text)).toEqual(['one'])
    await h.submit('/queue add list')
    expect(queuedText(h)).toEqual(['one', 'list'])
    await h.submit('/queue edit the config')
    expect(queuedText(h)).toEqual(['one', 'list', 'edit the config'])
  } finally { h.close() }
})

it('lists an empty queue from a bare /queue and does not enqueue the word list', async () => {
  const h = mount(true)

  try {
    await h.submit('/queue list')
    expect(queuedText(h)).toEqual([])
    expect(lastNotice(h)).toBe(
      'Queue is empty.  Usage: /queue <prompt> | /queue list | /queue edit N <prompt> | /queue rm N | /queue move FROM TO | /queue clear'
    )
    await h.submit('/queue')
    expect(queuedText(h)).toEqual([])
    expect(lastNotice(h)).toBe(
      'Queue is empty.  Usage: /queue <prompt> | /queue list | /queue edit N <prompt> | /queue rm N | /queue move FROM TO | /queue clear'
    )
  } finally { h.close() }
})

// Every prompt.submit reply is lost, so a sent row stays queued. The first is `/review foo`, labelled as typed.
// `/review down` cannot be resolved.
async function mountFailedCommandRow() {
  const h = mount(true, (method, params) => {
    if (method === 'slash.exec') {
      return params.command === 'review down'
        ? Promise.reject(new Error('network disconnected'))
        : { type: 'skill', name: 'review', message: `BODY {!date} ${params.command}`, display: `/${params.command}` }
    }

    if (method === 'command.dispatch') { return Promise.reject(new Error('network disconnected')) }

    return method === 'prompt.submit' ? Promise.reject(new Error('lost reply')) : undefined
  })

  const calls = (wanted: string) => h.request.mock.calls.filter(([method]) => method === wanted).map(([, params]) => params)

  await h.submit('/review foo')
  await vi.waitFor(() => expect(h.composer.refs.queueRef.current[0]).toMatchObject({ display: '/review foo', failed: true }))
  patchUiState({ busy: false })
  h.composer.actions.setQueueEdit(0)
  await flush()

  const rows = () => h.composer.refs.queueRef.current.map(item => item.display)

  return { calls, h, rows }
}

it('extending a queued slash command replaces its row and does not run the command again', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    expect(h.composer.actions.queueDraft(0)).toBe('/review foo')
    await h.submit('/review foo and be brief')
    await vi.waitFor(() => expect(calls('prompt.submit')).toHaveLength(2))
    expect(calls('slash.exec').map(params => params.command)).toEqual(['review foo'])
    expect(calls('prompt.submit')[1].text).toBe('BODY {!date} review foo and be brief')
    expect(rows()).toEqual(['/review foo and be brief'])
    expect(calls('shell.exec')).toEqual([])
  } finally { h.close() }
})

it('extending a queued slash command sends the image and the paste added to it', async () => {
  const { calls, h } = await mountFailedCommandRow()

  try {
    h.composer.refs.queueRef.current[0]!.attachments = [{ mime: 'image/png', path: '/w/old.png' }]
    const paste = '[[ Paste 1 [2 lines] ]]'

    h.composer.actions.setComposerTokens([
      { index: 1, kind: 'image', label: '[[ Image 1 ]]', mime: 'image/png', path: '/w/new.png' },
      { kind: 'paste', label: paste, text: 'line one\nline two' }
    ] as any)
    await h.submit(`/review foo ${paste} [[ Image 1 ]]`)
    await vi.waitFor(() => expect(calls('prompt.submit')).toHaveLength(2))
    expect(calls('prompt.submit')[1]).toMatchObject({
      attachments: [{ path: '/w/old.png' }, { path: '/w/new.png' }],
      text: 'BODY {!date} review foo line one\nline two'
    })
  } finally { h.close() }
})

it('a command that only mentions the queued one is a new argument', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    await h.submit('/review bar, not /review foo')
    await vi.waitFor(() => expect(calls('prompt.submit')).toHaveLength(2))
    expect(calls('prompt.submit')[1].text).toBe('BODY {!date} review bar, not /review foo')
    expect(rows()).toEqual(['/review bar, not /review foo'])
  } finally { h.close() }
})

it('a queued slash command stays queued when its replacement cannot be resolved', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    await h.submit('/review down')
    await vi.waitFor(() => expect(h.sys).toHaveBeenCalledWith(expect.stringContaining('network disconnected')))
    expect(rows()).toEqual(['/review foo'])
    expect(calls('prompt.submit')).toHaveLength(1)
  } finally { h.close() }
})

it('extending a slash command that is already being sent keeps the draft', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    h.composer.refs.queueRef.current[0]!.inFlight = true
    await h.submit('/review foo and be brief')
    expect(h.composer.state.input).toBe('/review foo and be brief')
    expect(h.composer.refs.queueEditRef.current).toBe(0)
    expect(rows()).toEqual(['/review foo'])
    expect(calls('prompt.submit')).toHaveLength(1)
  } finally { h.close() }
})

it('changing the argument of a queued slash command runs the new command in place of the row', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    const attachments = [{ mime: 'image/png', path: '/w/shot.png' }]
    h.composer.refs.queueRef.current[0]!.attachments = attachments
    await h.submit('/review bar')
    await vi.waitFor(() => expect(calls('prompt.submit')).toHaveLength(2))
    expect(calls('prompt.submit')[1]).toMatchObject({ attachments, text: 'BODY {!date} review bar' })
    expect(rows()).toEqual(['/review bar'])
  } finally { h.close() }
})

it('another command typed over a queued slash command runs and leaves the row queued', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    await h.submit('/status')
    await vi.waitFor(() => expect(calls('slash.exec').map(params => params.command)).toEqual(['review foo', 'status']))
    expect(rows()).toEqual(['/review foo'])
  } finally { h.close() }
})

it('changing the argument of a slash command that is already being sent keeps the draft', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    h.composer.refs.queueRef.current[0]!.inFlight = true
    await h.submit('/review bar')
    expect(h.composer.state.input).toBe('/review bar')
    expect(h.composer.refs.queueEditRef.current).toBe(0)
    expect(rows()).toEqual(['/review foo'])
    expect(calls('slash.exec')).toHaveLength(1)
  } finally { h.close() }
})

it('retiring the replaced row keeps a row picked meanwhile selected', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    h.composer.actions.enqueue('B')
    h.composer.actions.enqueue('C')
    let answer!: (value: unknown) => void
    const base = h.request.getMockImplementation()!
    h.request.mockImplementation((method, params) =>
      method === 'slash.exec' ? new Promise(resolve => { answer = resolve }) : base(method, params))
    await h.submit('/review bar')
    h.composer.actions.setQueueEdit(1)
    h.composer.actions.setInput('B')
    answer({ type: 'skill', name: 'review', message: 'BODY bar', display: '/review bar' })
    await vi.waitFor(() => expect(rows()).toEqual(['B', 'C', '/review bar']))
    expect(h.composer.refs.queueEditRef.current).toBe(0)
    patchUiState({ busy: false })
    await h.submit('B')
    await vi.waitFor(() => expect(calls('prompt.submit').at(-1)?.text).toBe('B'))
    expect(rows()).toContain('C')
  } finally { h.close() }
})

it('a replacement that cannot be saved gives the draft and its image back', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()
  const save = vi.spyOn(pendingInputs, 'savePendingInput').mockImplementation(() => { throw new Error('EACCES') })

  try {
    h.composer.actions.setComposerTokens([
      { index: 1, kind: 'image', label: '[[ Image 1 ]]', mime: 'image/png', path: '/w/new.png' }
    ] as any)
    await h.submit('/review bar [[ Image 1 ]]')
    await vi.waitFor(() => expect(h.sys).toHaveBeenCalledWith('input not saved: EACCES — draft kept'))
    await flush()
    expect(h.composer.state.input).toBe('/review bar [[ Image 1 ]]')
    expect(h.composer.refs.tokensRef.current).toMatchObject([{ path: '/w/new.png' }])
    expect(h.composer.refs.queueEditRef.current).toBe(0)
    expect(rows()).toEqual(['/review foo'])
    expect(calls('prompt.submit')).toHaveLength(1)
  } finally { save.mockRestore(); h.close() }
})

it.each([
  ['summarize this', [], 'summarize this example: {!date}\nend'],
  ['at {!pwd}', ['pwd'], 'at OUT example: {!date}\nend']
])('a paste added to the queued row %j is never run as a shell command', async (row, commands, sent) => {
  const h = mount(true, method => (method === 'shell.exec' ? { code: 0, stderr: '', stdout: 'OUT' } : undefined))
  const calls = (wanted: string) => h.request.mock.calls.filter(([method]) => method === wanted).map(([, params]) => params)

  try {
    const paste = '[[ Paste 1 [2 lines] ]]'
    h.composer.actions.enqueue(row)
    h.composer.actions.setQueueEdit(0)
    h.composer.actions.setComposerTokens([{ kind: 'paste', label: paste, text: 'example: {!date}\nend' }] as any)
    await h.submit(`${row} ${paste}`)
    await vi.waitFor(() => expect(calls('prompt.submit')).toHaveLength(1))
    expect(calls('prompt.submit')[0].text).toBe(sent)
    expect(calls('shell.exec').map(params => params.command)).toEqual(commands)
  } finally { h.close() }
})
