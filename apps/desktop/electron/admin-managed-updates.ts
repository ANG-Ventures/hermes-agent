// admin-managed-updates.ts: builds whose updates an administrator installs.
//
// HERMES_DESKTOP_MANAGED=1 at build time records `adminManagedUpdates` in the
// install stamp, which is baked into main and preload. It is a constant of the
// artifact: no setting, environment variable or file on the machine changes it.

import type { MenuItemConstructorOptions } from 'electron'

import { INSTALL_STAMP, type InstallStamp } from './install-stamp'

type ManagedStamp = Readonly<Pick<InstallStamp, 'adminManagedUpdates'>> | null

export const ADMIN_MANAGED_UPDATE_MESSAGE = 'Updates on this computer are installed by your administrator'

export function adminManagesUpdates(stamp: ManagedStamp = INSTALL_STAMP): boolean {
  return stamp?.adminManagedUpdates === true
}

/** The native menus' "Check for Updates…" entry; none on an administrator-managed build. */
export function checkForUpdatesMenuItems(
  open: () => void,
  stamp: ManagedStamp = INSTALL_STAMP
): MenuItemConstructorOptions[] {
  return adminManagesUpdates(stamp) ? [] : [{ label: 'Check for Updates…', click: () => open() }]
}

/** The Help menu. The update entry is all it holds, so without one there is no menu. */
export function helpMenu(items: MenuItemConstructorOptions[]): MenuItemConstructorOptions[] {
  return items.length > 0 ? [{ label: 'Help', role: 'help', submenu: items }] : []
}

/** Refuses to start any update from an administrator-managed build. */
export function assertUpdatesAllowed(stamp: ManagedStamp = INSTALL_STAMP): void {
  if (adminManagesUpdates(stamp)) {
    throw new Error(ADMIN_MANAGED_UPDATE_MESSAGE)
  }
}

/** Refuses a request that would change a connected machine's version (apply, channel, cancel); reads pass. */
export function assertUpdateRequestAllowed(
  request: { method?: string; path?: string } | null | undefined,
  stamp: ManagedStamp = INSTALL_STAMP
): void {
  if ((request?.method ?? 'GET').toUpperCase() === 'GET') {
    return
  }

  const { pathname } = new URL(request?.path ?? '', 'http://backend.invalid')

  if (/^\/api\/hermes\/update(\/|$)/.test(pathname)) {
    assertUpdatesAllowed(stamp)
  }
}
