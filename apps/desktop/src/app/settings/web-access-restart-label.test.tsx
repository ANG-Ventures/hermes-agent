vi.mock('@/store/profile', async (): Promise<object> => {
  const { atom } = await import('nanostores')

  return {
    $activeGatewayProfile: atom<string>('default'),
    $profiles: atom<Array<{ name: string; is_default?: boolean }>>([]),
    normalizeProfileKey: (profile: string | null): string => profile || 'default'
  }
})
vi.mock('@/hermes', () => ({
  getProfiles: vi.fn(async () => ({ profiles: [] })),
  getWebAccessStatus: vi.fn(),
  restartWebAccess: vi.fn(),
  setApiRequestProfile: vi.fn(),
  startWebAccess: vi.fn(),
  stopWebAccess: vi.fn()
}))

import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { WebAccessStatus } from '@/api/webapp-access'
import * as hermes from '@/hermes'
import { I18nProvider } from '@/i18n'
import { queryClient } from '@/lib/query-client'
import { $notifications, clearNotifications } from '@/store/notifications'
import { $shellChoice } from '@/store/shell-variant'

import { WebAccessSettings } from './web-access-settings'

// Fork feature (Ace 2026-12-25, docs/sync/fork-features.json): Start and Stop restart the gateway, so
// the buttons say so. Upstream labels them "Start" and "Stop".
const mocked = vi.mocked(hermes)

const OFF: WebAccessStatus = {
  enabled: false,
  gateway: { reason: null, state: 'off', url: null },
  lan_address: '192.168.1.50',
  mode: null,
  nous_signed_in: true,
  port: 9120,
  public_url: ''
}

const SERVING: WebAccessStatus = {
  ...OFF,
  enabled: true,
  gateway: { reason: null, state: 'serving', url: 'http://192.168.1.50:9120' },
  mode: 'lan'
}

function renderPane(status: WebAccessStatus) {
  mocked.getWebAccessStatus.mockResolvedValue(status)

  return render(
    <QueryClientProvider client={queryClient}>
      <I18nProvider>
        <WebAccessSettings />
      </I18nProvider>
    </QueryClientProvider>
  )
}

beforeEach(() => queryClient.clear())

afterEach(() => {
  cleanup()
  queryClient.clear()
  clearNotifications()
  $shellChoice.set(null)
  mocked.getWebAccessStatus.mockReset()
  mocked.startWebAccess.mockReset()
})

describe.each([
  { noun: 'gateway', redesign: false, shell: 'classic' },
  { noun: 'Hermes', redesign: true, shell: 'redesign' }
])('Web Access says it restarts the gateway ($shell shell)', ({ noun, redesign }) => {
  beforeEach(() => $shellChoice.set(redesign))

  it('on the Start button and the text beside it', async () => {
    renderPane(OFF)

    expect(await screen.findByRole('button', { name: `Start and restart ${noun}` })).toBeTruthy()
    expect(screen.getByText(/This restarts (the gateway|Hermes)\./)).toBeTruthy()
  })

  it('on the Stop button', async () => {
    renderPane(SERVING)

    expect(await screen.findByRole('button', { name: `Stop and restart ${noun}` })).toBeTruthy()
  })

  it('and that a change a running chat held off waits for the user to restart it', async () => {
    const held: WebAccessStatus = { ...OFF, enabled: true, mode: 'lan' }
    mocked.startWebAccess.mockResolvedValue({
      ...held,
      restart_busy: true,
      restart_error: 'busy',
      restart_started: false
    })
    renderPane(OFF)
    const start = await screen.findByRole('button', { name: /^Start/ })
    mocked.getWebAccessStatus.mockResolvedValue(held)

    fireEvent.click(start)

    await waitFor(() => expect($notifications.get()).toHaveLength(1))
    expect($notifications.get()[0].message).toMatch(/A chat is running, so the change waits for .+ to be idle/)
    expect(screen.getByText(new RegExp(`after you choose Restart ${noun}\\.`))).toBeTruthy()
    expect(screen.getByRole('button', { name: `Restart ${noun}` })).toBeTruthy()
  })

  it('and that a held-off Stop keeps serving until the user restarts it', async () => {
    renderPane({ ...SERVING, enabled: false })

    expect(await screen.findByText(new RegExp(`until you choose Restart ${noun}\\.`))).toBeTruthy()
    expect(screen.getByRole('button', { name: `Restart ${noun}` })).toBeTruthy()
  })
})
