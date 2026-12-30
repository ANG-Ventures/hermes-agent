/**
 * This Desktop build's updates are installed by an administrator (built with
 * HERMES_DESKTOP_MANAGED=1): no check, notice or control for any update, of this app or of a
 * machine it connects to. The preload bakes the fact into the bridge, so no preference reaches it.
 */
export function adminManagesUpdates(): boolean {
  return typeof window !== 'undefined' && window.hermesDesktop?.adminManagedUpdates === true
}
