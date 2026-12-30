// updater/external.ts — the steward-owned strategy.
//
// The stamp declares 'external' when the package owner handles updates
// without an in-app check or apply action.

import { ADMIN_MANAGED_UPDATE_MESSAGE, adminManagesUpdates } from '../admin-managed-updates'
import type { InstallStamp } from '../install-stamp'

import type { UpdaterApplyResultWire, UpdaterStatusWire } from './index'

export const EXTERNAL_UNSUPPORTED_MESSAGE = 'Updates are managed by the package owner outside this app.'

export const COMMIT_BUILD_UPDATE_MESSAGE: string =
  "This build doesn't get updates. Ask the developer who gave it to you for a new build."

export class ExternalStrategy {
  constructor(private readonly stamp: Pick<InstallStamp, 'adminManagedUpdates' | 'source'> | null = null) {}
  readonly mechanism = 'external' as const
  readonly supported = false

  async check(): Promise<UpdaterStatusWire> {
    if (adminManagesUpdates(this.stamp)) {
      return {
        supported: false,
        mechanism: 'external',
        reason: 'admin-managed',
        message: ADMIN_MANAGED_UPDATE_MESSAGE,
        fetchedAt: Date.now()
      }
    }

    return {
      supported: false,
      mechanism: 'external',
      reason: this.stamp?.source === 'commit-build' ? 'commit-build' : 'bundled-not-appinstaller',
      message: this.stamp?.source === 'commit-build' ? COMMIT_BUILD_UPDATE_MESSAGE : EXTERNAL_UNSUPPORTED_MESSAGE,
      fetchedAt: Date.now()
    }
  }

  async apply(): Promise<UpdaterApplyResultWire> {
    if (adminManagesUpdates(this.stamp)) {
      return { ok: false, mechanism: 'external', error: 'admin-managed', message: ADMIN_MANAGED_UPDATE_MESSAGE }
    }

    if (this.stamp?.source === 'commit-build') {
      return { ok: false, mechanism: 'external', error: 'commit-build', message: COMMIT_BUILD_UPDATE_MESSAGE }
    }

    return { ok: true, manual: true, bundled: true, mechanism: 'external' }
  }
}
