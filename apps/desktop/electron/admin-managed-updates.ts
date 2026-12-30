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
