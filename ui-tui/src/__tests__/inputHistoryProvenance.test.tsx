import { appendFileSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { PassThrough } from 'node:stream'

import { renderSync, Text } from '@hermes/ink'
import { JsonRpcGatewayError } from '@hermes/shared/json-rpc-channel'
import type { HistoryEntry } from '@hermes/shared/prompt-history'
import React from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { $pendingRewind } from '../app/backtrackStore.js'
import { createGatewayEventHandler } from '../app/createGatewayEventHandler.js'
import { createSlashHandler } from '../app/createSlashHandler.js'
import { setInputSelection } from '../app/inputSelectionStore.js'
import { $overlayState, resetOverlayState } from '../app/overlayStore.js'
import { captureDestination } from '../app/submissionDestination.js'
import { patchUiState, resetUiState } from '../app/uiStore.js'
import { useComposerState } from '../app/useComposerState.js'
import { useInputHandlers } from '../app/useInputHandlers.js'
import { useSubmission } from '../app/useSubmission.js'
import { TextInput } from '../components/textInput.js'
import { expandTokens } from '../domain/attachments.js'
import { recalledEntry } from '../domain/historyEntry.js'
import { typedInput } from '../hooks/useQueue.js'
import { isMac } from '../lib/platform.js'
import { pasteTokenLabel } from '../lib/text.js'

// The editor runs without a terminal to hand over.
vi.mock('@hermes/ink', async original => ({
  ...(await original<object>()),
  withInkSuspended: (run: () => Promise<void>) => run()
}))

// ↑, ↓ and Esc Esc are real key presses here; shell.exec is always the mock.

const UP = '\x1b[A'
const DOWN = '\x1b[B'
const CLEAR_LINE = '\x15'
const UNDO = isMac ? '\x1b[122;9u' : '\x1a'
const UNTYPED = expect.stringContaining('sent as text, not run: it holds text that was not typed here')
const PASTE = 'a\nb\nc\nd\n{!id}'

const settle = async () => {
  for (let i = 0; i < 6; i++) {
    await new Promise(resolve => setImmediate(resolve))
  }
}

let home = ''
let unmount = () => {}

beforeEach(() => {
  home = mkdtempSync(join(tmpdir(), 'input-history-'))
  vi.stubEnv('HERMES_HOME', home)
  resetUiState()
  resetOverlayState()
  $pendingRewind.set(null)
  patchUiState({ busyInputMode: 'queue', info: { stored_session_id: 'stored' } as any, sid: 'owner' })
})

afterEach(() => {
  unmount()
  setInputSelection(null)
  $pendingRewind.set(null)
  resetUiState()
  resetOverlayState()
  vi.unstubAllEnvs()
  rmSync(home, { force: true, recursive: true })
})

type Rpc = (method: string, params: any) => unknown

function mount({ canonical = false, line = false, rpc = () => undefined, suggestion }: { canonical?: boolean; line?: boolean; rpc?: Rpc; suggestion?: string } = {}) {
  const request = vi.fn(async (method: string, params: any) => {
    const own = rpc(method, params)

    if (own !== undefined) {
      return own
    }

    return method === 'shell.exec' ? { code: 0, stderr: '', stdout: 'OUT' }
      : method === 'prompt.submit'
        ? { admission_id: params.submission_id, status: 'started', target_profile_home: home, target_session_id: 'stored' }
        : method === 'input.detect_drop' ? { matched: false } : {}
  })

  const gw = { isCanonical: canonical, request } as any
  const sys = vi.fn()
  const submitRef = { current: (_value: string) => {} }
  const slashRef = { current: (_value: string) => false }
  const slashFlightRef = { current: 0 }
  const stdin = Object.assign(new PassThrough(), { isTTY: true, ref: vi.fn(), setRawMode: vi.fn(), unref: vi.fn() })
  const stdout = Object.assign(new PassThrough(), { columns: 80, isTTY: false, rows: 24 })
  let composer!: ReturnType<typeof useComposerState>
  let submission!: ReturnType<typeof useSubmission>

  function Harness() {
    composer = useComposerState({ gw, submitRef, sys })
    submission = useSubmission({
      appendMessage: vi.fn(), composerActions: composer.actions, composerRefs: composer.refs,
      composerState: composer.state, gw, setLastUserMsg: vi.fn(), slashRef, submitRef, sys
    })
    slashRef.current = createSlashHandler({
      composer: composer.actions, gateway: { gw, rpc: request }, local: { getHistoryItems: () => [], maybeWarn: vi.fn() }, session: {}, slashFlightRef,
      transcript: { send: submission.send, setHistoryItems: vi.fn(), sys }
    } as any)
    useInputHandlers({
      actions: { countPrompts: () => 0, openBacktrack: vi.fn(), sys },
      composer: { ...composer, suggestion: composer.state.input ? null : suggestion }, gateway: { gw },
      terminal: { hasSelection: false, scrollRef: { current: null }, stdout }, voice: { recordKey: 'ctrl+b' }, wheelStep: 3
    } as any)

    // With `line` the keys also reach the real input line, wired as useMainApp's updateInput does.
    return line ? (
      <TextInput
        onChange={(value, undone) => {
          composer.actions.syncTokens(value, undone)
          composer.actions.setInput(value)
        }}
        onPaste={composer.actions.handleTextPaste}
        onSubmit={submission.submit}
        onUndoReset={composer.actions.lineUndoReset}
        value={composer.state.input}
      />
    ) : <Text>composer</Text>
  }

  const instance = renderSync(<Harness />, { exitOnCtrlC: false, patchConsole: false, stdin: stdin as any, stdout: stdout as any })
  unmount = () => instance.unmount()

  const sent = (method: string) => request.mock.calls.filter(([name]) => name === method).map(([, params]) => params)

  const h = {
    calls: () => request.mock.calls.map(([name]) => name),
    commands: () => sent('shell.exec').map(params => params.command),
    get composer() {
      return composer
    },
    async enter() {
      submission.submit(composer.state.input)
      await settle()
      patchUiState({ busy: false })
      await settle()
    },
    async key(data: string, wait = 70) {
      // The cursor is on the first line and the last one, as in an input of one line.
      setInputSelection({ end: 0, start: 0 } as any)
      stdin.write(data)
      await new Promise(resolve => setTimeout(resolve, wait))
      await settle()
    },
    async paste(text: string) {
      const value = composer.state.input
      const result = await composer.actions.handleTextPaste({ bracketed: true, cursor: value.length, hotkey: false, text, value })
      composer.actions.setInput(result!.land!()!.value)
      await settle()
    },
    /** A dictated text arrives, as the gateway's `voice.transcript` event. */
    async dictate(text: string, mode: 'direct' | 'draft') {
      createGatewayEventHandler({
        composer: composer.actions,
        gateway: { gw, rpc: async () => ({ config: { voice: { submit_mode: mode } } }) },
        session: {}, submission: { submitRef }, system: { sys }, transcript: {}, voice: {}
      } as any)({ payload: { text }, type: 'voice.transcript' } as any)
      await new Promise(resolve => setTimeout(resolve, 20))
      await settle()
    },
    detached: () => sent('image.detach').map(params => params.path),
    prompts: () => sent('prompt.submit').map(params => params.text),
    get shown() {
      return composer.state.input
    },
    sys,
    /** What the input line does with each edit (useMainApp's updateInput). */
    async type(text: string) {
      composer.actions.syncTokens(text)
      composer.actions.setInput(text)
      await settle()
    },
    /** A queued row the user did not type is loaded and changed, then goes; the changed draft stays. */
    async changedRowDraft(row: string, draft: string) {
      patchUiState({ busy: true })
      composer.actions.enqueue(row)
      composer.actions.setQueueEdit(0)
      composer.actions.setInput(composer.actions.queueDraft(0))
      await settle()
      await h.type(draft)
      composer.actions.dequeue(true)?.settle?.(true)
      composer.refs.queueRef.current.splice(0)
      composer.actions.setQueueEdit(null)
      await settle()
      patchUiState({ busy: false })
      await settle()
      expect(composer.state.input).toBe(draft)
    }
  }

  return h
}

it('a sent paste recalled with ↑ and sent again runs nothing from the paste', async () => {
  const h = mount()

  await h.type('look ')
  await h.paste(PASTE)
  await h.enter()
  await h.key(UP)
  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual([`look ${PASTE}`, `look ${PASTE}`])
})

it('a sent paste that begins with `!` is no command when it is recalled', async () => {
  const h = mount()
  const text = '!touch /tmp/never\nb\nc\nd\ne'

  await h.paste(text)
  await h.enter()
  await h.key(UP)
  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual([text, text])
})

it.each(['Enter', 'Esc Esc'])('a changed draft of a row the user did not type stays data after %s and ↑', async how => {
  const h = mount()
  const draft = `memo {!uname} pasted, ${how}`

  await h.changedRowDraft('memo {!uname} pasted', draft)

  if (how === 'Enter') {
    await h.enter()
  } else {
    await h.key('\x1b')
    await h.key('\x1b')
  }

  expect(h.shown).toBe('')
  await h.key(UP)
  expect(h.shown).toBe(draft)
  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.prompts().at(-1)).toBe(draft)
  // Every send of it says so.
  expect(h.sys.mock.calls.filter(([text]) => text.includes('not typed here'))).toHaveLength(how === 'Enter' ? 2 : 1)
})

