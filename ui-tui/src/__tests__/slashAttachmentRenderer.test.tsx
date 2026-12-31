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
import { pasteTokenLabel } from '../lib/text.js'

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
    sendQueued(item: Parameters<typeof submission.sendQueued>[0]) { submission.sendQueued(item) },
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

it.each([
  ['/queue', 'shot.png', '[[ Image 1 ]]', 'image/png'],
  ['/queue add', 'shot.png', '[[ Image 1 ]]', 'image/png'],
  ['/queue', 'beep.wav', '[[ Audio: beep.wav ]]', 'audio/wav']
])('`%s` with only the chip of %s queues it with its attachment, and the drain sends that', async (command, file, chip, mime) => {
  const h = mount(true)
  vi.stubEnv('HERMES_TUI_GATEWAY_URL', '')
  const path = join(h.home, file)
  writeFileSync(path, Buffer.from(file.endsWith('.png')
    ? 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nL8AAAAASUVORK5CYII='
    : 'UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQAAAAA=', 'base64'))

  try {
    await h.submit(`/image ${path}`)
    await vi.waitFor(() => expect(h.composer.state.input).toContain(chip))
    patchUiState({ busy: true })
    await h.submit(`${command} ${chip}`)
    expect(h.composer.refs.queueRef.current).toMatchObject([{ attachments: [{ mime }], display: chip }])

    patchUiState({ busy: false })
    h.sendQueued(h.composer.actions.dequeue(true)!)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toMatchObject([{ attachments: [{ mime }] }]))
  } finally { h.close() }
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

it.each([
  '/review foo and be brief', '/review bar', '/review bar, not /review foo', 'plain text'
])('a queued slash command is an expansion: the edit %j is refused and nothing runs', async edit => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    await h.submit(edit)
    expect(lastNotice(h)).toContain('cannot be edited')
    expect(h.composer.state.input).toBe(edit)
    expect(h.composer.refs.queueEditRef.current).toBe(0)
    expect(rows()).toEqual(['/review foo'])
    expect(calls('slash.exec').map(params => params.command)).toEqual(['review foo'])
    expect(calls('prompt.submit')).toHaveLength(1)
    expect(calls('shell.exec')).toEqual([])

    // Enter on the row as it stands sends it again.
    await h.submit('/review foo')
    await vi.waitFor(() => expect(calls('prompt.submit')).toHaveLength(2))
    expect(calls('prompt.submit')[1].text).toBe('BODY {!date} review foo')
    expect(calls('shell.exec')).toEqual([])
  } finally { h.close() }
})

