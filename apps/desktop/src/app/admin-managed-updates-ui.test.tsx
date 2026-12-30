// The update entry points a person can see, on a managed build (HERMES_DESKTOP_MANAGED=1) and on a
// stock one, with an update waiting for both the app and the machine it is connected to.
import { cleanup, render, renderHook, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { DesktopRegistryConnection, HermesConnection } from '@/global'
import type * as HermesApi from '@/hermes'
import { en } from '@/i18n/en'
import { desktopSlashUnavailableMessage } from '@/lib/desktop-slash-commands'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $machineVersions } from '@/store/machine-versions'
import { setConnection } from '@/store/session'
import { $shellChoice } from '@/store/shell-variant'
import { $backendUpdateStatus, $desktopVersion, $updateStatus } from '@/store/updates'

import { CommandCenterView } from './command-center'
import { useUpdateRowLabel } from './command-palette/use-update-row-label'
import { PortalUpdateRow } from './redesign/portal-update-row'
import { AboutSettings } from './settings/about-settings'

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<typeof HermesApi>()),
  getLogs: vi.fn(async () => ({ lines: [] })),
  getStatus: vi.fn(async () => ({ active_sessions: 0, gateway_running: true, version: '1.0.0' }))
}))

const NOTE = 'Updates on this computer are installed by your administrator'
const waiting = { behind: 2, currentVersion: '1.0.0', fetchedAt: 1, supported: true, targetSha: 'a' }

function install(adminManagedUpdates: boolean): void {
  window.hermesDesktop = {
    adminManagedUpdates,
    api: vi.fn(async () => ({})),
    connections: { updateAll: vi.fn(), updateManaged: vi.fn() },
    updates: { apply: vi.fn(), check: vi.fn(async () => waiting), onProgress: () => () => {} }
  } as never

  const machine = (id: string) =>
    ({ id, kind: id === 'local' ? 'local' : 'remote', label: id, url: `http://${id}:9119` }) as unknown as DesktopRegistryConnection

  $connectionsRegistry.set({ connections: [machine('local'), machine('fleet')] } as never)
  setConnection({ baseUrl: 'http://fleet:9119', connectionId: 'fleet', mode: 'remote' } as HermesConnection)
  $updateStatus.set(waiting)
  $backendUpdateStatus.set(waiting)
  $desktopVersion.set({ appVersion: '1.0.0', backendVersion: '1.0.0', platform: 'darwin' } as never)
}

beforeEach(() => localStorage.clear())

afterEach(() => {
  cleanup()
  $shellChoice.set(null)
  $connectionsRegistry.set(null)
  $machineVersions.set({})
  $updateStatus.set(null)
  $backendUpdateStatus.set(null)
  $desktopVersion.set(null)
  setConnection(null)
})

/** Every button on screen that names an update. */
const updateButtons = () => screen.queryAllByRole('button').filter(button => /update/i.test(button.textContent ?? ''))

describe.each([
  ['classic', false],
  ['redesign', true]
])('About, %s shell', (_name, redesign) => {
  it('managed: one line and the version, no control', () => {
    install(true)
    $shellChoice.set(redesign)
    render(<AboutSettings subpage="updates" />)

    expect(screen.getAllByText(NOTE)).toHaveLength(1)
    expect(screen.getAllByText(en.settings.about.updates)).toHaveLength(1)
    expect(screen.getAllByText(/1\.0\.0/).length).toBeGreaterThan(0)
    expect(updateButtons()).toEqual([])
  })

  it('stock: the update controls, without the line', () => {
    install(false)
    $shellChoice.set(redesign)
    render(<AboutSettings subpage="updates" />)

    expect(screen.queryByText(NOTE)).toBeNull()
    expect(updateButtons().length).toBeGreaterThan(0)
  })
})

it.each([
  [true, 0],
  [false, 1]
])('Command Center with managed=%s shows %i Update buttons', async (managed, count) => {
  install(managed)
  render(
    <MemoryRouter>
      <CommandCenterView initialSection="system" onClose={vi.fn()} onDeleteSession={vi.fn()} onOpenSession={vi.fn()} />
    </MemoryRouter>
  )

  await screen.findByRole('button', { name: en.commandCenter.restartGateway })
  expect(screen.queryAllByRole('button', { name: en.commandCenter.updateHermes })).toHaveLength(count)
})

it('the palette row and the rail row exist only on a stock build', () => {
  install(true)
  expect(renderHook(() => useUpdateRowLabel()).result.current).toBeNull()
  expect(render(<PortalUpdateRow />).container.innerHTML).toBe('')
  cleanup()

  install(false)
  expect(renderHook(() => useUpdateRowLabel()).result.current).not.toBeNull()
  expect(render(<PortalUpdateRow />).container.querySelector('[data-slot="global-nav-update"]')).not.toBeNull()
})

it('/update in a chat names the administrator only on a managed build', () => {
  install(true)
  expect(desktopSlashUnavailableMessage('/update')).toBe(NOTE)
  expect(desktopSlashUnavailableMessage('/restart')).toBe('/restart is only used from messaging platforms.')

  install(false)
  expect(desktopSlashUnavailableMessage('/update')).toBe('/update is only available in the terminal interface.')
})
