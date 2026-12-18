import { describe, expect, it, vi } from 'vitest'

import { effortLevelFromModelArg, sessionCommands } from '../app/slash/commands/session.js'

// Fork, Ace 2026-12-07: `/m high` is a typo for `/reasoning high`. Red if the TUI /model handler stops
// routing a bare effort word to config.set reasoning (it used to send config.set model "high").
const modelCommand = sessionCommands.find(cmd => cmd.name === 'model')!

const guarded =
  <T>(fn: (r: T) => void) =>
  (r: null | T) => {
    if (r) {
      fn(r)
    }
  }

const runModel = async (arg: string) => {
  const rpc = vi.fn((_method: string, params: { key: string; value: string }) =>
    Promise.resolve({ key: params.key, value: params.value })
  )

  const ctx = {
    gateway: { rpc },
    guarded,
    guardedErr: vi.fn(),
    local: { maybeWarn: vi.fn() },
    sid: 'sid-1',
    stale: () => false,
    transcript: { page: vi.fn(), panel: vi.fn(), sys: vi.fn() }
  }

  modelCommand.run(arg, ctx as any, 'm')
  await Promise.resolve()

  return rpc.mock.calls.map(([method, params]) => [method, params.key, params.value, (params as any).scope ?? ''])
}

describe('/model <effort> routes to reasoning', () => {
  it.each([
    ['high', 'high'],
    ['MED', 'medium'],
    ['x-high', 'xhigh'],
    ['max', 'max'],
    ['none', 'none'],
    ['h', 'high'],
    ['M', 'medium'],
    ['l', 'low'],
    ['xh', 'xhigh'],
    ['mx', 'max'],
    ['n', 'none']
  ])('/m %s sets reasoning %s, never the model', async (arg, level) => {
    expect(await runModel(arg)).toEqual([['config.set', 'reasoning', level, '']])
  })

  it('keeps --global', async () => {
    expect(await runModel('xhigh --global')).toEqual([['config.set', 'reasoning', 'xhigh', 'global']])
  })

  it.each(['opus', 'gpt-6-astra', 'high opus', 'highest', 'off', 'show', 'x', 'hi', 'o3'])('/m %s stays a model switch', async arg => {
    const calls = await runModel(arg)

    expect(calls[0]?.[1]).toBe('model')
  })

  it('matches the Python parser on the boundary cases', () => {
    expect(effortLevelFromModelArg('high --global')).toBe('high --global')
    expect(effortLevelFromModelArg('high --provider x')).toBeNull()
    expect(effortLevelFromModelArg('')).toBeNull()
  })
})