it('an edit of a slash command that is already being sent keeps the draft', async () => {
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

it('another command typed over a queued slash command runs and leaves the row queued', async () => {
  const { calls, h, rows } = await mountFailedCommandRow()

  try {
    await h.submit('/status')
    await vi.waitFor(() => expect(calls('slash.exec').map(params => params.command)).toEqual(['review foo', 'status']))
    expect(rows()).toEqual(['/review foo'])
  } finally { h.close() }
})

it('a slash command whose prompt cannot be saved gives the draft and its image back', async () => {
  const h = mount(true, (method, params) =>
    method === 'slash.exec' ? { type: 'skill', name: 'review', message: 'BODY', display: `/${params.command}` } : undefined)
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
    expect(h.composer.refs.queueRef.current).toEqual([])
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
    h.composer.actions.enqueue(row, undefined, undefined, undefined, { chips: [], typed: true })
    h.composer.actions.setQueueEdit(0)
    h.composer.actions.setComposerTokens([{ kind: 'paste', label: paste, text: 'example: {!date}\nend' }] as any)
    await h.submit(`${row} ${paste}`)
    await vi.waitFor(() => expect(calls('prompt.submit')).toHaveLength(1))
    expect(calls('prompt.submit')[0].text).toBe(sent)
    expect(calls('shell.exec').map(params => params.command)).toEqual(commands)
  } finally { h.close() }
})

// What the drain effect does once the session settles.
async function drain(h: ReturnType<typeof mount>) {
  patchUiState({ busy: false })
  h.sendQueued(h.composer.actions.dequeue(true)!)
  await flush()
}

const OUT = { code: 0, stderr: '', stdout: 'OUT' }
const body = 'example {!echo x}\nend'
// A label as an older TUI saved it on a row: its preview still holds the marker as pasted.
const label = '[[ example {!echo x} end [2 lines] ]]'
const bang = '!echo x\nend'
const bangLabel = '[[ !echo x end [2 lines] ]]'

const paste = (h: ReturnType<typeof mount>, chip = label, text = body) =>
  h.composer.actions.setComposerTokens([{ kind: 'paste', label: chip, text }])

const sent = (h: ReturnType<typeof mount>, wanted: string) =>
  h.request.mock.calls.filter(([method]) => method === wanted).map(([, params]) => params)

/** Leaves the row as a restarted TUI loads it: only what the journal holds. */
const restart = (h: ReturnType<typeof mount>) => {
  const rows = h.composer.refs.queueRef.current
  rows.splice(0, rows.length, ...pendingInputs.loadPendingInputs(rows[0]!.destination!))
}

const mountShell = (canonical = false) => {
  const h = mount(canonical, method =>
    method === 'shell.exec' ? OUT
      : method === 'prompt.submit' ? { status: 'streaming' }
        : method === 'input.detect_drop' ? { matched: false }
          : method === 'paste.collapse' ? {} : undefined)
  patchUiState({ busyInputMode: 'queue' })

  return h
}

it.each(['busy', 'unbound', '/queue', '/steer', 'fresh'])('a paste is data on the %s path, before and after a restart', async path => {
  for (const restarted of [false, true]) {
    for (const [typed, commands, text] of [
      [`look ${label}`, [], `look ${body}`],
      [`at {!pwd} ${label}`, ['pwd'], `at OUT ${body}`],
      [bangLabel, [], bang]
    ] as const) {
      const h = mountShell()

      try {
        paste(h, typed === bangLabel ? bangLabel : label, typed === bangLabel ? bang : body)
        patchUiState(path === 'unbound' ? { gatewayConnected: false } : { busy: path === 'busy' })
        await h.submit(path.startsWith('/') ? `${path} ${typed}` : typed)

        if (path !== 'fresh') {
          expect(sent(h, 'prompt.submit')).toEqual([])
          patchUiState({ gatewayConnected: true })

          if (restarted) { restart(h) }
          await drain(h)
        }

        await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
        expect(sent(h, 'prompt.submit')[0].text).toBe(text)
        expect(sent(h, 'shell.exec').map(params => params.command)).toEqual(commands)
      } finally { h.close() }
    }
  }
})

it('a `!` the user typed on a queued row still runs', async () => {
  const h = mountShell()

  try {
    await h.submit('/queue !echo x')
    restart(h)
    await drain(h)
    expect(sent(h, 'shell.exec').map(params => params.command)).toEqual(['echo x'])
    expect(sent(h, 'prompt.submit')).toEqual([])
  } finally { h.close() }
})

it('a row that is data runs nothing when it is edited, even if it begins with `!`', async () => {
  const h = mountShell()

  try {
    h.composer.actions.enqueue('!echo x')
    h.composer.actions.setQueueEdit(0)
    await h.submit('!echo x {!pwd}')
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(sent(h, 'prompt.submit')[0].text).toBe('!echo x {!pwd}')
    expect(sent(h, 'shell.exec')).toEqual([])
  } finally { h.close() }
})

it('a second edit keeps the first one\'s paste as data and still runs a typed marker', async () => {
  const h = mount(true, method =>
    method === 'shell.exec' ? OUT : method === 'prompt.submit' ? Promise.reject(new Error('lost reply')) : undefined)

  const edit = async (text: string, sends: number, pasted = false) => {
    patchUiState({ busy: false })
    h.composer.actions.setQueueEdit(0)

    if (pasted) { paste(h) }
    await h.submit(text)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(sends))
    await vi.waitFor(() => expect(h.composer.refs.queueRef.current[0]?.failed).toBe(true))

    return sent(h, 'prompt.submit').at(-1).text
  }

  try {
    await h.submit('summarize')
    await vi.waitFor(() => expect(h.composer.refs.queueRef.current[0]?.failed).toBe(true))
    expect(await edit(`summarize ${label}`, 2, true)).toBe(`summarize ${body}`)
    expect(await edit(`summarize ${label} briefly`, 3)).toBe(`summarize ${body} briefly`)
    // Changed inside the row's own text: the paste is still there.
    expect(await edit(`please summarize this ${label} {!pwd}`, 4)).toBe(`please summarize this ${body} OUT`)
    expect(sent(h, 'shell.exec').map(params => params.command)).toEqual(['pwd'])
  } finally { h.close() }
})

