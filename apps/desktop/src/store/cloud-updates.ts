/**
 * Hermes Cloud owns updates for its agents: it replaces the agent's image, so
 * no in-app updater may be offered there. Two shapes reach a Cloud agent:
 *
 * - the Webapp served BY a Cloud agent (the tab's own origin is the agent):
 *   every update target is Cloud's, because the app itself comes from it;
 * - native Desktop CONNECTED to a Cloud agent: only the backend target is;
 *   the Desktop app on this machine still updates itself.
 *
 * An administrator-managed Desktop build (lib/admin-managed-updates.ts) has the same rule for
 * every target: nothing in the app updates it, so it takes the same gate.
 */

import { isHermesCloudUrl } from '@hermes/shared'
import { computed } from 'nanostores'

import type { HermesConnection } from '@/global'
import { adminManagesUpdates } from '@/lib/admin-managed-updates'
import { servedByHermesCloud } from '@/lib/hermes-cloud-host'
import type { UpdateTarget } from '@/lib/update-copy'
import { $connection } from '@/store/session'

/** Native Desktop whose active backend is a Hermes Cloud agent. */
export function connectedToHermesCloud(connection: HermesConnection | null): boolean {
  return connection?.mode === 'remote' && (connection.remoteKind === 'cloud' || isHermesCloudUrl(connection.baseUrl))
}

/** Whether Hermes Cloud (or, on a managed build, an administrator) owns updates for `target`. */
export function cloudOwnsUpdates(target: UpdateTarget, connection: HermesConnection | null = $connection.get()): boolean {
  return adminManagesUpdates() || servedByHermesCloud() || (target === 'backend' && connectedToHermesCloud(connection))
}

/**
 * The target a generic "Update Hermes" command acts on: the connected backend
 * in remote mode, unless Hermes Cloud owns it — then this machine's own app.
 */
export function updateTargetFor(connection: HermesConnection | null): UpdateTarget {
  return connection?.mode === 'remote' && !cloudOwnsUpdates('backend', connection) ? 'backend' : 'client'
}

/** Per target: true while every update control for it must stay hidden. */
export const $cloudOwnsUpdates = computed($connection, connection => ({
  backend: cloudOwnsUpdates('backend', connection),
  client: cloudOwnsUpdates('client', connection)
}))
