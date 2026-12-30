import { expect, it, vi } from 'vitest'

import { buildStampPayload } from '../scripts/write-build-stamp.mjs'

import { ADMIN_MANAGED_UPDATE_MESSAGE, adminManagesUpdates, checkForUpdatesMenuItems } from './admin-managed-updates'
import { assertSourceUpdateChannel } from './app-version'
import type { InstallStamp } from './install-stamp'
import { resolveUpdaterMechanism } from './updater'
import { ExternalStrategy } from './updater/external'

const provenance = { commit: 'a'.repeat(40), branch: 'main', dirty: false, source: 'local' }
const runtime = { commands: { hermes: 'bin/hermes' } }

const stampFor = (env: Record<string, string>, platform: NodeJS.Platform = 'darwin') =>
  buildStampPayload(provenance, env, platform, { runtime }) as InstallStamp

it.each(['', 'light', 'bundled'])('a managed "%s" build has no in-app updater, channel switch or menu entry', async variant => {
  for (const platform of ['darwin', 'win32', 'linux'] as const) {
    const stamp = stampFor({ HERMES_DESKTOP_VARIANT: variant, HERMES_DESKTOP_MANAGED: '1' }, platform)

    expect(adminManagesUpdates(stamp)).toBe(true)
    expect(resolveUpdaterMechanism({ platform, source: stamp.source, updateMechanism: stamp.updateMechanism })).toBe('external')
    expect(checkForUpdatesMenuItems(vi.fn(), stamp)).toEqual([])
    expect(() => assertSourceUpdateChannel(stamp)).toThrow(ADMIN_MANAGED_UPDATE_MESSAGE)

    const strategy = new ExternalStrategy(stamp)
    expect(await strategy.check()).toMatchObject({ supported: false, message: ADMIN_MANAGED_UPDATE_MESSAGE })
    expect(await strategy.apply()).toMatchObject({ ok: false, error: 'admin-managed' })
  }
})

it.each([undefined, '', '0'])('HERMES_DESKTOP_MANAGED=%s leaves the stock stamp and menu', value => {
  const stamp = stampFor(value === undefined ? {} : { HERMES_DESKTOP_MANAGED: value })
  const open = vi.fn()
  const items = checkForUpdatesMenuItems(open, stamp)

  expect(stamp).not.toHaveProperty('adminManagedUpdates')
  expect(stamp.updateMechanism).toBe('self')
  expect(adminManagesUpdates(stamp)).toBe(false)
  expect(items.map(item => item.label)).toEqual(['Check for Updates…'])
  ;(items[0].click as () => void)()
  expect(open).toHaveBeenCalledOnce()
  expect(() => assertSourceUpdateChannel(stamp)).not.toThrow()
})

it('refuses a flag value it does not know, and a build with its own update owner', () => {
  expect(() => stampFor({ HERMES_DESKTOP_MANAGED: 'yes' })).toThrow(/HERMES_DESKTOP_MANAGED/)
  expect(() => stampFor({ HERMES_DESKTOP_VARIANT: 'store', HERMES_DESKTOP_MANAGED: '1' })).toThrow(/Store/)
})