it('/queue edit keeps the paste in the new text as data', async () => {
  const h = mountShell()

  try {
    await h.submit('/queue one')
    paste(h)
    await h.submit(`/queue edit 1 {!pwd} ${label}`)
    await drain(h)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(sent(h, 'prompt.submit')[0].text).toBe(`OUT ${body}`)
    expect(sent(h, 'shell.exec').map(params => params.command)).toEqual(['pwd'])
  } finally { h.close() }
})

it('an edit the journal refuses keeps the draft and the row selected, so Enter edits it again', async () => {
  const h = mount(true)
  const remove = vi.spyOn(pendingInputs, 'removePendingInput').mockImplementationOnce(() => { throw new Error('EACCES') })

  try {
    // Typed as a plain prompt: a command label on a row that is no expansion.
    await h.submit('/queue /review foo')
    h.composer.actions.setQueueEdit(0)
    await h.submit('/review foo and be brief')
    expect(h.composer.state.input).toBe('/review foo and be brief')
    expect(h.composer.refs.queueEditRef.current).toBe(0)
    await h.submit('/review foo and be brief')
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(sent(h, 'prompt.submit')[0].text).toBe('/review foo and be brief')
    expect(sent(h, 'slash.exec')).toEqual([])
    expect(h.composer.refs.queueRef.current).toHaveLength(1)
  } finally { remove.mockRestore(); h.close() }
})

/** Puts a queued row in the composer as Up does. */
async function load(h: ReturnType<typeof mount>, index = 0) {
  h.composer.actions.setQueueEdit(index)
  h.composer.actions.setInput(h.composer.actions.queueDraft(index))
  await flush()
}

/** A real paste at `cursor`, as the input line lands it. */
async function pasteAt(h: ReturnType<typeof mount>, text: string, cursor = h.composer.state.input.length) {
  const result = await h.composer.actions.handleTextPaste({ bracketed: true, cursor, hotkey: false, text, value: h.composer.state.input })
  const landed = result!.land!()!
  h.composer.actions.setInput(landed.value)
  await flush()

  return landed.value
}

const commands = (h: ReturnType<typeof mount>) => sent(h, 'shell.exec').map(params => params.command)
const NOT_RUN = 'sent as text, not run: a shell command cannot hold a paste or an attachment'

it.each([['no session', { sid: '' }], ['no gateway', { gatewayConnected: false }]] as const)(
  'with %s, an edit of a queued row keeps its paste, as data, and its place', async (_name, down) => {
    for (const suffix of ['', ' now']) {
      const h = mountShell()

      try {
        patchUiState(down)
        paste(h)
        await h.submit(`look ${label}`)
        await h.submit('second')
        await load(h)
        await h.submit(`look ${label}${suffix}`)
        expect(queuedText(h)).toEqual([`look ${body}${suffix}`, 'second'])
        expect(h.composer.refs.queueEditRef.current).toBeNull()
        patchUiState({ gatewayConnected: true, sid: 'owner' })
        await drain(h)
        await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
        expect(sent(h, 'prompt.submit')[0].text).toBe(`look ${body}${suffix}`)
        expect(commands(h)).toEqual([])
      } finally { h.close() }
    }
  })