it('a marker the user typed runs again from ↑, and the paste beside it comes back as a chip', async () => {
  const h = mount()

  await h.type('{!date} says ')
  await h.paste(PASTE)
  const draft = h.shown
  await h.enter()
  await h.key(UP)

  expect(h.shown).toBe(draft)
  await h.enter()
  expect(h.commands()).toEqual(['date', 'date'])
  expect(h.prompts()).toEqual([`OUT says ${PASTE}`, `OUT says ${PASTE}`])
})

it('a paste opened with Ctrl+P is still a paste after Esc Esc and after ↑ ↓', async () => {
  const h = mount()

  await h.type('open ')
  await h.paste(PASTE)
  h.composer.actions.togglePaste(6)
  await settle()
  expect(h.shown).toBe(`open ${PASTE}`)
  await h.key(UP)
  await h.key(DOWN)
  await h.enter()
  expect(h.prompts()).toEqual([`open ${PASTE}`])

  await h.type('opened ')
  await h.paste(PASTE)
  h.composer.actions.togglePaste(8)
  await settle()
  await h.key('\x1b')
  await h.key('\x1b')
  await h.key(UP)
  await h.enter()

  expect(h.prompts().at(-1)).toBe(`opened ${PASTE}`)
  expect(h.commands()).toEqual([])
})

