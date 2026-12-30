import { expect, it, vi } from 'vitest'

import { buildStampPayload } from '../scripts/write-build-stamp.mjs'

import {
  ADMIN_MANAGED_UPDATE_MESSAGE,
  adminManagesUpdates,
  assertUpdateRequestAllowed,
  assertUpdatesAllowed,
  checkForUpdatesMenuItems,
  helpMenu
} from './admin-managed-updates'
import { appVersionInfo, assertSourceUpdateChannel } from './app-version'
import type { InstallStamp } from './install-stamp'
import { resolveUpdaterMechanism } from './updater'

const provenance = { commit: 'a'.repeat(40), branch: 'main', dirty: false, source: 'local' }
const runtime = { commands: { hermes: 'bin/hermes' } }

const stampFor = (env: Record<string, string>, platform: NodeJS.Platform = 'darwin') =>
  buildStampPayload(provenance, env, platform, { runtime }) as InstallStamp

it.each(['', 'light', 'bundled'])('a managed "%s" build has no in-app updater, channel switch or menu entry', variant => {
  for (const platform of ['darwin', 'win32', 'linux'] as const) {
    const stamp = stampFor({ HERMES_DESKTOP_VARIANT: variant, HERMES_DESKTOP_MANAGED: '1' }, platform)

    expect(adminManagesUpdates(stamp)).toBe(true)
    expect(resolveUpdaterMechanism({ platform, source: stamp.source, updateMechanism: stamp.updateMechanism })).toBe('external')
    expect(helpMenu(checkForUpdatesMenuItems(vi.fn(), stamp))).toEqual([])
    expect(() => assertUpdatesAllowed(stamp)).toThrow(ADMIN_MANAGED_UPDATE_MESSAGE)
    expect(() => assertSourceUpdateChannel(stamp)).toThrow(ADMIN_MANAGED_UPDATE_MESSAGE)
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
  expect(helpMenu(items)).toEqual([{ label: 'Help', role: 'help', submenu: items }])
  expect(() => assertUpdatesAllowed(stamp)).not.toThrow()
  ;(items[0].click as () => void)()
  expect(open).toHaveBeenCalledOnce()
  expect(() => assertSourceUpdateChannel(stamp)).not.toThrow()
})

it('refuses a flag value it does not know, and a build with its own update owner', () => {
  expect(() => stampFor({ HERMES_DESKTOP_MANAGED: 'yes' })).toThrow(/HERMES_DESKTOP_MANAGED/)
  expect(() => stampFor({ HERMES_DESKTOP_VARIANT: 'store', HERMES_DESKTOP_MANAGED: '1' })).toThrow(/Store/)
})

it('a managed app sends no update, channel or cancel request to a connected machine; a stock one does', () => {
  const managed = stampFor({ HERMES_DESKTOP_MANAGED: '1' })

  for (const path of ['/api/hermes/update', '/api/hermes/update?profile=x', '/api/hermes/update/channel', '/api/hermes/update/cancel']) {
    expect(() => assertUpdateRequestAllowed({ method: 'post', path }, managed)).toThrow(ADMIN_MANAGED_UPDATE_MESSAGE)
    expect(() => assertUpdateRequestAllowed({ method: 'POST', path }, stampFor({}))).not.toThrow()
  }

  // The backend's version comes from a read, and plugin and skill updates stay.
  expect(() => assertUpdateRequestAllowed({ path: '/api/hermes/update/check' }, managed)).not.toThrow()
  expect(() => assertUpdateRequestAllowed({ method: 'POST', path: '/api/skills/hub/update' }, managed)).not.toThrow()
})

it('a managed app names the version it was built as, not that of a checkout updated since', () => {
  const version = (env: Record<string, string>) =>
    appVersionInfo({ ...stampFor(env), displayVersion: '1.0.0' }, '2.0.0', '0.0.0').appVersion

  expect(version({ HERMES_DESKTOP_MANAGED: '1' })).toBe('1.0.0')
  expect(version({})).toBe('2.0.0')
})