it('a row is typed only when it says so: a chip list alone does not make it shell input', async () => {
  const h = mountShell()

  try {
    h.composer.actions.enqueue('at {!echo x}')
    h.composer.refs.queueRef.current[0]!.chips = []
    await drain(h)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(sent(h, 'prompt.submit')[0].text).toBe('at {!echo x}')
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it.each([
  ['/queue ', 'add {!echo x}\nend'], ['/queue ', 'edit 1 {!echo x}\nend'], ['/queue ', 'clear\n{!echo x}'],
  ['/', 'queue {!echo x}\nend'], ['/', 'steer {!echo x}\nend']
])('after %j a paste never supplies the command or verb: %j', async (typed, pasted) => {
  const h = mountShell()

  try {
    const chip = `[[ ${pasted.replace('\n', ' ')} [2 lines] ]]`
    h.composer.actions.enqueue('one')
    paste(h, chip, pasted)
    await h.submit(typed + chip)
    expect(queuedText(h)).toEqual(['one', typed === '/' ? pasted.replace(/^\w+ /, '') : pasted])
    h.composer.actions.removeQueue(0)
    await drain(h)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it.each([
  [`{!echo ${label}}`, `{!echo ${body}}`, []],
  [`!echo ${label}`, `!echo ${body}`, []],
  [`{!pwd} {!echo ${label}}`, `OUT {!echo ${body}}`, ['pwd']]
])('a shell command that holds a chip goes out as text and says so: %j', async (typed, text, ran) => {
  for (const path of ['fresh', '/queue', 'edit']) {
    const h = mountShell()

    try {
      if (path === 'edit') {
        await h.submit('/queue one')
        await load(h)
      }

      paste(h)
      await h.submit(path === '/queue' ? `/queue ${typed}` : typed)

      if (path === '/queue') {
        restart(h)
        await drain(h)
      }

      await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
      expect(sent(h, 'prompt.submit')[0].text).toBe(text)
      expect(commands(h)).toEqual(ran)
      expect(h.sys.mock.calls.filter(([line]) => line === NOT_RUN)).toHaveLength(1)
    } finally { h.close() }
  }
})

it('a chip label the user copied is still not shell input', async () => {
  const h = mountShell()

  try {
    paste(h)
    await h.submit(`${label} and ${label}`)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it('Enter on an unchanged expansion row that was never sent sends its prompt, not its label', async () => {
  for (const connected of [true, false]) {
    const h = mountShell()

    try {
      patchUiState({ gatewayConnected: connected })
      h.composer.actions.enqueue('BODY {!echo x}', '/review foo')
      await load(h)
      await h.submit('/review foo')

      if (!connected) {
        expect(queuedText(h)).toEqual(['BODY {!echo x}'])
        patchUiState({ gatewayConnected: true })
        await drain(h)
      }

      await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
      expect(sent(h, 'prompt.submit')[0].text).toBe('BODY {!echo x}')
      expect(commands(h)).toEqual([])
    } finally { h.close() }
  }
})

it.each(['after', 'before'])('a paste added %s one with the same label keeps each body in its place', async where => {
  const h = mount(false, method => method === 'paste.collapse' ? {} : method === 'prompt.submit' ? { status: 'streaming' }
    : method === 'input.detect_drop' ? { matched: false } : undefined)

  const long = (middle: string) => `the same first line\n${middle}\n3\n4\n5\n6\n7\n8\nthe very same last line of both`

  try {
    patchUiState({ busy: true, busyInputMode: 'queue', pasteCollapseLines: 5 })
    h.composer.actions.setInput('summarize ')
    await flush()
    await h.submit(await pasteAt(h, long('AAA')))
    await load(h)
    const text = await pasteAt(h, long('BBB'), where === 'before' ? 0 : undefined)
    patchUiState({ busy: false })
    // The row's own words change as well.
    await h.submit(text.replace('summarize', 'compare'))
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(sent(h, 'prompt.submit')[0].text).toBe(where === 'before'
      ? `${long('BBB')} compare ${long('AAA')}` : `compare ${long('AAA')} ${long('BBB')}`)
  } finally { h.close() }
})

it('a paste too large to keep still never lends its label to the shell', async () => {
  const h = mount(false, method => method === 'paste.collapse' ? {} : method === 'prompt.submit' ? { status: 'streaming' }
    : method === 'shell.exec' ? OUT : method === 'input.detect_drop' ? { matched: false } : undefined)

  try {
    patchUiState({ pasteCollapseLines: 5 })
    const text = await pasteAt(h, `${'a\n'.repeat(2 * 1024 * 1024)}{!echo x}`)
    expect(text).not.toContain('echo')
    await h.submit(text)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it('leaving a queued row keeps its image attached, whatever was done to the draft', async () => {
  const h = mount()
  const chip = { index: 1, kind: 'image' as const, label: '[[ Image 1 ]]', path: '/owned.png' }

  try {
    h.composer.actions.enqueue('see', 'see [[ Image 1 ]]', undefined, undefined, { chips: [chip], typed: true })
    h.composer.actions.enqueue('two')
    await load(h)
    expect(h.composer.refs.tokensRef.current).toEqual([chip])
    h.composer.actions.syncTokens('see')
    await load(h, 1)
    expect(h.composer.refs.tokensRef.current).toEqual([])
    await load(h)
    h.composer.actions.setQueueEdit(null)
    h.composer.actions.syncTokens('from history')
    expect(h.composer.refs.tokensRef.current).toEqual([])
    expect(sent(h, 'image.detach')).toEqual([])
  } finally { h.close() }
})

/** An edit as the input line reports it: the chips are reconciled with the text on every change. */
async function type(h: ReturnType<typeof mount>, text: string) {
  h.composer.actions.syncTokens(text)
  h.composer.actions.setInput(text)
  await flush()
}

/** Rows as the queue can hold them, and what each sends: `data` ones were not typed by the user. */
const ROWS = {
  'a row saved by an older version': { data: true, display: `look ${label}`, text: `look ${body}` },
  'a data row': { data: true, display: 'note {!echo x}', text: 'note {!echo x}' },
  'a data row with `!`': { data: true, display: '!echo x', text: '!echo x' },
  'a typed row with a paste': { data: false, display: `look ${label}`, text: `look ${body}` }
}

const addRow = (h: ReturnType<typeof mount>, { data, display, text }: (typeof ROWS)[keyof typeof ROWS]) =>
  h.composer.actions.enqueue(text, display, undefined, undefined,
    data ? undefined : { chips: [{ kind: 'paste', label, text: body }], typed: true })

/** Another way than Enter, Esc or Ctrl+X for the selection of the last row to end. */
const LEAVE = {
  'Ctrl+K sends another row': (h: ReturnType<typeof mount>) => {
    const head = h.composer.actions.dequeue(true)!
    h.composer.actions.setQueueEdit(null)
    h.sendQueued(head)
  },
  'the drain sends the row': async (h: ReturnType<typeof mount>) => {
    await drain(h)
    h.composer.refs.queueRef.current[0]!.settle!(true)
  },
  'the row is removed': (h: ReturnType<typeof mount>) => h.composer.actions.removeQueue(0)
}

it.each(Object.keys(ROWS).flatMap(row => Object.keys(LEAVE).map(how => [row, how] as const)))(
  '%s leaves the composer when %s', async (name, how) => {
    const h = mountShell()
    const row = ROWS[name as keyof typeof ROWS]

    try {
      if (how.startsWith('Ctrl+K')) { h.composer.actions.enqueue('first') }

      addRow(h, row)
      patchUiState({ busy: true })
      await load(h, h.composer.refs.queueRef.current.length - 1)
      await LEAVE[how as keyof typeof LEAVE](h)
      await vi.waitFor(() => expect(h.composer.state.input).toBe(''))
      expect(h.composer.refs.queueEditRef.current).toBeNull()
      expect(h.composer.refs.tokensRef.current).toEqual([])
      const before = sent(h, 'prompt.submit').length
      patchUiState({ busy: false })
      await h.submit(h.composer.state.input)
      expect(sent(h, 'prompt.submit')).toHaveLength(before)
      expect(commands(h)).toEqual([])
      // What the user types next is the user's own again.
      await type(h, '!echo typed')
      await h.submit('!echo typed')
      expect(commands(h)).toEqual(['echo typed'])
    } finally { h.close() }
  })

it.each(['!echo x now', 'note {!echo x} now', '/queue {!echo x}'])(
  'a data row the user changed to %j stays, and stays data, after its selection ends', async edited => {
    const h = mountShell()

    try {
      h.composer.actions.enqueue('first')
      h.composer.actions.enqueue('note !echo x {!echo x}')
      await load(h, 1)
      await type(h, edited)
      LEAVE['Ctrl+K sends another row'](h)
      await flush()
      expect(h.composer.state.input).toBe(edited)
      patchUiState({ busy: false })
      await h.submit(edited)
      await flush()
      h.composer.actions.removeQueue(0)

      for (let row = h.composer.actions.dequeue(true); row; row = h.composer.actions.dequeue(true)) {
        h.sendQueued(row)
        row.settle!(true)
      }

      await flush()
      expect(commands(h)).toEqual([])
      expect(sent(h, 'prompt.submit').map(params => params.text)).toContain(edited.replace('/queue ', ''))
    } finally { h.close() }
  })

it('deleting the front of a selected data row makes no command of the rest', async () => {
  const h = mountShell()

  try {
    h.composer.actions.enqueue('note !echo x')
    await load(h)
    await type(h, '!echo x')
    await h.submit('!echo x')
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it('a row the gateway holds stays selected as others go, and leaves the composer when it goes', async () => {
  const h = mountShell(true)
  const hold = (...users: string[]) => patchUiState({ info: { pending_submissions: users.map(user => (
    { admission_id: user, status: 'queued', user })) } as any })

  try {
    hold('first', `look ${label}`, 'last')
    await flush()
    await load(h, 1)
    hold(`look ${label}`, 'last')
    await vi.waitFor(() => expect(h.composer.state.queueEditIdx).toBe(0))
    expect(h.composer.state.input).toBe(`look ${label}`)
    hold('last')
    await vi.waitFor(() => expect(h.composer.state.input).toBe(''))
    expect(h.composer.refs.queueEditRef.current).toBeNull()
    await load(h)
    h.composer.actions.setQueueEdit(null)
    // Enter can still carry the line the input shows until it draws again.
    hold('{!echo x}')
    await flush()
    await load(h)
    h.composer.actions.setQueueEdit(null)
    await h.submit('{!echo x}')
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it.each(['x', {}, null])('a saved row whose chips are %j is data and is still sent', async chips => {
  const h = mountShell()

  try {
    h.composer.actions.enqueue('at {!echo x}')
    Object.assign(h.composer.refs.queueRef.current[0]!, { chips, typed: true })
    pendingInputs.savePendingInput(h.composer.refs.queueRef.current[0]!)
    restart(h)
    await drain(h)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(sent(h, 'prompt.submit')[0].text).toBe('at {!echo x}')
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it('a row picked while a command ran keeps the composer when the command cannot be saved', async () => {
  let answer!: (value: unknown) => void
  const h = mount(true, method => (method === 'slash.exec' ? new Promise(resolve => { answer = resolve }) : undefined))

  try {
    h.composer.actions.enqueue('B')
    await h.submit('/review bar')
    await load(h)
    vi.spyOn(pendingInputs, 'savePendingInput').mockImplementation(() => { throw new Error('EACCES') })
    answer({ type: 'skill', name: 'review', message: 'BODY bar', display: '/review bar' })
    await vi.waitFor(() => expect(h.sys).toHaveBeenCalledWith('error: EACCES'))
    expect(h.composer.state.input).toBe('B')
    expect(h.composer.refs.queueEditRef.current).toBe(0)
  } finally { vi.restoreAllMocks(); h.close() }
})

it('no edit of a chip puts its paste in the line, and deleting one of two leaves the other its own', async () => {
  const h = mountShell()

  try {
    patchUiState({ pasteCollapseLines: 5 })
    const one = await pasteAt(h, '!id\nb\nc\nd\n{!id}')
    expect(one).toBe(pasteTokenLabel(5))
    await type(h, `${one} `)
    const both = await pasteAt(h, '!id\nB\nC\nD\n{!id}')
    const rest = both.slice(one.length + 1)
    await type(h, rest)
    await h.submit(rest)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(sent(h, 'prompt.submit')[0].text).toBe('!id\nB\nC\nD\n{!id}')
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it.each([
  ['its preview holds `]]]`', '', 'a\nb\nc\nd\nx[y[z[0]]]{!id}'],
  ['`[[` is typed before it', 'if [[ $x ', 'a\nb\nc\nd\n{!id}']
])('a paste stays a chip through the input line when %s', async (_name, typed, pasted) => {
  const h = mountShell()

  try {
    patchUiState({ pasteCollapseLines: 5 })
    await type(h, typed)
    const text = await pasteAt(h, pasted)
    await type(h, `${text} `)
    await h.submit(text)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(sent(h, 'prompt.submit')[0].text).toBe(typed + pasted)
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it('a chip broken by one backspace leaves no command from its paste', async () => {
  const h = mountShell()

  try {
    patchUiState({ pasteCollapseLines: 5 })
    const text = await pasteAt(h, 'a\nb\nc\nd\n{!id}')
    await type(h, text.slice(0, -1))
    await h.submit(text.slice(0, -1))
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(commands(h)).toEqual([])
  } finally { h.close() }
})

it('an edit inside a queued paste is sent even when the chip reads the same', async () => {
  const h = mountShell()
  const long = (middle: string) => `the same first line\n2\n3\n${middle}\n5\n6\n7\nthe very same last line of both`

  try {
    patchUiState({ busy: true, pasteCollapseLines: 5 })
    await h.submit(await pasteAt(h, long('AAA')))
    await load(h)
    const row = h.composer.state.input
    h.composer.actions.togglePaste(0)
    await flush()
    await type(h, h.composer.state.input.replace('AAA', 'BBB'))
    patchUiState({ busy: false })
    await h.submit(h.composer.state.input)
    expect(pasteTokenLabel(8)).toBe(row)
    await vi.waitFor(() => expect(sent(h, 'prompt.submit')).toHaveLength(1))
    expect(sent(h, 'prompt.submit')[0].text).toBe(long('BBB'))
  } finally { h.close() }
})

it.each([
  ['/queue edit 1 ', 'usage: /queue edit'], ['/queue add ', 'usage: /queue add'], ['/queue ', '']
])('%s with a paste of only spaces changes no row', async (typed, notice) => {
  const h = mountShell()

  try {
    h.composer.actions.enqueue('one')
    paste(h, '[[ 3 lines ]]', '  \n \n ')
    await h.submit(`${typed}[[ 3 lines ]]`)
    expect(queuedText(h)).toEqual(['one'])
    expect(lastNotice(h).toLowerCase()).toContain(notice)
  } finally { h.close() }
})

it.each([['no session', { sid: '' }], ['no gateway', { gatewayConnected: false }]] as const)(
  'with %s, an edited row that is not the first keeps its place', async (_name, down) => {
    const h = mountShell()

    try {
      patchUiState(down)
      for (const row of ['A', 'B', 'C']) { await h.submit(row) }
      await load(h, 1)
      await h.submit('B edited')
      expect(queuedText(h)).toEqual(['A', 'B edited', 'C'])
      patchUiState({ gatewayConnected: true, sid: 'owner' })
      expect(queuedText(h)).toEqual(['A', 'B edited', 'C'])
      restart(h)
      expect(queuedText(h)).toEqual(['A', 'B edited', 'C'])
    } finally { h.close() }
  })