it('↓ brings the draft back with its own paste and its own mark', async () => {
  const h = mount()

  await h.type('first ')
  await h.paste('1\n2\n3\n4\n5')
  await h.enter()
  await h.type('{!date} second ')
  await h.paste(PASTE)
  const draft = h.shown
  await h.key(UP)
  expect(h.shown).toMatch(/^first \[\[ .* \]\]$/)
  await h.key(DOWN)
  expect(h.shown).toBe(draft)
  await h.enter()
  expect(h.commands()).toEqual(['date'])
  expect(h.prompts()).toEqual(['first 1\n2\n3\n4\n5', `OUT second ${PASTE}`])

  await h.changedRowDraft('row {!id}', 'row {!id} changed')
  await h.key(UP)
  await h.key(DOWN)
  await h.enter()
  expect(h.commands()).toEqual(['date'])
})

it.each(['type', 'paste'] as const)('a line with a space before `!` stays text from ↑ (%s)', async how => {
  const h = mount()

  await h[how]('  !touch /tmp/never')
  await h.enter()
  await h.key(UP)
  expect(h.shown).toBe('  !touch /tmp/never')
  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.prompts()).toHaveLength(2)
})

it.each([
  ['after', (label: string) => ({ pastes: [[0, 10]], text: `alpha\nbeta / ${label}` })],
  ['before', (label: string) => ({ pastes: [[label.length + 3, label.length + 13]], text: `${label} / alpha\nbeta` })]
])('a paste recalled with its own label as plain text %s it is sent as it was', (_where, make) => {
  const entry = make(pasteTokenLabel(2)) as HistoryEntry
  const { chips, display } = recalledEntry(entry, [])

  expect(expandTokens(chips!)(display)).toBe(entry.text)
})

it('a prefill that lands on a selected typed row makes the edited row data', async () => {
  const h = mount()

  h.composer.actions.enqueue('summary', 'summary', undefined, undefined, typedInput([]))
  h.composer.actions.setQueueEdit(0)
  h.composer.actions.setInput(h.composer.actions.queueDraft(0))
  await settle()
  h.composer.actions.restoreDraft('note {!date}', [], captureDestination(), true)
  await settle()
  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual(['note {!date}\nsummary'])
  expect(h.sys).toHaveBeenCalledWith(UNTYPED)
})

it('Enter on a put-back `!` prompt waits for its image, as on any other prompt', async () => {
  let attach = (_result: unknown) => {}
  const h = mount({ rpc: method => (method === 'image.attach' ? new Promise(resolve => (attach = resolve)) : undefined) })
  const send = vi.fn()

  $pendingRewind.set({ send, sid: 'owner' } as any)
  h.composer.actions.restoreDraft('!example', [], captureDestination(), true)
  void h.composer.actions.attachImagePaths(['/tmp/a.png'], { followTyping: true })
  await settle()
  await h.enter()
  expect(send).not.toHaveBeenCalled()

  attach({ attached: true, mime: 'image/png', name: 'a.png', path: '/tmp/a.png' })
  await settle()
  expect(send).toHaveBeenCalledTimes(1)
  expect(send.mock.calls[0]![0].attachments).toEqual([{ mime: 'image/png', path: '/tmp/a.png' }])
})

it('an edited entry is the draft: ↓ does not take it away, and ↑ starts from the newest again', async () => {
  const h = mount()

  await h.type('older')
  await h.enter()
  await h.type('newest')
  await h.enter()
  await h.key(UP)
  await h.key(UP)
  expect(h.shown).toBe('older')
  await h.type('older, edited')
  await h.key(DOWN)
  expect(h.shown).toBe('older, edited')
  await h.key(UP)
  expect(h.shown).toBe('newest')
})

it('a recalled entry with an attachment is data: without its chip the text could read as a command', async () => {
  const h = mount({ rpc: method => (method === 'image.attach' ? { attached: true, name: 'a.png', path: '/tmp/a.png' } : undefined) })

  await h.paste('/tmp/a.png')
  await h.type(`${h.shown} !rm x`)
  await h.enter()
  await h.key(UP)
  expect(h.shown).toBe('!rm x')
  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.sys).toHaveBeenCalledWith(UNTYPED)
})

