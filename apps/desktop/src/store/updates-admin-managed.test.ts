// @vitest-environment jsdom
// A managed build (HERMES_DESKTOP_MANAGED=1) schedules no update check and starts no update; the
// same calls on a stock build do.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import type { DesktopRegistryConnection, HermesConnection } from '@/global'

const checkHermesUpdate = vi.hoisted(() => vi.fn())
const updateHermes = vi.hoisted(() => vi.fn())
const notify = vi.hoisted(() => vi.fn())

vi.mock('@/api/system', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  checkHermesUpdate
}))
vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  checkHermesUpdate,
  getActionStatus: vi.fn().mockResolvedValue({ lines: [], running: false }),
  updateHermes
}))
vi.mock('@/store/notifications', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  dismissNotification: vi.fn(),
  notify
}))

const updates = await import('./updates')
const { $connectionsRegistry } = await import('./connection-registry-state')
const { $machineVersions, refreshMachineVersions } = await import('./machine-versions')
const { managedUpdatesSupported } = await import('./managed-updates')
const { $updateSignal } = await import('./update-signal')
const { setConnection } = await import('./session')
const { OTHER_SUBPAGES } = await import('@/app/settings/other-subpages')

const check = vi.fn()
const apply = vi.fn()

function install(adminManagedUpdates: boolean): void {
  window.hermesDesktop = {
    adminManagedUpdates,
    connections: { updateAll: vi.fn(), updateManaged: vi.fn() },
    getVersion: vi.fn().mockResolvedValue({ appVersion: '1.0.0' }),
    updates: { apply, check, onProgress: () => () => {} }
  } as never
  // After the bridge, which is there before any connection in the app too.
  setConnection({ baseUrl: 'http://fleet:9119', connectionId: 'fleet', mode: 'remote' } as HermesConnection)
}

const settle = () => vi.advanceTimersByTimeAsync(5_000)

beforeEach(() => {
  vi.useFakeTimers()
  vi.clearAllMocks()
  localStorage.clear()
  check.mockResolvedValue({ behind: 2, supported: true, targetSha: 'a' })
  apply.mockResolvedValue({ ok: true })
  checkHermesUpdate.mockResolvedValue({ behind: 1, can_apply: true, current_version: '1', update_available: true })
  $connectionsRegistry.set({
    connections: [{ id: 'fleet', kind: 'remote', label: 'Fleet', url: 'http://fleet:9119' } as unknown as DesktopRegistryConnection]
  } as never)
})

afterEach(() => {
  updates.stopUpdatePoller()
  updates.$updateStatus.set(null)
  updates.$backendUpdateStatus.set(null)
  updates.$updateOverlayOpen.set(false)
  $machineVersions.set({})
  $connectionsRegistry.set(null)
  setConnection(null)
  vi.useRealTimers()
})

it('managed: never checks, on start, on the timer, on focus or on a click', async () => {
  install(true)
  // Nothing a user can write turns it back on.
  localStorage.setItem('hermes.updates.last-passive-check', '0')

  updates.startUpdatePoller()
  await settle()
  await vi.advanceTimersByTimeAsync(3 * updates.BACKGROUND_UPDATE_CHECK_MS)
  window.dispatchEvent(new Event('focus'))
  await updates.checkUpdates({ force: true })
  await updates.checkBackendUpdates({ force: true })
  await refreshMachineVersions({ force: true, interactive: true })
  await settle()

  expect(check).not.toHaveBeenCalled()
  expect(checkHermesUpdate).not.toHaveBeenCalled()
  // The running version still shows.
  expect(updates.$desktopVersion.get()?.appVersion).toBe('1.0.0')
})

it('managed: nothing announces, opens or starts an update', async () => {
  install(true)
  // Even a status that says one is waiting.
  updates.$updateStatus.set({ behind: 2, supported: true, targetSha: 'a' })
  updates.$backendUpdateStatus.set({ behind: 2, supported: true, targetSha: 'b' })

  updates.maybeNotifyUpdateAvailable(updates.$updateStatus.get(), 'client')
  updates.maybeNotifyUpdateAvailable(updates.$backendUpdateStatus.get(), 'backend')
  updates.reportBackendContract(updates.REQUIRED_BACKEND_CONTRACT - 1)
  updates.reportBackendContract(updates.REQUIRED_BACKEND_CONTRACT + 1)
  updates.openUpdatesWindow('client')
  updates.openUpdatesWindow()
  updates.startActiveUpdate()
  updates.requestActiveUpdate()
  await updates.applyUpdates()
  await updates.applyBackendUpdate()
  await updates.forceBackendUpdate()
  await settle()

  expect(notify).not.toHaveBeenCalled()
  expect($updateSignal.get()).toBeNull()
  expect(updates.$updateOverlayOpen.get()).toBe(false)
  expect(apply).not.toHaveBeenCalled()
  expect(updateHermes).not.toHaveBeenCalled()
  expect(managedUpdatesSupported()).toBe(false)
  expect(OTHER_SUBPAGES.gateway.find(page => page.id === 'managed-updates')?.available?.()).toBe(false)
})

it('stock: checks on start and on the daily timer, and announces what it finds', async () => {
  install(false)
  updates.startUpdatePoller()
  await settle()

  expect(check).toHaveBeenCalledTimes(1)
  expect(checkHermesUpdate).toHaveBeenCalled()
  expect(notify).toHaveBeenCalled()
  expect($updateSignal.get()).toMatchObject({ phase: 'available' })
  expect(managedUpdatesSupported()).toBe(true)

  await vi.advanceTimersByTimeAsync(updates.BACKGROUND_UPDATE_CHECK_MS)
  expect(check).toHaveBeenCalledTimes(2)

  updates.openUpdatesWindow('client')
  expect(updates.$updateOverlayOpen.get()).toBe(true)
})
