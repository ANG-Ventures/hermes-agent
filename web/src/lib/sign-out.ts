/**
 * The Kanban page keeps a copy of each board in localStorage. Its bundle wipes
 * them on sign-out, but only in a tab where it has loaded, so the dashboard's
 * own sign-out does it as well. Same two keys as in
 * plugins/kanban/dashboard/dist/index.js (COPY_PREFIX, SIGNED_OUT_KEY).
 */
const SAVED_BOARD_PREFIX = "hermes.kanban.savedBoard:";
const SIGNED_OUT_KEY = "hermes.kanban.signedOut";

/** Delete every saved board and tell the other open tabs to drop theirs. */
function wipeSavedBoards(): void {
  try {
    Object.keys(localStorage)
      .filter((key) => key.startsWith(SAVED_BOARD_PREFIX))
      .forEach((key) => localStorage.removeItem(key));
    localStorage.setItem(SIGNED_OUT_KEY, String(Date.now()));
  } catch {
    // Storage is off: nothing is saved, and signing out must still work.
  }
}

export function signOut(base: string): Promise<Response> {
  wipeSavedBoards();
  return fetch(`${base}/auth/logout`, {
    method: "POST",
    credentials: "include",
  }).then((r) => {
    // /auth/logout returns 302 → /login. Follow that with a full-page
    // navigation rather than letting fetch() opaquely consume the
    // redirect — the SPA needs to leave the protected area.
    window.location.assign(`${base}/login`);
    return r;
  });
}