it('`!cmd` typed over a selected row the user did not type goes out as text and says so', async () => {
  const h = mount()

  h.composer.actions.enqueue('note {!id} pasted')
  h.composer.actions.setQueueEdit(0)
  h.composer.actions.setInput(h.composer.actions.queueDraft(0))
  await settle()
  await h.type('!date')
  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual(['!date'])
  expect(h.sys).toHaveBeenCalledWith(UNTYPED)
})

// The gateway's /undo answers with a `prefill` dispatch; /back is a name the TUI has no own command for.
it('the prompt a `prefill` dispatch puts back is data until the composer is emptied', async () => {
  const h = mount({ rpc: method => (method === 'slash.exec' ? { message: '!id\nand {!whoami}', notice: 'undone', type: 'prefill' } : undefined) })

  await h.type('/back')
  await h.enter()
  expect(h.shown).toBe('!id\nand {!whoami}')
  await h.enter()
  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual(['!id\nand {!whoami}'])
  expect(h.sys).toHaveBeenCalledWith(UNTYPED)

  await h.type('/back')
  await h.enter()
  await h.type('')
  await h.type('!date')
  await h.enter()
  expect(h.commands()).toEqual(['date'])
})

it.each(['run {!id} now', '!id'])('the prompt %s that /rewind puts back is data, also when the rewind is refused and when its send is left in the queue', async stored => {
  let answer: 'cut, then no repaint' | 'refuse' = 'refuse'
  let cut = false

  const h = mount({
    canonical: true,
    rpc: (method, params) => {
      if (method === 'session.resume') {
        if (cut) {
          throw new Error('transport closed')
        }

        return { execution_generation: 3, info: {}, messages: [{ content: stored, role: 'user', row_id: 11, text: stored }], revision: 7, session_id: 'owner' }
      }

      if (method === 'session.mutate' && params.operation === 'rewind') {
        if (answer === 'refuse') {
          throw new JsonRpcGatewayError('session_busy', { code: 4001, data: { reason: 'session_busy' } })
        }

        cut = true

        return { execution_generation: 4, operation: 'rewind', revision: 8, rewound_count: 1, session_id: 'owner' }
      }
    }
  })

  await h.type('/rewind')
  await h.enter()
  $overlayState.get().rewind!.onEdit($overlayState.get().rewind!.targets[0]!)
  await settle()
  await h.enter()
  expect(h.sys).toHaveBeenCalledWith(UNTYPED)
  expect(h.shown).toBe(stored)
  expect(h.composer.actions.isRowData(stored)).toBe(true)

  answer = 'cut, then no repaint'
  await h.enter()
  expect(h.composer.refs.queueRef.current).toMatchObject([{ display: stored }])
  expect(h.composer.refs.queueRef.current[0]!.typed).toBeUndefined()
  expect(h.commands()).toEqual([])
})

it('the history file keeps the marks for the next start, and an entry without a fitting mark is data', async () => {
  const load = async () => {
    vi.resetModules()

    return import('@hermes/shared/prompt-history')
  }

  const { append } = await load()
  append({ pastes: [[5, 5 + PASTE.length]], text: `look ${PASTE}` })
  append({ text: 'same' })
  append({ pastes: [], text: 'same' })
  append({ pastes: [], text: 'same' })

  const bad = ['', '# typed nonsense\n', '# typed {}\n', '# typed [[0,99]]\n', '# typed [[2,1]]\n', '# typed [[0,2],[1,3]]\n', '# typed []\n\n']
  appendFileSync(join(home, '.hermes_history'), bad.map((mark, i) => `\n# 2026-12-31 00:00:00\n${mark}+old ${i}\n`).join(''))

  expect((await load()).load()).toEqual([
    { pastes: [[5, 5 + PASTE.length]], text: `look ${PASTE}` },
    { text: 'same' },
    { pastes: [], text: 'same' },
    ...bad.map((_, i) => ({ text: `old ${i}` }))
  ])
})

it.each([
  ['Tab', '\t', '{!echo x} and go on'],
  ['Tab twice in one read', '\t\t', '{!echo x} and go on'],
  ['→', '\x1b[C', '!echo x']
])('a suggestion accepted with %s is model text: Enter sends it and runs nothing', async (_name, keys, text) => {
  const h = mount({ suggestion: text })

  await h.key(keys)
  expect(h.shown).toBe(text)
  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual([text])
  expect(h.sys).toHaveBeenCalledWith(UNTYPED)

  // ↑ brings it back as what it was, and a command typed into the emptied composer still runs.
  await h.key(UP)
  expect(h.shown).toBe(text)
  await h.enter()
  expect(h.commands()).toEqual([])
  await h.type('!date')
  await h.enter()
  expect(h.commands()).toEqual(['date'])
})

it('a typed row whose text was replaced by the same text from elsewhere is sent as data', async () => {
  const h = mount()

  h.composer.actions.enqueue('note {!date}', 'note {!date}', undefined, undefined, typedInput([]))
  h.composer.actions.setQueueEdit(0)
  h.composer.actions.setInput(h.composer.actions.queueDraft(0))
  await settle()
  h.composer.actions.restoreDraft('note {!date}', [], captureDestination(), true)
  await settle()
  await h.type('note {!date}')
  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual(['note {!date}'])
})

