// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { en } from '@/i18n/en'
import { createClientSessionState } from '@/lib/chat-runtime'
import { setSessionYolo } from '@/lib/yolo-session'
import { $activeSessionId, $yoloActive, setYoloActive } from '@/store/session'

import { useSlashCommand } from './slash'
import type { GatewayRequest } from './utils'

afterEach(cleanup)

it.each([
  [{ value: '0' }, en.desktop.yoloSystem(false)],
  [{ value: '1' }, en.desktop.yoloSystem(true)],
  [{ value: '0', warning: 'off, but it may be on again' }, 'off, but it may be on again']
])('/yolo status says what the gateway says of the session: %o', async (answer, said) => {
  setYoloActive(false)
  const appendSessionTextMessage = vi.fn()
  const requestGateway = vi.fn(async () => answer)

  const { result } = renderHook(() =>
    useSlashCommand({
      activeSessionIdRef: { current: 'runtime-a' },
      selectedStoredSessionIdRef: { current: 'stored-a' },
      busyRef: { current: false },
      copy: en.desktop,
      createBackendSessionForSend: async () => null,
      getRoutedStoredSessionId: () => 'stored-a',
      getRuntimeIdForStoredSession: () => 'runtime-a',
      requestGateway: requestGateway as GatewayRequest,
      resumeStoredSession: vi.fn(),
      updateSessionState: vi.fn((_sid, updater) => updater(createClientSessionState())),
      submitPromptText: vi.fn(async () => true),
      appendSessionTextMessage,
      branchCurrentSession: async () => true,
      handleSkinCommand: () => '',
      handoffSession: async () => ({ ok: true }),
      openMemoryGraph: vi.fn(),
      refreshSessions: async () => undefined,
      startFreshSessionDraft: vi.fn()
    })
  )

  await act(async () => {
    await result.current('/yolo status')
  })

  expect(requestGateway).toHaveBeenCalledWith('config.get', { key: 'yolo', session_id: 'runtime-a' })
  expect(appendSessionTextMessage.mock.calls.map(call => call[2])).toEqual([said])
  // By now the user may have opened a draft, which this flag would arm.
  expect($yoloActive.get()).toBe(false)
})

it.each([
  ['runtime-a', true],
  [null, false]
])('an ON answered while %o is open shows there: %o', async (open, shown) => {
  setYoloActive(false)
  $activeSessionId.set(open)
  const on = await setSessionYolo((async () => ({ value: '1' })) as GatewayRequest, 'runtime-a', true)
  expect([on, $yoloActive.get()]).toEqual([true, shown])
  $activeSessionId.set(null)
  setYoloActive(false)
})