const attachPng = { rpc: ((method: string) => (method === 'image.attach' ? { attached: true, mime: 'image/png', name: 'a.png', path: '/tmp/a.png' } : undefined)) as Rpc }

it.each(['Enter', 'Ctrl+P, then Enter'])('an opened paste that an image landed in stays a paste (%s)', async how => {
  const h = mount(attachPng)

  await h.paste(PASTE)
  await h.enter()
  await h.key(UP)
  h.composer.actions.togglePaste(1)
  await settle()
  expect(h.shown).toBe(PASTE)
  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  expect(h.shown).toContain('[[ Image 1 ]]')

  if (how !== 'Enter') {
    h.composer.actions.togglePaste(1)
    await settle()
  }

  await h.enter()

  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual([PASTE, PASTE])
})

it('a recalled entry does not take the attachment of the draft it set aside', async () => {
  const h = mount(attachPng)
  const literal = 'Describe [[ Image 1 ]]'

  await h.type(literal)
  await h.enter()
  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  const draft = h.shown
  const chips = h.composer.refs.tokensRef.current
  expect(chips).toMatchObject([{ kind: 'image', path: '/tmp/a.png' }])

  // ↓ gives the draft its image back.
  await h.key(UP)
  expect(h.shown).toBe(literal)
  expect(h.composer.refs.tokensRef.current).toEqual([])
  await h.key(DOWN)
  expect(h.shown).toBe(draft)
  expect(h.composer.refs.tokensRef.current).toEqual(chips)

  // Sent as it is, the entry takes no image along: the gateway gives a prompt all that are attached.
  expect(h.detached()).toEqual([])
  await h.key(UP)
  await h.enter()
  expect(h.prompts()).toEqual([literal, literal])
  expect(h.calls().filter(name => name === 'image.detach' || name === 'prompt.submit')).toEqual(['prompt.submit', 'image.detach', 'prompt.submit'])
  expect(h.detached()).toEqual(['/tmp/a.png'])
})

it('an image attached to a recalled entry goes with it, and the draft keeps its own', async () => {
  let n = 0
  const h = mount({ rpc: method => (method === 'image.attach' ? { attached: true, mime: 'image/png', name: 'x.png', path: `/tmp/${++n}.png` } : undefined) })

  await h.type('older')
  await h.enter()
  await h.composer.actions.attachImagePath('/tmp/1.png')
  await settle()
  const draft = h.shown
  await h.key(UP)
  await h.composer.actions.attachImagePath('/tmp/2.png')
  await settle()
  await h.key(DOWN)

  expect(h.shown).toBe(draft)
  expect(h.composer.refs.tokensRef.current).toMatchObject([{ path: '/tmp/1.png' }])
  expect(h.detached()).toEqual(['/tmp/2.png'])
})

it('a chip on a `\\`+Enter line stays live, as ↑ does not browse then, and an edited entry drops the image set aside', async () => {
  const h = mount(attachPng)

  await h.type('older')
  await h.enter()
  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  await h.type(`${h.shown}\\`)
  await h.enter()
  await h.key(UP)
  expect(h.shown).toBe('')
  expect(h.composer.refs.tokensRef.current).toMatchObject([{ path: '/tmp/a.png' }])
  h.composer.actions.clearIn()
  await settle()

  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  await h.key(UP)
  expect(h.detached()).toEqual([])
  await h.type('older, edited')
  expect(h.detached()).toEqual(['/tmp/a.png'])
})

it('a paste opened with Ctrl+P and saved in the editor runs nothing; a typed draft saved there still does', async () => {
  vi.stubEnv('VISUAL', 'true')
  const h = mount()

  await h.paste(PASTE)
  h.composer.actions.togglePaste(1)
  await settle()
  await h.composer.actions.openEditor()
  await settle()
  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual([PASTE])
  expect(h.sys).toHaveBeenCalledWith(UNTYPED)

  patchUiState({ busy: false })
  await h.type('at {!date}')
  await h.composer.actions.openEditor()
  await settle()
  expect(h.commands()).toEqual(['date'])
})

it.each(['suggestion', 'opened paste'])('undo brings an erased %s back as text that was not typed', async what => {
  const h = mount({ line: true, suggestion: 'note {!echo x}' })

  if (what === 'suggestion') {
    await h.key('\t')
  } else {
    await h.paste(PASTE)
    h.composer.actions.togglePaste(1)
    await settle()
  }

  const text = h.shown

  while (h.shown) {
    await h.key(CLEAR_LINE)
    await h.key('\x7f')
  }

  while (h.shown !== text) {
    const before = h.shown
    await h.key(UNDO)
    expect(h.shown).not.toBe(before)
  }

  await h.key('\r')
  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual([text])

  // The next draft is typed, also after an undo in it.
  patchUiState({ busy: false })
  await h.key('!date')
  await h.key('s')
  await h.key(UNDO)
  await h.key('\r')
  expect(h.commands()).toEqual(['date'])
})

it('an image attached to both the draft and the recalled entry stays attached for the draft', async () => {
  const h = mount(attachPng)

  await h.type('older')
  await h.enter()
  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  await h.key(UP)
  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  await h.key(DOWN)

  expect(h.composer.refs.tokensRef.current).toMatchObject([{ path: '/tmp/a.png' }])
  expect(h.detached()).toEqual([])
})

it('undo in a selected typed row makes the row data when it brings an opened paste back', async () => {
  const h = mount({ line: true })

  await h.paste(PASTE)
  h.composer.actions.enqueue(PASTE, h.shown, undefined, undefined, typedInput([...h.composer.refs.tokensRef.current]))
  h.composer.actions.clearIn()
  h.composer.actions.setQueueEdit(0)
  h.composer.actions.setInput(h.composer.actions.queueDraft(0))
  await settle()
  h.composer.actions.togglePaste(1)
  await settle()

  while (h.shown) {
    await h.key(CLEAR_LINE)
    await h.key('\x7f')
  }

  expect(h.composer.refs.queueEditRef.current).toBe(0)

  while (h.shown !== PASTE) {
    const before = h.shown
    await h.key(UNDO)
    expect(h.shown).not.toBe(before)
  }

  await h.key('\r')
  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual([PASTE])
})

it('Ctrl+C on a recalled entry detaches the image of the draft it set aside', async () => {
  const h = mount(attachPng)

  await h.type('older')
  await h.enter()
  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  await h.key(UP)
  expect(h.shown).toBe('older')
  await h.key('\x03')

  expect(h.shown).toBe('')
  expect(h.detached()).toEqual(['/tmp/a.png'])
})

it('a recalled entry that could not be saved is not sent, and ↓ still brings the draft back with its image', async () => {
  const h = mount(attachPng)

  await h.type('older')
  await h.enter()
  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  const draft = h.shown
  await h.key(UP)
  rmSync(join(home, 'tui-pending-inputs'), { force: true, recursive: true })
  writeFileSync(join(home, 'tui-pending-inputs'), '')
  await h.enter()
  expect(h.sys).toHaveBeenCalledWith(expect.stringContaining('draft kept'))
  expect(h.prompts()).toEqual(['older'])
  expect(h.shown).toBe('older')

  await h.key(DOWN)
  expect(h.shown).toBe(draft)
  expect(h.composer.refs.tokensRef.current).toMatchObject([{ path: '/tmp/a.png' }])
  expect(h.detached()).toEqual([])
})

// Nothing these edits type holds a `!`: whatever command ran came from text the user did not type.
type Harness = ReturnType<typeof mount>
const pasted = (text: string) => `\x1b[200~${text}\x1b[201~`

/** Answers every completion request with one row, as the gateway does for a file, folder or name that holds a `!`. */
const completing = (text: string): Rpc => method =>
  method.startsWith('complete.') ? { items: [{ display: text, kind: 'skill', meta: '', text }] } : undefined

/** Types `text` and waits for the completion menu, however long a loaded runner takes to open it. */
const openMenu = async (h: Harness, text: string) => {
  await h.key(text, 5)
  await vi.waitFor(() => expect(h.composer.state.completions).not.toEqual([]), { interval: 5, timeout: 4000 })
  await settle()
}

const EDITS: Record<string, (h: Harness) => Promise<unknown>> = {
  'accept completion': async h => {
    await openMenu(h, ' @n')
    await h.key('\t', 5)
  },
  'accept completion with Enter': async h => {
    await openMenu(h, ' @n')
    await h.key('\r', 5)
  },
  'accept suggestion': h => h.key('\t', 5),
  backspace: h => h.key('\x7f', 5),
  'continue line': async h => {
    await h.key('\\', 5)
    await h.key('\r', 5)
  },
  down: h => h.key(DOWN, 5),
  editor: h => h.composer.actions.openEditor(),
  enter: async h => {
    await h.key('\r', 5)
    patchUiState({ busy: false })
  },
  'erase before cursor': h => h.key(CLEAR_LINE, 5),
  'erase after cursor': h => h.key('\x0b', 5),
  esc: h => h.key('\x1b'),
  home: h => h.key('\x01', 5),
  'open or fold paste': async h => h.composer.actions.togglePaste(h.shown.length),
  'paste !cmd': h => h.key(pasted('!id'), 5),
  'paste lines': h => h.key(pasted('{!id} a\nb\nc\nd\n{!id}'), 5),
  'paste marker': h => h.key(pasted('see {!id}'), 5),
  'queue a row that was not typed': async h => h.composer.actions.enqueue('note {!id}'),
  redo: h => h.key(isMac ? '\x1b[121;9u' : '\x19', 5),
  type: h => h.key('w', 5),
  undo: h => h.key(UNDO, 5),
  up: h => h.key(UP, 5)
}

/** An editor that keeps what it opened in `seen` and saves it unchanged; a whole `/prompt` line would open it again, forever. */
const stubEditor = () => {
  const editor = join(home, 'editor.sh')
  const seen = join(home, 'seen')
  writeFileSync(editor, `#!/bin/sh\ncat "$1" > ${seen}\n! grep -q '^/prompt' "$1"\n`, { mode: 0o755 })
  vi.stubEnv('VISUAL', editor)

  return seen
}

const runEdits = async (edits: string[], suggestion = 'try {!id}') => {
  stubEditor()
  const h = mount({ line: true, rpc: completing('@file:notes/{!id}.md'), suggestion })

  for (const edit of edits) {
    await EDITS[edit]!(h)
    await settle()
  }

  await EDITS.enter!(h)

  // The first Enter can accept an open completion.
  if (h.shown) {
    await EDITS.enter!(h)
  }

  return h
}

it.each([
  ['98da250dd593: undo after Esc on an emptied queued row', ['queue a row that was not typed', 'up', 'erase before cursor', 'esc', 'undo']],
  ['323d99bfcb31: undo after the first line of an opened paste was erased', ['paste lines', 'open or fold paste', 'home', 'erase after cursor', 'undo']],
  ['a pasted line with a marker', ['paste marker']],
  ['a pasted !cmd', ['paste !cmd']],
  ['a pasted !cmd, erased and undone', ['paste !cmd', 'erase before cursor', 'undo']],
  ['a pasted !cmd recalled with ↑', ['paste !cmd', 'enter', 'up']],
  ['a pasted marker saved in the editor', ['paste marker', 'editor']],
  ['a pasted marker after a continued line', ['type', 'continue line', 'paste marker']],
  ['an accepted completion', ['accept completion']],
  ['an accepted completion, erased and undone', ['accept completion', 'erase before cursor', 'undo']],
  ['an accepted completion recalled with ↑', ['accept completion', 'enter', 'up']],
  ['an accepted completion after a continued line', ['accept completion', 'continue line', 'type']]
])('text the user did not type runs nothing: %s', async (_name, edits) => {
  const h = await runEdits(edits)

  expect(h.commands()).toEqual([])
  expect(h.prompts().join()).toContain('!id')
})

it('no sequence of edits runs a command the user did not type', async () => {
  const names = Object.keys(EDITS)
  let seed = 2696

  const next = (n: number) => {
    seed = (seed * 1103515245 + 12345) % 2147483648

    return Math.floor((seed / 2147483648) * n)
  }

  for (let run = 0; run < Number(process.env.COMPOSER_EDIT_RUNS ?? 40); run++) {
    const edits = Array.from({ length: 4 + next(9) }, () => names[next(names.length)]!)
    const h = await runEdits(edits, run % 2 ? 'try {!id}' : '/prompt {!id}')

    expect({ edits, ran: h.commands() }).toEqual({ edits, ran: [] })
    unmount()
    resetUiState()
    patchUiState({ busyInputMode: 'queue', info: { stored_session_id: 'stored' } as any, sid: 'owner' })
    rmSync(join(home, '.hermes_history'), { force: true })
    rmSync(join(home, 'tui-pending-inputs'), { force: true, recursive: true })
  }
}, 120_000)

it.each([
  ['beside a pasted word', async (h: Harness) => {
    await h.key('{!date} ')
    await h.key(pasted('https://example.com'))
  }],
  ['around a pasted command', async (h: Harness) => {
    await h.key('{!')
    await h.key(pasted('date'))
    await h.key('}')
  }],
  // Prism 78edf5b36436.
  ['with an undo in it, after an opened paste was saved in the editor', async (h: Harness) => {
    vi.stubEnv('VISUAL', 'true')
    await h.paste(PASTE)
    h.composer.actions.togglePaste(1)
    await settle()
    await h.composer.actions.openEditor()
    await settle()
    patchUiState({ busy: false })
    await h.key('!date')
    await h.key('s')
    await h.key(UNDO)
  }]
])('a marker the user typed runs %s', async (_name, edit) => {
  const h = mount({ line: true })

  await edit(h)
  await h.key('\r')
  expect(h.commands()).toEqual(['date'])
})

it('Enter and ↑ in one read keep the continued line and its paste (Prism 801b0b86cef2)', async () => {
  const h = mount({ line: true })

  await h.key('older')
  await h.key('\r')
  patchUiState({ busy: false })
  await h.key(pasted(PASTE))
  await h.key('\\')
  await h.key(`\r${UP}`)
  expect(h.shown).toBe('')
  await h.key('end')
  await h.key('\r')

  expect(h.prompts()).toEqual(['older', `${PASTE}\nend`])
})

it.each(['idle', 'busy'])('a set-aside image is detached before the sent entry can stage it again (%s, Prism b1b129524da5)', async when => {
  const h = mount(attachPng)

  await h.type('see /tmp/a.png')
  await h.enter()
  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  await h.key(UP)
  patchUiState({ busy: when === 'busy', busyInputMode: 'interrupt' })
  await h.enter()

  expect(h.calls().filter(name => /detect_drop|detach|submit/.test(name)).slice(2)).toEqual(['image.detach', 'input.detect_drop', 'prompt.submit'])
})

it.each([['Ctrl+C', ['\x03']], ['Esc Esc', ['\x1b', '\x1b']]])('%s on a draft detaches the image it shows; a send keeps it', async (_name, keys) => {
  const h = mount(attachPng)

  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()
  await h.enter()
  expect(h.detached()).toEqual([])

  await h.composer.actions.attachImagePath('/tmp/a.png')
  await settle()

  for (const key of keys) {
    await h.key(key)
  }

  expect(h.shown).toBe('')
  expect(h.detached()).toEqual(['/tmp/a.png'])
})

it('a continued draft saved in the editor is sent once, not with its first lines twice', async () => {
  stubEditor()
  const h = mount({ line: true })

  await h.key('one\\')
  await h.key('\r')
  await h.key('two')
  await h.composer.actions.openEditor()
  await settle()

  expect(h.prompts()).toEqual(['one\ntwo'])
})

it('/prompt <text> opens the editor with <text>, a paste in it still a paste', async () => {
  const seen = stubEditor()
  const h = mount()

  await h.type('/prompt at {!date} ')
  await h.paste(PASTE)
  const [, label] = h.shown.split('} ')
  await h.enter()

  expect(readFileSync(seen, 'utf8')).toBe(`at {!date} ${label}`)
  expect(h.commands()).toEqual(['date'])
  expect(h.prompts()).toEqual([`at OUT ${PASTE}`])
})

// The path and /personality rows are what complete.path and complete.slash answer for such names on disk and in config.
it.each(
  [
    ['a file', 'see @x', '@file:x{!id}.md', 'see @file:x{!id}.md'],
    ['a folder', 'see @di', '@folder:dir{!id}/', 'see @folder:dir{!id}/'],
    ['a relative path', 'see ./x', './x{!id}.md', 'see ./x{!id}.md'],
    ['an absolute path that becomes the whole line', '/srv/work/', '!id', '!id'],
    ['a plugin reference', 'see @gh:x', '@gh:{!id}', 'see @gh:{!id}'],
    ['a skill in a message', 'use /sk', '/sk{!id}', 'use /sk{!id}'],
    ['a slash argument', '/personality p', 'p{!id}', '/personality p{!id}']
  ].flatMap(([kind, ...row]) => [[`Tab: ${kind}`, '\t', ...row], [`Enter: ${kind}`, '\r', ...row]])
)('an accepted completion runs nothing (%s)', async (_name, accept, typed, row, text) => {
  const replaceFrom = typed!.lastIndexOf(' ') + 1
  const h = mount({
    line: true,
    rpc: method => (method.startsWith('complete.') ? { ...(completing(row!)(method, {}) as object), replace_from: replaceFrom } : undefined)
  })

  await openMenu(h, typed!)
  await h.key(accept!)
  expect(h.shown).toBe(text)
  await h.key('\r')

  expect(h.shown).toBe('')
  expect(h.commands()).toEqual([])
  expect(h.prompts()).toEqual(text!.startsWith('/') ? [] : [text])
})

it.each([['Tab', '\t'], ['Enter', '\r']])('a completion without a `!` accepted with %s leaves a typed marker running', async (_name, accept) => {
  const h = mount({ line: true, rpc: completing('@file:notes.md') })

  await openMenu(h, '{!date} @no')
  await h.key(accept)
  expect(h.shown).toBe('{!date} @file:notes.md')
  await h.key('\r')

  expect(h.commands()).toEqual(['date'])
  expect(h.prompts()).toEqual(['OUT @file:notes.md'])
})

it.each([['draft', '!id'], ['draft', 'run {!id}'], ['direct', '!id'], ['direct', 'run {!id}']] as const)(
  'a dictated text runs nothing (voice.submit_mode %s): %s',
  async (mode, text) => {
    const h = mount({ line: true })

    await h.dictate(text, mode)

    if (mode === 'draft') {
      expect(h.shown).toBe(text)
      await h.key('\r')
    }

    expect(h.commands()).toEqual([])
    expect(h.prompts()).toEqual([text])

    patchUiState({ busy: false })
    await h.key('!date')
    await h.key('\r')
    expect(h.commands()).toEqual(['date'])
  }
)

it.each([
  ['a path that is no attachment', (path: string) => ({ 'input.detect_drop': { matched: true, text: path } }), '/tmp/{!id}.txt', '/tmp/{!id}.txt'],
  ['an image with a caption', () => ({ 'image.attach': { attached: true, name: 'a.png', path: '/tmp/a.png', remainder: '{!id}' } }), '/tmp/a.png {!id}', '[[ Image 1 ]] {!id}'],
  ['a clip', () => ({ 'media.attach': { attached: true, kind: 'audio', name: '{!id}.mp3', path: '/tmp/{!id}.mp3' } }), '/tmp/{!id}.mp3', '[[ Audio: ']
])('a dropped path runs nothing: %s', async (_name, answers, dropped, shown) => {
  const h = mount({ line: true, rpc: method => (answers(dropped) as Record<string, unknown>)[method] })

  await h.key(pasted(dropped))
  expect(h.shown).toContain(shown)
  await h.key('\r')

  expect(h.commands()).toEqual([])
  expect(h.prompts()).toHaveLength(1)
})
