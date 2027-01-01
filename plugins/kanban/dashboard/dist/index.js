/**
 * Hermes Kanban — Dashboard Plugin
 *
 * Board view for the multi-agent collaboration board backed by
 * ~/.hermes/kanban.db. Calls the plugin's backend at /api/plugins/kanban/
 * and tails task_events over a WebSocket for live updates.
 *
 * Plain IIFE, no build step. Uses window.__HERMES_PLUGIN_SDK__ for React +
 * shadcn primitives; HTML5 drag-and-drop for card movement on desktop and
 * a pointer-based fallback for touch.
 */
(function () {
  "use strict";

  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK) return;

  const { React } = SDK;
  const h = React.createElement;
  const {
    Card, CardContent,
    Badge, Button, Input, Label, Select, SelectOption,
  } = SDK.components;
  const { useState, useEffect, useCallback, useMemo, useRef } = SDK.hooks;
  const { cn, timeAgo } = SDK.utils;

  // Newer host dashboards expose a DS-styled Checkbox on the plugin SDK.
  // Fall back to a native <input type="checkbox"> shim so older hosts that
  // predate the design-system rollout still render. The shim normalises
  // Radix's onCheckedChange(checked) signature to native onChange(event).
  const Checkbox = SDK.components.Checkbox || function (props) {
    const { checked, onCheckedChange, className, onClick, ...rest } = props;
    return h("input", Object.assign({
      type: "checkbox",
      checked: !!checked,
      className: className,
      onClick: onClick,
      onChange: function (e) {
        if (onCheckedChange) onCheckedChange(e.target.checked);
      },
    }, rest));
  };

  // useI18n is a hook each component calls locally. Older host dashboards
  // may not expose it yet; fall back to a shim so the bundle still renders
  // English against an older host SDK. English fallback strings live
  // alongside each call site (passed as the third arg of tx()).
  const useI18n = SDK.useI18n || function () { return { t: { kanban: null }, locale: "en" }; };

  // Resolve a translation by dotted path under the kanban namespace
  // (e.g. "columnLabels.triage"); fall back to the English string passed in.
  function tx(t, path, fallback, vars) {
    let node = t && t.kanban;
    if (node) {
      const parts = path.split(".");
      for (let i = 0; i < parts.length; i++) {
        if (node && typeof node === "object" && parts[i] in node) {
          node = node[parts[i]];
        } else { node = null; break; }
      }
    }
    let str = (typeof node === "string") ? node : fallback;
    if (vars) {
      for (const k in vars) {
        str = str.replace(new RegExp("\\{" + k + "\\}", "g"), vars[k]);
      }
    }
    return str;
  }

  // ``fetchJSON`` throws ``Error("<status>: <raw body>")`` on non-2xx, and
  // FastAPI bodies look like ``{"detail":"<message>"}``.  Pull the
  // human-readable message out so banners/toasts don't have to leak HTTP
  // plumbing at the user (e.g. ``409: {"detail":"…"}``).  See #26744.
  function parseApiErrorMessage(err) {
    const raw = (err && err.message) ? String(err.message) : String(err || "");
    const m = raw.match(/^(\d{3}):\s*(.*)$/s);
    const body = m ? m[2] : raw;
    try {
      const parsed = JSON.parse(body);
      if (parsed && typeof parsed.detail === "string") return parsed.detail;
      if (parsed && parsed.detail && typeof parsed.detail.message === "string") {
        return parsed.detail.message;
      }
    } catch (_e) { /* not JSON — fall through to raw body */ }
    return body || raw;
  }

  // A delete refused because the board is enrolled in Linear (t_88264f0a): the server's ``code`` beside ``detail``.
  // The host's ApiError keeps the raw body; an older host puts it in the message.
  function linearDeleteRefused(err) {
    return /"code":\s*"linear_no_hard_delete"/.test(String((err && (err.body || err.message)) || ""));
  }

  // Linear (t_a57ce071): on a board enrolled for Linear a write commits locally and the server's
  // ``linear`` field says Linear has not confirmed it yet (pending) or holds a conflict. Never success
  // text: only the card's detail state ``confirmed`` means Linear has it.
  function linearReceiptText(t, res) {
    const r = res && res.linear;
    if (!r || !r.status) return null;
    const reason = r.reason ? " (" + r.reason + ")" : "";
    if (r.status === "conflict") {
      return tx(t, "linearConflict", "Saved locally; Linear holds a conflict, not synced") + reason;
    }
    return tx(t, "linearPending", "Saved locally; awaiting Linear") + reason;
  }

  // The last save's receipt, kept apart from the card's current Linear state and from the
  // transient error banner (a board refresh clears that). Scoped to the board and the card
  // the save wrote; a later save replaces it (with null when that save carried no receipt).
  function linearSaveReceipt(board, task, res) {
    const r = res && res.linear;
    if (!r || !r.status) return null;
    return { board: board || null, task: task || null, status: r.status, reason: r.reason || null };
  }

  // The receipt to show in ``scope`` ({board} for the board banner, {board, task} for the drawer):
  // null when it belongs to another board or card, so nothing carries over a switch.
  function linearReceiptFor(receipt, scope) {
    if (!receipt || !scope) return null;
    if (receipt.board !== (scope.board || null)) return null;
    if (scope.task !== undefined && receipt.task !== scope.task) return null;
    return receipt;
  }

  // Drawer rows: the card's current state (from the detail load) and, separately, the last
  // save's receipt. A conflict receipt is never hidden behind a pending/confirmed state.
  function linearDrawerRows(t, state, receipt) {
    const rows = [];
    const stateText = linearStateText(t, state);
    if (stateText) rows.push({ kind: "state", status: state.status, text: stateText });
    const saveText = linearReceiptText(t, receipt ? { linear: receipt } : null);
    if (saveText) rows.push({ kind: "save", status: receipt.status, text: saveText });
    return rows;
  }

  function linearStateText(t, state) {
    if (!state || !state.status) return null;
    const reason = state.reason ? " (" + state.reason + ")" : "";
    if (state.status === "confirmed") return tx(t, "linearConfirmed", "Confirmed by Linear");
    if (state.status === "conflict") return tx(t, "linearConflictHeld", "Conflict held; not synced") + reason;
    return tx(t, "linearAwaiting", "Saved locally; awaiting Linear") + reason;
  }

  // Board column display order; any backend status not listed here renders after these.
  const COLUMN_ORDER = ["triage", "todo", "ready", "running", "blocked", "review", "done"];
  // English fallback dictionaries — used when the i18n catalog is missing
  // a key, and as defaults for the get*() helpers below so callers running
  // outside any React component (where there's no `t`) still get sane text.
  const FALLBACK_COLUMN_LABEL = {
    triage: "Triage",
    todo: "Todo",
    scheduled: "Scheduled",
    ready: "Ready",
    running: "In Progress",
    blocked: "Blocked",
    review: "Review",
    done: "Done",
    archived: "Archived",
  };
  const FALLBACK_COLUMN_HELP = {
    triage: "Raw ideas — a specifier will flesh out the spec",
    todo: "Waiting on dependencies or unassigned",
    scheduled: "Scheduled to dispatch at a set time",
    ready: "Dependencies satisfied; assign a profile to dispatch",
    running: "Claimed by a worker — in-flight",
    blocked: "Worker asked for human input",
    review: "Implementation complete — awaiting review",
    done: "Completed",
    archived: "Archived",
  };
  const FALLBACK_DESTRUCTIVE = {
    done: "Mark this task as done? The worker's claim is released and dependent children become ready.",
    archived: "Archive this task? It disappears from the default board view.",
    blocked: "Mark this task as blocked? The worker's claim is released.",
  };
  // Pluralized variants used by getDestructiveConfirm() when count > 1.
  // Each entry may use {n} as a placeholder for the count.
  const FALLBACK_DESTRUCTIVE_MANY = {
    done: "Mark {n} tasks as done? The workers' claims are released and dependent children become ready.",
    archived: "Archive {n} tasks? They disappear from the default board view.",
    blocked: "Mark {n} tasks as blocked? The workers' claims are released.",
  };
  const FALLBACK_DIAGNOSTIC_EVENT_LABELS = {
    completion_blocked_hallucination: "⚠ Completion blocked — phantom card ids",
    suspected_hallucinated_references: "⚠ Prose referenced phantom card ids",
  };
  const FALLBACK_TRASH = {
    label: "Trash",
    title: "Drag a card here to permanently delete it",
    confirm: "Permanently delete this task? This cannot be undone.",
    dropHint: "Drop to delete",
  };
  const DIAGNOSTIC_EVENT_KIND_KEYS = {
    completion_blocked_hallucination: "completionBlockedHallucination",
    suspected_hallucinated_references: "suspectedHallucinatedReferences",
  };
  const DESTRUCTIVE_KEYS = {
    done: "confirmDone",
    archived: "confirmArchive",
    blocked: "confirmBlocked",
  };

  function getColumnLabel(t, status) {
    return tx(t, "columnLabels." + status, FALLBACK_COLUMN_LABEL[status] || status);
  }
  function getColumnHelp(t, status) {
    return tx(t, "columnHelp." + status, FALLBACK_COLUMN_HELP[status] || "");
  }
  function getDestructiveConfirm(t, status, count) {
    const key = DESTRUCTIVE_KEYS[status];
    if (!key) return null;
    // For bulk operations, use the *Many variant of the i18n key so the
    // copy pluralizes correctly ("Mark 3 tasks as done?" instead of
    // "Mark this task as done?"). Falls back to the singular English
    // string if a translation for the *Many key isn't shipped.
    if (count && count > 1) {
      const manyKey = key + "Many";
      const manyFallback = FALLBACK_DESTRUCTIVE_MANY[status] || FALLBACK_DESTRUCTIVE[status];
      return tx(t, manyKey, manyFallback, { n: count });
    }
    return tx(t, key, FALLBACK_DESTRUCTIVE[status]);
  }
  function getDiagnosticEventLabel(t, kind) {
    const key = DIAGNOSTIC_EVENT_KIND_KEYS[kind];
    if (!key) return null;
    return tx(t, key, FALLBACK_DIAGNOSTIC_EVENT_LABELS[kind]);
  }

  const COLUMN_DOT = {
    triage: "hermes-kanban-dot-triage",
    todo: "hermes-kanban-dot-todo",
    ready: "hermes-kanban-dot-ready",
    running: "hermes-kanban-dot-running",
    blocked: "hermes-kanban-dot-blocked",
    review: "hermes-kanban-dot-review",
    done: "hermes-kanban-dot-done",
    archived: "hermes-kanban-dot-archived",
  };

  function isDiagnosticEvent(kind) {
    return Object.prototype.hasOwnProperty.call(FALLBACK_DIAGNOSTIC_EVENT_LABELS, kind);
  }

  function phantomIdsFromEvent(ev) {
    if (!ev || !ev.payload) return [];
    const p = ev.payload;
    return p.phantom_cards || p.phantom_refs || [];
  }

  // Helpers for the dialog state machine used by `useKanbanDialogs` below.
  // The dialog API is Promise-based so call sites can preserve their
  // synchronous-ish flow: ``await kanbanDialogs.request(...)`` and then
  // continue with the optimistic UI + PATCH. See #50547.
  function dialogLabelForCount(count, t) {
    return count && count > 1 ? tx(t, "selectedTasks", "{n} selected tasks", { n: count }) : tx(t, "thisTask", "this task");
  }

  /**
   * Hook owning the kanban plugin's modal dialog state. Returns
   *   - `request(req)` — imperative API. Resolves to
   *     `{ confirmed: false }` if the user cancels, or
   *     `{ confirmed: true, summary?: string }` if they confirm.
   *   - `dialogState` — current dialog descriptor for rendering, or null.
   *   - `dialogProps` — onConfirm/onCancel handlers bound to the current
   *     request.
   *
   * `req` shapes:
   *   { kind: "confirm", title, description, confirmLabel, destructive }
   *
   * The "completion" kind (textarea prompt) is deferred: the host's
   * ConfirmDialog hardcodes onClick → unmount, preventing validation-
   * state retention. See KanbanDialogs doc comment.
   */
  function useKanbanDialogs(t) {
    const [dialogState, setDialogState] = React.useState(null);
    const resolverRef = React.useRef(null);

    const request = React.useCallback(function (req) {
      return new Promise(function (resolve) {
        resolverRef.current = resolve;
        setDialogState(req);
      });
    }, []);

    const close = React.useCallback(function (confirmed, extras) {
      const resolve = resolverRef.current;
      resolverRef.current = null;
      setDialogState(null);
      if (resolve) {
        resolve(Object.assign({ confirmed: confirmed }, extras || {}));
      }
    }, []);

    const onConfirm = React.useCallback(function (maybeSummary) {
      close(true, maybeSummary ? { summary: maybeSummary } : null);
    }, [close]);
    const onCancel = React.useCallback(function () { close(false, null); }, [close]);

    // Wrap the ConfirmDialog props so call sites can hand them straight
    // to <ConfirmDialog {...props} />. Title/description/confirmLabel are
    // sourced from the current dialog state. For "completion" the dialog
    // body (textarea + dual-validation) is rendered separately.
    const dialogProps = React.useMemo(function () {
      if (!dialogState) return null;
      return {
        open: true,
        title: dialogState.title || "",
        description: dialogState.description,
        confirmLabel: dialogState.confirmLabel || (dialogState.kind === "completion"
          ? tx(t, "confirm", "Confirm")
          : tx(t, "ok", "OK")),
        destructive: !!dialogState.destructive,
        onConfirm: function () { onConfirm(); },
        onCancel: onCancel,
      };
    }, [dialogState, t, onConfirm, onCancel]);

    return { dialogState: dialogState, dialogProps: dialogProps, request: request };
  }

  const API = "/api/plugins/kanban";
  const MIME_TASK = "text/x-hermes-task";

  // Docs link — surfaced as a `?` icon next to the board switcher and as
  // `title=` hints on unlabelled controls. Kept in one place so rebrands or
  // path changes are a single edit.
  const DOCS_URL = "https://hermes-agent.nousresearch.com/docs/user-guide/features/kanban";
  const DOCS_TUTORIAL_URL = "https://hermes-agent.nousresearch.com/docs/user-guide/features/kanban-tutorial";

  // localStorage key for the user's selected board. Independent of the
  // CLI's on-disk ``<root>/kanban/current`` pointer so browser users
  // can inspect any board without shifting the CLI's active board out
  // from under a terminal they left open.
  const LS_BOARD_KEY = "hermes.kanban.selectedBoard";
  // Done cards per page: the server's first-load default (plugin_api.py DONE_LIMIT); "Show more" adds one page.
  const DONE_PAGE = 200;
  const viewerSession = new URLSearchParams(window.location.search).get("session") || "";

  function readSelectedBoard() {
    try {
      const v = window.localStorage.getItem(LS_BOARD_KEY);
      return (v || "").trim() || null;
    } catch (_e) { return null; }
  }

  function writeSelectedBoard(slug) {
    try {
      // Persist the user's dashboard-side board pin even for "default".
      // Previously this stripped "default" to keep localStorage empty,
      // but the fetch layer read that absence as "no opinion" and fell
      // through to the server-side ``current`` file — which the board
      // switcher also writes. Result: selecting the default tab after
      // creating a new board with "switch" checked showed the new
      // board's (wrong) data because the URL omitted ``?board=`` and
      // the backend happily returned whichever board was "current".
      // Persisting every selection keeps the dashboard's board opinion
      // independent of the CLI's active board, which was the original
      // design intent. Regression: #20879.
      if (slug) window.localStorage.setItem(LS_BOARD_KEY, slug);
      else window.localStorage.removeItem(LS_BOARD_KEY);
    } catch (_e) { /* ignore quota / private mode */ }
  }

  function withBoard(url, board) {
    // Always append ?board=<slug> when we have one picked — including
    // "default". Omitting the param would fall through to the backend's
    // resolution chain (env var → ``current`` file → default), which
    // means the dashboard's tab selection gets silently overridden by
    // whatever board the CLI or "switch" checkbox last activated.
    // Regression: #20879.
    if (!board) return url;
    const sep = url.indexOf("?") >= 0 ? "&" : "?";
    return `${url}${sep}board=${encodeURIComponent(board)}`;
  }

  // GET /board for the page's current filters.
  function boardQueryUrl(f) {
    const qs = new URLSearchParams();
    if (f.tenant) qs.set("tenant", f.tenant);
    if (f.assignee) qs.set("assignee", f.assignee);
    if (f.home && f.home !== "all") qs.set("home", f.home);
    if (f.includeArchived) qs.set("include_archived", "true");
    if (f.session) qs.set("session", f.session);
    if (f.q) qs.set("q", f.q);
    if (f.doneLimit !== DONE_PAGE) qs.set("done_limit", String(f.doneLimit));
    return withBoard(qs.toString() ? `${API}/board?${qs}` : `${API}/board`, f.board);
  }

  // -------------------------------------------------------------------------
  // Saved copy: the board as this browser last got it, shown (and marked as
  // old) until the server has answered. One per signed-in user and board, in
  // localStorage so a new tab has it. It is only ever drawn: every action
  // waits for the server's board. Signing out deletes it.
  // The dashboard's own sign-out deletes them too, for a tab that never loaded
  // this bundle: web/src/lib/sign-out.ts has the same two keys.
  // -------------------------------------------------------------------------
  const COPY_PREFIX = "hermes.kanban.savedBoard:";
  const SIGNED_OUT_KEY = "hermes.kanban.signedOut";
  // All copies together. localStorage holds about 5M characters for the whole
  // dashboard; 900 cards are about 0.5M.
  const COPY_MAX_CHARS = 2000000;
  const COPY_EVERY_MS = 15000;  // a busy board reloads every second or two
  const COPY_FIELDS = ["id", "title", "status", "priority", "tenant", "assignee", "session_id", "home_channel",
    "comment_count", "link_counts", "progress", "warnings", "created_at", "age", "in_viewer_home", "worker_created"];
  let signedOut = false;
  let onSignedOut = null;  // the open board page's: takes its copy off the screen

  function savedCopyKeys() {
    const keys = [];
    try {
      for (let i = 0; i < window.localStorage.length; i++) {
        const key = window.localStorage.key(i);
        if (key && key.indexOf(COPY_PREFIX) === 0) keys.push(key);
      }
    } catch (_e) { /* no storage: nothing is saved */ }
    return keys;
  }

  // Deletes every copy, or with ``viewer`` the copies of everybody else.
  function wipeSavedCopies(viewer) {
    savedCopyKeys().forEach(function (key) {
      if (viewer && key.indexOf(COPY_PREFIX + viewer + "|") === 0) return;
      try { window.localStorage.removeItem(key); } catch (_e) { /* no storage */ }
    });
  }

  function readSavedCopy(viewer, slug, url) {
    try {
      const copy = JSON.parse(window.localStorage.getItem(COPY_PREFIX + viewer + "|" + slug));
      return copy && copy.url === url && Array.isArray(copy.data.columns) ? copy : null;
    } catch (_e) { return null; }
  }

  function writeSavedCopy(viewer, slug, url, data, at) {
    if (signedOut) return;
    const key = COPY_PREFIX + viewer + "|" + slug;
    const text = JSON.stringify({ at: at, url: url, data: Object.assign({}, data, {
      columns: data.columns.map(function (col) {
        return Object.assign({}, col, { tasks: col.tasks.map(function (task) {
          const kept = {};
          COPY_FIELDS.forEach(function (f) { if (task[f] != null) kept[f] = task[f]; });
          return kept;
        }) });
      }),
    }) });
    try {
      window.localStorage.removeItem(key);
      if (text.length > COPY_MAX_CHARS) return;  // never fits: leave the other boards' copies alone
      // Oldest copies go first (each text starts with its time) until this one fits.
      const others = savedCopyKeys().map(function (k) {
        const v = window.localStorage.getItem(k) || "";
        return { key: k, size: v.length, at: Number((/^\{"at":(\d+)/.exec(v) || [])[1] || 0) };
      }).sort(function (a, b) { return a.at - b.at; });
      let total = others.reduce(function (n, o) { return n + o.size; }, text.length);
      while (total > COPY_MAX_CHARS && others.length) {
        const oldest = others.shift();
        window.localStorage.removeItem(oldest.key);
        total -= oldest.size;
      }
      window.localStorage.setItem(key, text);
    } catch (_e) { /* storage full or off: the next open starts without a copy */ }
  }

  // Who is signed in to which dashboard (one origin can serve several, each under
  // its own path), as a copy's key. Null (no copy is shown or saved) when the
  // server does not say, or has no sign-in ("loopback", so no sign-out either):
  // a copy must never reach somebody else's screen.
  function fetchViewer() {
    return SDK.fetchJSON("/api/auth/me", undefined, { allowUnauthorized: true }).then(function (me) {
      if (!me || !me.user_id || me.provider === "loopback") { wipeSavedCopies(); return null; }
      const viewer = [window.__HERMES_BASE_PATH__, me.provider, me.org_id, me.user_id].map(function (v) { return encodeURIComponent(v || ""); }).join("/");
      wipeSavedCopies(viewer);
      return viewer;
    }).catch(function (err) {
      if (err && err.status === 401) wipeSavedCopies();
      return null;
    });
  }

  // This bundle runs on every dashboard page, so the copies go wherever the
  // sign-out button is pressed; other open tabs hear of it, save no more, and
  // take down a copy they show (KanbanPage).
  if (SDK.api && typeof SDK.api.logout === "function") {
    const logout = SDK.api.logout;
    SDK.api.logout = function () {
      signedOut = true;
      wipeSavedCopies();
      try { window.localStorage.setItem(SIGNED_OUT_KEY, String(Date.now())); } catch (_e) { /* no storage */ }
      return logout.apply(SDK.api, arguments);
    };
    window.addEventListener("storage", function (e) {
      if (e.key !== SIGNED_OUT_KEY) return;
      signedOut = true;
      if (onSignedOut) onSignedOut();
    });
  }

  function statusById(data) {
    const out = {};
    data.columns.forEach(function (col) { col.tasks.forEach(function (tk) { out[tk.id] = tk.status; }); });
    return out;
  }

  // Card links: ``/kanban?task=<id>[&board=<slug>]`` opens that card's
  // drawer (kanban.ace/t/<card> redirects here). The open drawer is kept
  // in the address bar so the URL is always shareable.
  function readTaskLink(search) {
    const qs = new URLSearchParams(search || "");
    const task = (qs.get("task") || "").trim();
    if (!task) return null;
    return { task: task, board: (qs.get("board") || "").trim() || null };
  }

  // Returns the URL (path+query+hash) for ``href`` with the drawer state
  // written in, or null when it is already there. Closing (taskId null)
  // drops ``task`` and ``board``; a URL without ``task`` is left alone.
  function taskLinkUrl(href, taskId, slug) {
    const url = new URL(href);
    const before = url.search;
    if (taskId) {
      url.searchParams.set("task", taskId);
      if (slug) url.searchParams.set("board", slug);
      else url.searchParams.delete("board");
    } else if (url.searchParams.has("task")) {
      url.searchParams.delete("task");
      url.searchParams.delete("board");
    }
    if (url.search === before) return null;
    return url.pathname + url.search + url.hash;
  }

  function writeTaskLink(taskId, slug) {
    try {
      const next = taskLinkUrl(window.location.href, taskId, slug);
      if (!next) return;
      window.history.replaceState(window.history.state, "", next);
      // The host's BrowserRouter only learns of a URL change through
      // popstate; without it, a later router navigation (the profile
      // switcher copies the router's query) restores the old ``task``.
      window.dispatchEvent(new PopStateEvent("popstate", { state: window.history.state }));
    } catch (_e) { /* ignore */ }
  }

  // Resolves the board holding card ``id``: ``firstSlug`` first, then every
  // other board in /boards order. Resolves the slug, or null only when every
  // board answered 404. Any other failure (network, 401, 5xx, /boards down)
  // with no hit rejects, so the caller can tell "not there" from "not known".
  function findTaskBoard(id, firstSlug, fetchJSON, api) {
    let failed = null;
    function probe(slug) {
      return fetchJSON(withBoard(`${api}/tasks/${encodeURIComponent(id)}`, slug))
        .then(function () { return slug; }, function (err) {
          if (!err || err.status !== 404) failed = failed || err || new Error("lookup failed");
          return null;
        });
    }
    return probe(firstSlug).then(function (hit) {
      if (hit) return hit;
      return fetchJSON(withBoard(`${api}/boards`, firstSlug)).then(function (data) {
        const slugs = ((data && data.boards) || [])
          .map(function (b) { return b && b.slug; })
          .filter(function (s) { return s && s !== firstSlug; });
        return slugs.reduce(function (p, s) {
          return p.then(function (found) { return found || probe(s); });
        }, Promise.resolve(null));
      }, function (err) { failed = failed || err || new Error("lookup failed"); return null; });
    }).then(function (found) {
      if (found) return found;
      if (failed) throw failed;
      return null;
    });
  }

  // What a finished card-link lookup does. ``found`` is the resolved slug,
  // null (no board has it) or undefined (the lookup failed). The user acting
  // while it ran (switched board, opened a card) wins: the result is dropped.
  function taskLinkOutcome(found, startBoard, boardNow, selectedNow) {
    if (boardNow !== startBoard || selectedNow) return "drop";
    if (found) return "open";
    return found === null ? "missing" : "failed";
  }

  // The SDK's Select component fires ``onValueChange(value)`` directly
  // (it's a shadcn-style popup, not a native <select>). Older plugin
  // code calls ``onChange({target: {value}})`` which silently never
  // fires. This helper wires both signatures so a setter works with
  // either API — use it as:
  //
  //   h(Select, {..., ...selectChangeHandler(setState), ...})
  function selectChangeHandler(setter) {
    return {
      onValueChange: function (v) { setter(v == null ? "" : v); },
      onChange: function (e) {
        const v = e && e.target ? e.target.value : e;
        setter(v == null ? "" : v);
      },
    };
  }

  // -------------------------------------------------------------------------
  // Minimal safe markdown renderer.
  //
  // Recognises a small subset (headings, bold, italic, inline code, fenced
  // code, links, bullet lists, paragraphs). HTML escaping first, then
  // inline replacements against the escaped string — no raw HTML from the
  // user is ever executed.
  // -------------------------------------------------------------------------

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }
  function renderInline(esc) {
    // Fenced code has already been extracted before this runs; process
    // inline replacements on the escaped string.
    return esc
      // inline code
      .replace(/`([^`\n]+)`/g, (_m, c) => `<code>${c}</code>`)
      // bold
      .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
      // italic
      .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>")
      // safe links — only http(s) and mailto
      .replace(
        /\[([^\]\n]+)\]\((https?:\/\/[^\s)]+|mailto:[^\s)]+)\)/g,
        (_m, text, href) =>
          `<a href="${href}" target="_blank" rel="noopener noreferrer">${text}</a>`,
      );
  }
  function renderMarkdown(src) {
    if (!src) return "";
    // Split out fenced code blocks first so their contents aren't mangled.
    const blocks = [];
    let working = String(src).replace(/```([\s\S]*?)```/g, (_m, code) => {
      blocks.push(code);
      return `\u0000CODE${blocks.length - 1}\u0000`;
    });
    const escaped = escapeHtml(working);
    const lines = escaped.split(/\r?\n/);
    const out = [];
    let inList = false;
    for (const raw of lines) {
      const line = raw;
      const bullet = /^\s*[-*]\s+(.*)$/.exec(line);
      const heading = /^(#{1,4})\s+(.*)$/.exec(line);
      if (bullet) {
        if (!inList) { out.push("<ul>"); inList = true; }
        out.push(`<li>${renderInline(bullet[1])}</li>`);
        continue;
      }
      if (inList) { out.push("</ul>"); inList = false; }
      if (heading) {
        const level = heading[1].length;
        out.push(`<h${level}>${renderInline(heading[2])}</h${level}>`);
      } else if (line.trim() === "") {
        out.push("");
      } else {
        out.push(`<p>${renderInline(line)}</p>`);
      }
    }
    if (inList) out.push("</ul>");
    let html = out.join("\n");
    // Re-insert fenced code blocks.
    html = html.replace(/\u0000CODE(\d+)\u0000/g, (_m, i) =>
      `<pre class="hermes-kanban-md-code"><code>${escapeHtml(blocks[Number(i)])}</code></pre>`,
    );
    return html;
  }
  const MARKDOWN_ALLOWED_TAGS = new Set([
    "a",
    "code",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "li",
    "p",
    "pre",
    "strong",
    "ul",
  ]);
  function escapeAttribute(value) {
    return escapeHtml(value).replace(/`/g, "&#96;");
  }
  function sanitizeMarkdownAttrs(tag, attrs) {
    if (tag === "a") {
      const hrefMatch =
        /\shref=(["'])(.*?)\1/i.exec(attrs) ||
        /\shref=([^\s>]+)/i.exec(attrs);
      const href = hrefMatch ? (hrefMatch[2] || hrefMatch[1] || "").trim() : "";
      if (!/^(https?:\/\/|mailto:)/i.test(href)) return "";
      return ` href="${escapeAttribute(href)}" target="_blank" rel="noopener noreferrer"`;
    }
    if (tag === "pre" && /\sclass=(["'])hermes-kanban-md-code\1/i.test(attrs)) {
      return ' class="hermes-kanban-md-code"';
    }
    return "";
  }
  function sanitizeMarkdownHtml(html) {
    return String(html || "").replace(
      /<\/?([a-zA-Z][A-Za-z0-9-]*)([^>]*)>/g,
      (match, rawTag, attrs) => {
        const tag = rawTag.toLowerCase();
        if (!MARKDOWN_ALLOWED_TAGS.has(tag)) return "";
        if (/^<\s*\//.test(match)) return `</${tag}>`;
        return `<${tag}${sanitizeMarkdownAttrs(tag, attrs || "")}>`;
      },
    );
  }

  function MarkdownBlock(props) {
    const enabled = props.enabled !== false;
    if (!enabled) {
      return h("pre", { className: "hermes-kanban-pre" }, props.source || "");
    }
    return h("div", {
      className: "hermes-kanban-md",
      dangerouslySetInnerHTML: { __html: sanitizeMarkdownHtml(renderMarkdown(props.source || "")) },
    });
  }

  // -------------------------------------------------------------------------
  // Touch drag-drop helper.
  //
  // HTML5 DnD is desktop-only. On touch devices we attach a pointerdown
  // handler that simulates a drag proxy and fires a custom event on the
  // column under the finger when released. Columns listen for both the
  // standard `drop` event and our `hermes-kanban:drop` event.
  // -------------------------------------------------------------------------

  function attachTouchDrag(el, taskId) {
    if (!el) return;
    // A finger drifts a few px on every real tap; without a movement threshold ANY touch
    // pointerdown armed a drag and called preventDefault(), which suppresses the synthesized
    // click the card relies on to open (#115568). Defer the drag proxy + preventDefault until
    // the pointer has actually moved past DRAG_THRESHOLD_PX; a tap that never crosses it falls
    // through to the native click, same as it already does for a mouse.
    const DRAG_THRESHOLD_PX = 8;
    function onDown(e) {
      if (e.pointerType !== "touch") return;
      const startX = e.clientX;
      const startY = e.clientY;
      let proxy = null;
      let lastTarget = null;
      let dragging = false;

      function startDrag() {
        dragging = true;
        proxy = el.cloneNode(true);
        proxy.classList.add("hermes-kanban-touch-proxy");
        document.body.appendChild(proxy);
        proxy.style.position = "fixed";
        proxy.style.pointerEvents = "none";
        proxy.style.opacity = "0.85";
        proxy.style.zIndex = "9999";
        proxy.style.width = `${el.offsetWidth}px`;
        proxy.style.left = `${startX - el.offsetWidth / 2}px`;
        proxy.style.top = `${startY - 24}px`;
      }

      function move(ev) {
        if (!dragging) {
          const dx = ev.clientX - startX;
          const dy = ev.clientY - startY;
          if (Math.hypot(dx, dy) < DRAG_THRESHOLD_PX) return;
          startDrag();
        }
        // Only now, once a drag is actually underway, does it claim the gesture — a stationary
        // tap never reaches preventDefault() and its click event fires normally.
        ev.preventDefault();
        proxy.style.left = `${ev.clientX - proxy.offsetWidth / 2}px`;
        proxy.style.top = `${ev.clientY - 24}px`;
        proxy.style.display = "none";
        const under = document.elementFromPoint(ev.clientX, ev.clientY);
        proxy.style.display = "";
        const col = under && under.closest && under.closest("[data-kanban-column]");
        const trash = under && under.closest && under.closest("[data-kanban-trash]");
        const target = col || trash;
        if (target !== lastTarget) {
          if (lastTarget) lastTarget.classList.remove("hermes-kanban-column--drop");
          if (target) target.classList.add("hermes-kanban-column--drop");
          lastTarget = target;
        }
      }
      function up() {
        document.removeEventListener("pointermove", move);
        document.removeEventListener("pointerup", up);
        document.removeEventListener("pointercancel", up);
        if (!dragging) return;
        if (lastTarget) {
          lastTarget.classList.remove("hermes-kanban-column--drop");
          const status = lastTarget.getAttribute("data-kanban-column");
          const isTrash = lastTarget.hasAttribute("data-kanban-trash");
          if (isTrash) {
            lastTarget.dispatchEvent(new CustomEvent("hermes-kanban:delete", {
              detail: { taskId },
              bubbles: true,
            }));
          } else if (status) {
            lastTarget.dispatchEvent(new CustomEvent("hermes-kanban:drop", {
              detail: { taskId, status },
              bubbles: true,
            }));
          }
        }
        proxy.remove();
      }
      document.addEventListener("pointermove", move);
      document.addEventListener("pointerup", up);
      document.addEventListener("pointercancel", up);
    }
    el.addEventListener("pointerdown", onDown);
    return function () { el.removeEventListener("pointerdown", onDown); };
  }

  // -------------------------------------------------------------------------
  // Error boundary
  // -------------------------------------------------------------------------

  // Wrap the boundary's fallback in a tiny function component so we can
  // call useI18n() — class components can't use hooks directly.
  function ErrorBoundaryFallback(props) {
    const { t } = useI18n();
    return h(Card, null,
      h(CardContent, { className: "p-6 text-sm" },
        h("div", { className: "text-destructive font-semibold mb-1" },
          tx(t, "renderingError", "Kanban tab hit a rendering error")),
        h("div", { className: "text-muted-foreground text-xs mb-3" },
          props.message),
        h(Button, {
          onClick: props.onReset,
          size: "sm",
        }, tx(t, "reloadView", "Reload view")),
      ),
    );
  }

  class ErrorBoundary extends React.Component {
    constructor(props) { super(props); this.state = { error: null }; }
    static getDerivedStateFromError(error) { return { error }; }
    componentDidCatch(error, info) {
      // eslint-disable-next-line no-console
      console.error("Kanban plugin crashed:", error, info);
    }
    render() {
      if (this.state.error) {
        return h(ErrorBoundaryFallback, {
          message: String(this.state.error && this.state.error.message || this.state.error),
          onReset: () => this.setState({ error: null }),
        });
      }
      return this.props.children;
    }
  }

  // -------------------------------------------------------------------------
  // Dialog renderer
  // -------------------------------------------------------------------------

  /**
   * Single component that owns the kanban plugin's modal dialog UI. Renders
   * whichever dialog `useKanbanDialogs` is currently requesting, or nothing
   * if no dialog is open.
   *
   * Currently supports one dialog kind:
   *   - "confirm"  → standard ConfirmDialog (title + description + buttons)
   *
   * The "completion" kind (Mark Done → textarea prompt) is not yet wired
   * because the host's ConfirmDialog hardcodes `onClick → unmount`, which
   * prevents keeping the dialog open across a validation failure. See
   * issue #50547 followups. Completion summaries triggered from the
   * side-drawer use a documented carve-out (`withCompletionSummary` in
   * TaskDetail) until that lands.
   */
  function KanbanDialogs(props) {
    const { dialogProps, dialogState } = props;
    if (!dialogState || !dialogProps) return null;
    const ConfirmDialog = SDK.components.ConfirmDialog;
    if (!ConfirmDialog) return null;
    return h(ConfirmDialog, dialogProps);
  }

  // -------------------------------------------------------------------------
  // Root page
  // -------------------------------------------------------------------------

  function KanbanPage(props) {
    const { t } = useI18n();
    const kanbanDialogs = useKanbanDialogs(t);
    // S7 D5: there is no server-side current board; the tab always names one.
    const [board, setBoard] = useState(() => {
      const link = readTaskLink(window.location.search);
      if (link && link.board) { writeSelectedBoard(link.board); return link.board; }
      return readSelectedBoard() || "default";
    });
    // ?task=<id> on load: open that card once its board is found; until then
    // the address bar is left as it came in.
    const taskLinkRef = useRef(readTaskLink(window.location.search));
    // While held, a closed drawer does not clear ``task`` from the URL: the
    // lookup is in flight, or it failed and a reload should retry it.
    const [taskLinkHold, setTaskLinkHold] = useState(() => !!taskLinkRef.current);
    const [taskLinkNote, setTaskLinkNote] = useState(null);  // {id, failed}
    // A link that names no board: its card says which board to load.
    const [linkPending, setLinkPending] = useState(() => !!taskLinkRef.current && !taskLinkRef.current.board);
    const boardNowRef = useRef(board);
    const selectedNowRef = useRef(null);
    const [boardList, setBoardList] = useState([]);      // [{slug, name, counts, ...}]
    const [boardListError, setBoardListError] = useState(null);
    const boardMeta = boardList.find(function (item) { return item.slug === board; }) || null;
    const [showNewBoard, setShowNewBoard] = useState(false);
    const [showBoardSettings, setShowBoardSettings] = useState(false);

    const [kanbanBoard, setKanbanBoard] = useState(null);  // the grid data
    // Alias so the rest of the function can keep using `board` semantically
    // for the grid data (card columns + tenants + assignees) without
    // colliding with the selected-board slug above. History: the old
    // component had `const [board, setBoard]` for the grid data. We
    // renamed the grid data to `kanbanBoard` so the more useful name
    // (`board`) belongs to the selected slug.
    const boardData = kanbanBoard;
    const setBoardData = setKanbanBoard;
    const config = props.config;  // null until the dashboard's settings are in
    const [viewer, setViewer] = useState(null);
    const [loadedAt, setLoadedAt] = useState(0);        // when ``boardData`` came, ms
    const [loadError, setLoadError] = useState(null);   // the last refresh failed: what is shown is old
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState(null);
    // An action on the saved copy that was not carried out. Its own state for the same reason as the receipt below.
    const [notDone, setNotDone] = useState(null);
    // Receipt of the last create/move on a Linear board. Its own state: loadBoard clears ``error``
    // on every successful fetch, which would drop the receipt while the save is still pending.
    const [linearNotice, setLinearNotice] = useState(null);

    const [tenantFilter, setTenantFilter] = useState("");
    const [assigneeFilter, setAssigneeFilter] = useState("");
    const [homeFilter, setHomeFilter] = useState(viewerSession ? "this" : "all");
    const [includeArchived, setIncludeArchived] = useState(false);
    const [search, setSearch] = useState("");
    const [searchQuery, setSearchQuery] = useState("");  // ``search`` once typing pauses; sent to the server
    const [doneLimit, setDoneLimit] = useState(DONE_PAGE);
    const [laneByProfile, setLaneByProfile] = useState(true);
    const [configApplied, setConfigApplied] = useState(false);

    const [selectedTaskId, setSelectedTaskId] = useState(null);
    const [selectedIds, setSelectedIds] = useState(() => new Set());
    const [lastSelectedId, setLastSelectedId] = useState(null);
    const [failedIds, setFailedIds] = useState(() => new Set());
    const [draggingTaskId, setDraggingTaskId] = useState(null);
    const handleDragStart = useCallback(function (taskId) { setDraggingTaskId(taskId); }, []);
    const handleDragEnd = useCallback(function () { setDraggingTaskId(null); }, []);
    // Per-task event counter incremented whenever the WS stream reports
    // a new event for that task id. TaskDrawer useEffect-depends on its
    // own task's counter so it reloads itself on live events instead of
    // showing stale data.
    const [taskEventTick, setTaskEventTick] = useState({});

    const cursorRef = useRef(0);
    const reloadTimerRef = useRef(null);
    const wsRef = useRef(null);
    const wsBackoffRef = useRef(1000);
    const wsClosedRef = useRef(false);

    // The settings decide what the board request asks for, so it waits for them
    // (one small read) instead of being sent twice.
    useEffect(function () {
      if (!config || configApplied) return;
      if (config.default_tenant) setTenantFilter(config.default_tenant);
      if (typeof config.lane_by_profile === "boolean") setLaneByProfile(config.lane_by_profile);
      if (typeof config.include_archived_by_default === "boolean") setIncludeArchived(config.include_archived_by_default);
      setConfigApplied(true);
    }, [config, configApplied]);
    useEffect(function () { fetchViewer().then(setViewer); }, []);

    useEffect(function () {
      const timer = setTimeout(function () { setSearchQuery(search.trim()); }, 250);
      return function () { clearTimeout(timer); };
    }, [search]);

    // --- fetch the board ----------------------------------------------------
    // The done column arrives as its newest cards plus a total, so every filter
    // runs on the server: a match may be a card this page does not hold.
    const boardUrl = boardQueryUrl({
      board: board, tenant: tenantFilter, assignee: assigneeFilter, home: homeFilter,
      includeArchived: includeArchived, session: viewerSession, q: searchQuery, doneLimit: doneLimit,
    });
    // Dependency pickers offer cards the filters hide, as they did when the page
    // held the whole board; null when this board load already has them.
    const linkTasksUrl = searchQuery || assigneeFilter || homeFilter !== "all" ? boardQueryUrl({
      board: board, tenant: tenantFilter, includeArchived: includeArchived, session: viewerSession, doneLimit: DONE_PAGE,
    }) : null;
    // What an open of this board asks for: the one query a copy is kept of.
    const openUrl = configApplied ? boardQueryUrl({
      board: board, tenant: config.default_tenant || "", home: viewerSession ? "this" : "all",
      includeArchived: !!config.include_archived_by_default, session: viewerSession, doneLimit: DONE_PAGE,
    }) : null;
    const [copyFound, setSavedCopy] = useState(null);  // {at, data, board}
    const savedCopy = copyFound && copyFound.board === board ? copyFound : null;
    const boardUrlRef = useRef(boardUrl);
    boardUrlRef.current = boardUrl;
    const copyRef = useRef(null);
    copyRef.current = { viewer: viewer, openUrl: openUrl, savedAt: copyRef.current ? copyRef.current.savedAt : {} };
    const boardRequestRef = useRef(null);  // {url, answer, next}: the request on its way
    const waitingRef = useRef([]);         // actions that need the current board: called with it, or null
    // What the page shows, for an action that runs between two renders.
    const shownRef = useRef({ data: null, current: false });

    const requestBoard = useCallback(function (url, slug) {
      const settle = function (data) {
        waitingRef.current.splice(0).forEach(function (fn) { fn(data); });
      };
      const request = { url: url, next: null };
      boardRequestRef.current = request;
      // Only the newest request's answer counts, and only for the query the page is on.
      const current = function () { return boardRequestRef.current === request && boardUrlRef.current === url; };
      request.answer = SDK.fetchJSON(url)
        .then(function (data) {
          if (!current()) return;
          const now = Date.now();
          const before = shownRef.current;
          if (before.data && !before.current) {
            // Cards picked on an old board stay picked only where they still are.
            const was = statusById(before.data), is = statusById(data);
            setSelectedIds(function (prev) {
              return new Set(Array.from(prev).filter(function (id) { return id in is && is[id] === was[id]; }));
            });
          }
          shownRef.current = { data: data, current: true };
          setBoardData(data);
          setLoadedAt(now);
          setLoadError(null);
          cursorRef.current = data.latest_event_id || 0;
          setError(null);
          settle(data);
          const copy = copyRef.current;
          if (copy.viewer && copy.openUrl === url && now - (copy.savedAt[url] || 0) >= COPY_EVERY_MS) {
            copy.savedAt[url] = now;
            setTimeout(function () { writeSavedCopy(copy.viewer, slug, url, data, now); }, 0);
          }
        })
        .catch(function (err) {
          if (!current()) return;
          setLoadError(parseApiErrorMessage(err));
          shownRef.current = { data: shownRef.current.data, current: false };
          settle(null);
        })
        .finally(function () {
          if (current()) setLoading(false);
          if (boardRequestRef.current === request) boardRequestRef.current = null;
        });
      return request.answer;
    }, []);
    const loadBoard = useCallback(function () {
      // Called from a write that began before a switch: refresh what the page is on now.
      if (boardUrlRef.current !== boardUrl) return loadBoardRef.current();
      const request = boardRequestRef.current;
      if (!request || request.url !== boardUrl) return requestBoard(boardUrl, board);
      // The answer on its way may be older than the change this call follows: ask once more after it.
      if (!request.next) {
        request.next = request.answer.then(function () {
          if (boardUrlRef.current !== boardUrl) return null;
          const newer = boardRequestRef.current;  // sent since: it is the "once more"
          return newer && newer.url === boardUrl ? newer.answer : requestBoard(boardUrl, board);
        });
      }
      return request.next;
    }, [boardUrl, board, requestBoard]);
    const loadBoardRef = useRef(loadBoard);
    loadBoardRef.current = loadBoard;

    // The board can come before the name of the user: save it then.
    useEffect(function () {
      if (viewer && boardData && boardUrl === openUrl && !copyRef.current.savedAt[openUrl]) {
        copyRef.current.savedAt[openUrl] = loadedAt;
        writeSavedCopy(viewer, board, openUrl, boardData, loadedAt);
      }
    }, [viewer]);  // eslint-disable-line react-hooks/exhaustive-deps

    // --- load list of boards for the switcher ------------------------------
    const boardListRequestRef = useRef(null);
    const loadBoardList = useCallback(function () {
      const request = SDK.fetchJSON(withBoard(`${API}/boards`, boardNowRef.current));
      boardListRequestRef.current = request;
      return request
        .then(function (data) {
          const boards = (data && data.boards) || [];
          setBoardList(boards);
          setBoardListError(null);
          // If the stored slug isn't in the list any longer (board was
          // deleted in the CLI while dashboard was open), fall back to
          // default so the UI doesn't hang on a 404.
          const slug = boardNowRef.current;
          if (slug && slug !== "default" && !boards.find(function (b) { return b.slug === slug; })) {
            setBoard("default");
            writeSelectedBoard("default");
          }
        })
        .catch(function (err) {  // non-fatal; asked again when it is needed
          if (boardListRequestRef.current === request) boardListRequestRef.current = null;
          setBoardListError(parseApiErrorMessage(err));
        });
    }, []);
    // The settings and new-task forms start from the board's own settings, so they wait for them: a form
    // opened without them would save blanks over the project directory, or pick a temporary workspace.
    const needBoardMeta = function () {
      if (!boardMeta && !boardListRequestRef.current) loadBoardList();
    };
    const boardMetaNote = boardListError
      ? tx(t, "boardMetaFailed", "Could not load this board's settings: {error}", { error: boardListError })
      : tx(t, "boardMetaLoading", "Loading this board's settings…");

    // Once per load, and after the board: the server opens every board's file for it, and the board's own
    // answer waited for that. A failed board load asks too: the stored board may be gone (above).
    useEffect(function () {
      if (!loading && !boardListRequestRef.current) loadBoardList();
    }, [loading, loadBoardList]);

    const scheduleReload = useCallback(function () {
      if (reloadTimerRef.current) return;
      reloadTimerRef.current = setTimeout(function () {
        reloadTimerRef.current = null;
        loadBoardRef.current();
      }, 250);
    }, []);  // stable: a filter or search change must not reopen the events socket

    const canLoad = configApplied && !linkPending;
    useEffect(function () {
      if (canLoad) loadBoard();
      return function () {
        if (reloadTimerRef.current) {
          clearTimeout(reloadTimerRef.current);
          reloadTimerRef.current = null;
        }
      };
    }, [loadBoard, canLoad]);

    // After the request above has left: drawing the copy takes longer than sending it.
    useEffect(function () {
      if (boardData || !viewer || !openUrl) return;
      const copy = readSavedCopy(viewer, board, openUrl);
      if (copy) setSavedCopy(Object.assign(copy, { board: board }));
    }, [viewer, board, openUrl]);  // eslint-disable-line react-hooks/exhaustive-deps

    useEffect(function () {
      onSignedOut = function () { setSavedCopy(null); };
      return function () { onSignedOut = null; };
    }, []);

    // --- WebSocket ---------------------------------------------------------
    useEffect(function () {
      if (!boardData) return undefined;
      wsClosedRef.current = false;
      function openWs() {
        if (wsClosedRef.current) return;
        // Build the WS URL via the host SDK so the correct auth param is used
        // in BOTH modes: single-use ?ticket= in gated OAuth mode, ?token= in
        // loopback. Reading window.__HERMES_SESSION_TOKEN__ directly (the old
        // path) sends an empty token and is rejected in gated mode. buildWsUrl
        // also applies the dashboard base-path prefix for reverse-proxied
        // deployments, which the old inline URL did not. It's async (gated
        // mode mints a fresh ticket per connect), so resolve then open.
        const wsParams = { since: String(cursorRef.current || 0) };
        // Pin the WS stream to the currently-selected board so events
        // from other boards don't bleed in. Includes "default" so the
        // dashboard's own board pin always wins over the server-side
        // ``current`` file — same rationale as ``withBoard()`` above.
        // Regression: #20879.
        if (board) wsParams.board = board;
        SDK.buildWsUrl(`${API}/events`, wsParams).then(function (url) {
          if (wsClosedRef.current) return;
          let ws;
          try { ws = new WebSocket(url); } catch (_e) { return; }
          wsRef.current = ws;
          ws.onopen = function () { wsBackoffRef.current = 1000; };
          ws.onmessage = function (ev) {
            try {
              const msg = JSON.parse(ev.data);
              if (msg && Array.isArray(msg.events) && msg.events.length > 0) {
                cursorRef.current = msg.cursor || cursorRef.current;
                // Stamp per-task signal so the TaskDrawer can reload itself.
                setTaskEventTick(function (prev) {
                  const next = Object.assign({}, prev);
                  for (const e of msg.events) {
                    if (e && e.task_id) next[e.task_id] = (next[e.task_id] || 0) + 1;
                  }
                  return next;
                });
                scheduleReload();
              }
            } catch (_e) { /* ignore */ }
          };
          ws.onclose = function (ev) {
            if (wsClosedRef.current) return;
            if (ev && ev.code === 1008) {
              setError(tx(t, "wsAuthFailed",
                "WebSocket auth failed — reload the page to refresh the session token."));
              return;
            }
            const delay = Math.min(wsBackoffRef.current, 30000);
            wsBackoffRef.current = Math.min(wsBackoffRef.current * 2, 30000);
            setTimeout(openWs, delay);
          };
        }).catch(function () {
          // Ticket mint / URL build failed (e.g. session expired). Back off
          // and retry; a hard auth failure surfaces via the 1008 close path.
          if (wsClosedRef.current) return;
          const delay = Math.min(wsBackoffRef.current, 30000);
          wsBackoffRef.current = Math.min(wsBackoffRef.current * 2, 30000);
          setTimeout(openWs, delay);
        });
      }
      openWs();
      return function () {
        wsClosedRef.current = true;
        try { wsRef.current && wsRef.current.close(); } catch (_e) { /* noop */ }
      };
    }, [!!boardData, board, scheduleReload]);

    // --- filtering ----------------------------------------------------------
    const shownBoard = boardData || (savedCopy && savedCopy.data);
    const filteredBoard = useMemo(function () {
      if (!shownBoard) return null;
      // The server already matched ``shownBoard.q`` (body and result included, which
      // cards do not carry); only text typed since then is matched here.
      const answered = search.trim() === (shownBoard.q || "");
      const q = answered ? "" : search.trim().toLowerCase();
      const filterTask = function (t) {
        if (tenantFilter && t.tenant !== tenantFilter) return false;
        if (assigneeFilter && t.assignee !== assigneeFilter) return false;
        // Home membership is resolved server-side (kanban_db.home_ids lineage),
        // so a rotated gateway session still sees its own cards.
        if (homeFilter === "this" && !t.in_viewer_home) return false;
        if (homeFilter === "unstamped" && t.session_id) return false;
        if (homeFilter === "worker" && !t.worker_created) return false;
        if (q) {
          const hay = `${t.id} ${t.title || ""} ${t.latest_summary || ""} ${t.assignee || ""} ${t.tenant || ""}`.toLowerCase();
          if (hay.indexOf(q) === -1) return false;
        }
        return true;
      };
      return Object.assign({}, shownBoard, {
        columns: shownBoard.columns.map(function (col) {
          return Object.assign({}, col, {
            tasks: col.tasks.filter(filterTask),
            total: answered ? col.total : undefined,
          });
        }),
      });
    }, [shownBoard, tenantFilter, assigneeFilter, homeFilter, search]);

    // --- actions ------------------------------------------------------------
    const isCurrent = !!boardData && !loadError;
    shownRef.current = { data: shownBoard, current: isCurrent };
    // Where the person last saw each card. A picked card stays picked when a filter hides it.
    const lastSeenRef = useRef({});
    useEffect(function () { if (shownBoard) Object.assign(lastSeenRef.current, statusById(shownBoard)); }, [shownBoard]);
    const look = function () { return Object.assign({}, lastSeenRef.current, statusById(shownRef.current.data)); };
    // Runs ``act`` on cards ``ids`` if they are still where the page showed them
    // when the person looked (``seen``). On the saved copy, or after a failed
    // refresh, it first waits for the server's board, and does nothing when that
    // cannot be had. ``askServer``: always ask the server first, because the page can be
    // behind it: its event stream may be down, and a window.prompt stops it altogether.
    const whenCurrent = useCallback(function (ids, seen, act, askServer) {
      const noBoard = function () {
        setNotDone(tx(t, "savedCopy.notDone", "Nothing was changed: the current board could not be loaded."));
      };
      const decide = function (now) {
        // An old finished card can be past the done column's page; every other card is on the board.
        const moved = ids.filter(function (id) {
          return id in now ? now[id] !== seen[id] : seen[id] && seen[id] !== "done" && seen[id] !== "archived";
        });
        if (!moved.length) { act(); return; }
        // An open card that is behind loads itself again, or its next try would be refused too.
        setTaskEventTick(function (prev) {
          const next = Object.assign({}, prev);
          moved.forEach(function (id) { next[id] = (next[id] || 0) + 1; });
          return next;
        });
        setNotDone(tx(t, "savedCopy.moved",
          "Nothing was changed. No longer where this page showed it: {ids}. Look at the current board and try again.",
          { ids: moved.slice(0, 3).join(", ") + (moved.length > 3 ? ", …" : "") }));
      };
      const check = function (data) {
        if (!data) { noBoard(); return; }
        const now = statusById(data);
        if (ids.every(function (id) { return id in now || !seen[id]; })) { decide(now); return; }
        // A filter may hide the card: look for it on the whole board.
        const slug = boardNowRef.current;
        SDK.fetchJSON(boardQueryUrl({ board: slug, doneLimit: doneLimit })).then(function (all) {
          if (boardNowRef.current === slug) decide(statusById(all));
        }, noBoard);
      };
      setNotDone(null);
      if (shownRef.current.current && !askServer) { check(shownRef.current.data); return; }
      waitingRef.current.push(check);
      if (askServer) requestBoard(boardUrlRef.current, boardNowRef.current);
      else if (!boardRequestRef.current) loadBoard();
    }, [loadBoard, requestBoard, doneLimit, t]);
    // Asks first. The board goes on changing behind the question, so the server is asked again after the yes.
    // ``promptNext``: the caller asks it after one more prompt, so here the page's own board will do.
    const confirmFor = useCallback(function (ids, req, promptNext) {
      const seen = look();
      return kanbanDialogs.request(req).then(function (r) {
        if (!r.confirmed) return r;
        return new Promise(function (resolve) { whenCurrent(ids, seen, function () { resolve(r); }, !promptNext); });
      });
    }, [kanbanDialogs, whenCurrent]);

    // Performs the actual move (optimistic UI + PATCH) once any required
    // confirmation and/or completion summary has been collected by the
    // caller. Extracted so moveTask / moveSelected / applyBulk can all
    // share the same dispatch path regardless of how confirmation was
    // collected (synchronous window.confirm in the original code, async
    // dialog via useKanbanDialogs now).
    //   taskId  — required when count <= 1 (single-task PATCH endpoint)
    //           — ignored when count >  1 (bulk endpoint uses selectedIds)
    //   fields  — what requestMoveFields collected, sent with the status
    const performMoveTask = useCallback(function (taskId, newStatus, count, fields) {
      const finalPatch = Object.assign({ status: newStatus }, fields);
      if (count > 1) {
        // Bulk path: optimistic UI prepends all moved tasks to dest column.
        setBoardData(function (b) {
          if (!b) return b;
          const moved = [];
          const columns = b.columns.map(function (col) {
            const kept = [];
            for (const tk of col.tasks) {
              if (selectedIds.has(tk.id)) moved.push(Object.assign({}, tk, { status: newStatus }));
              else kept.push(tk);
            }
            return Object.assign({}, col, { tasks: kept });
          });
          const dest = columns.find(function (c) { return c.name === newStatus; });
          if (dest) dest.tasks = moved.concat(dest.tasks);
          return Object.assign({}, b, { columns });
        });
        const ids = Array.from(selectedIds);
        SDK.fetchJSON(withBoard(`${API}/tasks/bulk`, board), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(Object.assign({ ids: ids }, finalPatch)),
        }).then(function (res) {
          const failed = (res.results || []).filter(function (r) { return !r.ok; });
          if (failed.length > 0) {
            setError(`Bulk move: ${failed.length} of ${res.results.length} failed`);
            setFailedIds(new Set(failed.map(function (f) { return f.id; })));
          } else {
            setFailedIds(new Set());
          }
          setSelectedIds(new Set());
          setLastSelectedId(null);
          loadBoard();
        }).catch(function (err) {
          setError(`Move failed: ${err.message || err}`);
          setFailedIds(new Set(selectedIds));
          loadBoard();
        });
        return;
      }
      // Single-task path.
      setBoardData(function (b) {
        if (!b) return b;
        let moved = null;
        const columns = b.columns.map(function (col) {
          const next = col.tasks.filter(function (tk) {
            if (tk.id === taskId) { moved = Object.assign({}, tk, { status: newStatus }); return false; }
            return true;
          });
          return Object.assign({}, col, { tasks: next });
        });
        if (moved) {
          const dest = columns.find(function (c) { return c.name === newStatus; });
          if (dest) dest.tasks = [moved].concat(dest.tasks);
        }
        return Object.assign({}, b, { columns });
      });
      SDK.fetchJSON(withBoard(`${API}/tasks/${encodeURIComponent(taskId)}`, board), {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(finalPatch),
      }).then(function (res) {
        setLinearNotice(linearSaveReceipt(board, taskId, res));
      }).catch(function (err) {
        setLinearNotice(null);
        setError(tx(t, "moveFailed", "Move failed: ") + parseApiErrorMessage(err));
        loadBoard();
      });
    }, [loadBoard, board, t, selectedIds]);

    // Pre-dispatch dialog step for both moveTask and moveSelected. Drives
    // the new in-app ConfirmDialog instead of window.confirm. The flow:
    //   1. If newStatus is destructive (done/archived/blocked), open
    //      a confirm dialog.
    //   2. If newStatus is "done" or "scheduled", additionally prompt for the
    //      completion summary or the time (requestMoveFields).
    //   3. After a prompt, check the cards against a new answer from the server.
    //   4. On confirm of all steps, call performMoveTask.
    //   5. On cancel anywhere, do nothing.
    const requestMoveConfirm = useCallback(function (newStatus, ids) {
      const confirmMsg = getDestructiveConfirm(t, newStatus, ids.length);
      if (!confirmMsg) return Promise.resolve({ confirmed: true });
      return confirmFor(ids, {
        kind: "confirm",
        title: tx(t, "confirmStatusTitle." + newStatus, "Confirm status change"),
        description: confirmMsg,
        confirmLabel: tx(t, "confirmStatusLabel." + newStatus, "Confirm"),
        destructive: true,
      }, newStatus === "done");
    }, [confirmFor, t]);

    // The patch fields a move needs besides the status; null when cancelled.
    const requestMoveFields = useCallback(function (newStatus, count) {
      if (newStatus === "scheduled") {
        const deadline = window.prompt("Schedule at (ISO date/time with timezone):", new Date(Date.now() + 3600000).toISOString());
        if (deadline === null) return null;
        const wakeAt = Date.parse(deadline);
        if (!Number.isFinite(wakeAt)) {
          setError("Enter a valid schedule date/time with timezone");
          return null;
        }
        return { wake_at: Math.floor(wakeAt / 1000) };
      }
      const label = dialogLabelForCount(count, t);
      // Uses window.prompt as a documented carve-out — the host's
      // ConfirmDialog hardcodes onClick → unmount (confirmedRef + Radix
      // AlertDialogAction), making it impossible to keep a dialog open
      // across a validation failure. Once ConfirmDialog grows a
      // disabled prop upstream, this switches to a Dialog-based
      // completion body (see KanbanDialogs doc comment).
      var summary = window.prompt(
        tx(t, "completionSummary",
          "Completion summary for {label}. This is stored as the task result.",
          { label: label }),
        "",
      );
      if (summary === null) return null;
      summary = summary.trim();
      if (!summary) {
        window.alert(tx(t, "completionSummaryRequired",
          "Completion summary is required before marking a task done."));
        return null;
      }
      return { result: summary, summary: summary };
    }, [t]);

    const askAndMove = useCallback(function (ids, newStatus) {
      requestMoveConfirm(newStatus, ids).then(function (r) {
        if (!r.confirmed) return;
        const send = function (fields) { performMoveTask(ids[0], newStatus, ids.length, fields); };
        if (newStatus !== "done" && newStatus !== "scheduled") { send(null); return; }
        const seen = look();
        const fields = requestMoveFields(newStatus, ids.length);
        if (fields) whenCurrent(ids, seen, function () { send(fields); }, true);
      }).catch(function () { /* dialog cancelled */ });
    }, [requestMoveConfirm, requestMoveFields, performMoveTask, whenCurrent]);

    const moveTask = useCallback(function (taskId, newStatus) { askAndMove([taskId], newStatus); }, [askAndMove]);

    const clearSelected = useCallback(function () {
      setSelectedIds(new Set());
      setLastSelectedId(null);
      setFailedIds(new Set());
    }, []);
    const moveSelected = useCallback(function (newStatus) {
      if (selectedIds.size > 0) askAndMove(Array.from(selectedIds), newStatus);
    }, [selectedIds, askAndMove]);

    const createTask = useCallback(function (body) {
      // Home the card to the viewing session, so the default "this" facet of
      // a /kanban?session=<id> link still shows the card just created.
      const payload = viewerSession && !(body && body.session_id)
        ? Object.assign({}, body, { session_id: viewerSession })
        : body;
      return SDK.fetchJSON(withBoard(`${API}/tasks`, board), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }).then(function (res) {
        // Surface dispatcher-presence warnings (e.g. "no gateway is
        // running") via the existing error banner channel. Not fatal —
        // the task was created successfully — but the user should know
        // their ready task will sit idle until the gateway is up.
        if (res && res.warning) {
          setError(tx(t, "taskCreatedWarning", "Task created, but: ") + res.warning);
        }
        setLinearNotice(linearSaveReceipt(board, res && res.task && res.task.id, res));
        loadBoard();
        loadBoardList();  // refresh counts in the switcher
        return res;
      });
    }, [loadBoard, loadBoardList, board, t]);

    const toggleSelected = useCallback(function (id, additive) {
      setSelectedIds(function (prev) {
        const next = new Set(additive ? prev : []);
        if (prev.has(id)) next.delete(id);
        else next.add(id);
        return next;
      });
      setLastSelectedId(id);
      setFailedIds(function (prev) {
        if (prev.has(id)) {
          const next = new Set(prev);
          next.delete(id);
          return next;
        }
        return prev;
      });
    }, []);

    const toggleRange = useCallback(function (toId) {
      // Build flat visible task order from filteredBoard columns.
      setSelectedIds(function (prev) {
        const next = new Set(prev);
        if (!filteredBoard || !filteredBoard.columns) return next;
        const order = [];
        for (const col of filteredBoard.columns) {
          for (const t of col.tasks || []) order.push(t.id);
        }
        const anchor = lastSelectedId;
        if (!anchor || anchor === toId) {
          next.add(toId);
          return next;
        }
        const aIdx = order.indexOf(anchor);
        const bIdx = order.indexOf(toId);
        if (aIdx === -1 || bIdx === -1) {
          next.add(toId);
          return next;
        }
        const lo = Math.min(aIdx, bIdx);
        const hi = Math.max(aIdx, bIdx);
        for (let i = lo; i <= hi; i++) next.add(order[i]);
        return next;
      });
      setLastSelectedId(toId);
    }, [filteredBoard, lastSelectedId]);

    const selectAllVisible = useCallback(function () {
      if (!filteredBoard || !filteredBoard.columns) return;
      const next = new Set();
      for (const col of filteredBoard.columns) {
        for (const t of col.tasks || []) next.add(t.id);
      }
      setSelectedIds(next);
      if (next.size > 0) {
        const first = Array.from(next)[0];
        setLastSelectedId(first);
      }
    }, [filteredBoard]);

    const selectAllInColumn = useCallback(function (columnName) {
      if (!filteredBoard || !filteredBoard.columns) return;
      const col = filteredBoard.columns.find(function (c) { return c.name === columnName; });
      if (!col) return;
      const allSelected = col.tasks && col.tasks.length > 0 && col.tasks.every(function (t) { return selectedIds.has(t.id); });
      const next = new Set(selectedIds);
      if (allSelected) {
        for (const t of col.tasks || []) next.delete(t.id);
      } else {
        for (const t of col.tasks || []) next.add(t.id);
      }
      setSelectedIds(next);
      if (col.tasks && col.tasks.length > 0) setLastSelectedId(col.tasks[0].id);
    }, [filteredBoard, selectedIds]);

    const applyBulk = useCallback(function (patch, confirmMsg) {
      if (selectedIds.size === 0) return;
      const count = selectedIds.size;
      const run = function () {
        const finalPatch = patch;
        const body = Object.assign({ ids: Array.from(selectedIds) }, finalPatch);
        // Optimistic UI for status moves (same pattern as moveSelected).
        if (finalPatch.status) {
          setBoardData(function (b) {
            if (!b) return b;
            const moved = [];
            const columns = b.columns.map(function (col) {
              const kept = [];
              for (const t of col.tasks) {
                if (selectedIds.has(t.id)) moved.push(Object.assign({}, t, { status: finalPatch.status }));
                else kept.push(t);
              }
              return Object.assign({}, col, { tasks: kept });
            });
            const dest = columns.find(function (c) { return c.name === finalPatch.status; });
            if (dest) dest.tasks = moved.concat(dest.tasks);
            return Object.assign({}, b, { columns });
          });
        }
        SDK.fetchJSON(withBoard(`${API}/tasks/bulk`, board), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        })
          .then(function (res) {
            const failed = (res.results || []).filter(function (r) { return !r.ok; });
            if (failed.length > 0) {
              setError(tx(t, "bulkFailed", "Bulk: ") +
                `${failed.length} of ${res.results.length} failed: ` +
                failed.slice(0, 3).map(function (f) { return `${f.id} (${f.error})`; }).join("; "));
              setFailedIds(new Set(failed.map(function (f) { return f.id; })));
            } else {
              setFailedIds(new Set());
            }
            setSelectedIds(new Set());
            setLastSelectedId(null);
            loadBoard();
          })
          .catch(function (e) {
            setError(String(e.message || e));
            setFailedIds(new Set(selectedIds));
            loadBoard();
          });
      };
      if (!confirmMsg) {
        run();
        return;
      }
      confirmFor(Array.from(selectedIds), {
        kind: "confirm",
        title: tx(t, "bulkConfirmTitle", "Apply bulk change"),
        description: confirmMsg,
        confirmLabel: tx(t, "apply", "Apply"),
        destructive: false,
      }).then(function (r) {
        if (r.confirmed) run();
      }).catch(function () { /* cancelled */ });
    }, [selectedIds, loadBoard, board, t, confirmFor]);

    // --- board switching ----------------------------------------------------
    const switchBoard = useCallback(function (nextSlug) {
      if (!nextSlug || nextSlug === board) return;
      // Optimistic UI: clear the current grid + show loading, reset the
      // event cursor so the WS reopens aligned to the new board's
      // latest_event_id on the next loadBoard.
      setBoardData(null);
      setLoadError(null);
      setNotDone(null);
      setShowBoardSettings(false);
      waitingRef.current = [];
      cursorRef.current = 0;
      setLoading(true);
      setBoard(nextSlug);
      writeSelectedBoard(nextSlug);
      // Reset filters so stale search/tenant/assignee don't persist across boards.
      setSearch("");
      setSearchQuery("");
      setTenantFilter("");
      setAssigneeFilter("");
      setIncludeArchived(false);
      setDoneLimit(DONE_PAGE);
      clearSelected();
    }, [board, clearSelected]);

    const createNewBoard = useCallback(function (payload) {
      return SDK.fetchJSON(`${API}/boards`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        // `switch` is client-side only (S7 D5: the server keeps no current board).
        body: JSON.stringify(Object.assign({}, payload, { switch: undefined })),
      }).then(function (res) {
        loadBoardList();
        const slug = res && res.board && res.board.slug;
        if (slug && payload.switch) switchBoard(slug);
        return res;
      });
    }, [loadBoardList, switchBoard, board]);

    // PATCH board metadata (name / description / default project directory).
    // Refreshes the board list so InlineCreate's workspace defaults pick up
    // the new default_workdir immediately.
    const updateBoard = useCallback(function (slug, payload) {
      return SDK.fetchJSON(`${API}/boards/${encodeURIComponent(slug)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }).then(function (res) {
        loadBoardList();
        return res;
      });
    }, [loadBoardList]);

    const deleteBoard = useCallback(function (slug) {
      if (!slug || slug === "default") return Promise.resolve();
      return SDK.fetchJSON(`${API}/boards/${encodeURIComponent(slug)}`, {
        method: "DELETE",
      }).then(function () {
        loadBoardList();
        if (board === slug) switchBoard("default");
      });
    }, [board, loadBoardList, switchBoard]);

    // --- card links (?task=<id>[&board=<slug>]) ---------------------------
    boardNowRef.current = board;
    selectedNowRef.current = selectedTaskId;
    useEffect(function () {
      const link = taskLinkRef.current;
      if (!link) return;
      taskLinkRef.current = null;
      const startBoard = board;
      function finish(found) {
        const outcome = taskLinkOutcome(found, startBoard, boardNowRef.current, selectedNowRef.current);
        if (outcome === "open") {
          if (found !== startBoard) switchBoard(found);
          setSelectedTaskId(link.task);
        } else if (outcome !== "drop") {
          setTaskLinkNote({ id: link.task, failed: outcome === "failed" });
        }
        if (outcome !== "failed") setTaskLinkHold(false);  // failed: hold kept, reload retries
        setLinkPending(false);
      }
      // The list of boards the lookup may need is the page's own, not a second request.
      const fetchOnce = function (url) {
        if (url.indexOf(`${API}/boards`) !== 0) return SDK.fetchJSON(url);
        if (!boardListRequestRef.current) loadBoardList();
        return boardListRequestRef.current;
      };
      findTaskBoard(link.task, startBoard, fetchOnce, API)
        .then(finish, function () { finish(undefined); });
    }, []);  // eslint-disable-line react-hooks/exhaustive-deps

    // Keep the open drawer in the address bar; closing it drops the query.
    useEffect(function () {
      if (selectedTaskId) { setTaskLinkNote(null); setTaskLinkHold(false); }
      else if (taskLinkHold) return;
      writeTaskLink(selectedTaskId, board);
    }, [selectedTaskId, board, taskLinkHold]);

    // The refused delete's own sentence, with the removal the board does allow as the confirm button.
    const offerArchive = useCallback(function (ids, err) {
      return confirmFor(ids, {
        kind: "confirm",
        title: tx(t, "trash.archiveInsteadTitle", "Archive instead?"),
        description: parseApiErrorMessage(err),
        confirmLabel: tx(t, "archive", "Archive"),
        destructive: false,
      }).then(function (r) {
        if (!r.confirmed) return null;
        return SDK.fetchJSON(withBoard(`${API}/tasks/bulk`, board), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids: ids, archive: true }),
        }).then(function (res) {
          const failed = ((res && res.results) || []).filter(function (x) { return !x.ok; });
          loadBoard();
          if (failed.length) setError(failed.map(function (x) { return x.id + ": " + x.error; }).join("; "));
        }).catch(function (e) { setError(parseApiErrorMessage(e)); });
      });
    }, [board, loadBoard, t, confirmFor]);

   const deleteTask = useCallback(function (taskId) {
     return confirmFor([taskId], {
       kind: "confirm",
       title: tx(t, "trash.confirmTitle", "Delete task?"),
       description: tx(t, "trash.confirm", FALLBACK_TRASH.confirm),
       confirmLabel: tx(t, "common.delete", "Delete"),
       destructive: true,
     }).then(function (r) {
       if (!r.confirmed) return null;
       return SDK.fetchJSON(withBoard(`${API}/tasks/${encodeURIComponent(taskId)}`, board), {
         method: "DELETE",
       }).then(function () {
         loadBoard();
         setSelectedIds(function (prev) {
           const next = new Set(prev);
           next.delete(taskId);
           return next;
         });
       }).catch(function (e) {
         if (linearDeleteRefused(e)) return offerArchive([taskId], e);
         setError(String(e.message || e));
       });
     }).catch(function () { /* cancelled */ });
   }, [board, loadBoard, t, confirmFor, offerArchive]);

    const deleteSelected = useCallback(function (count) {
      if (selectedIds.size === 0) return Promise.resolve();
      confirmFor(Array.from(selectedIds), {
        kind: "confirm",
        title: tx(t, "trash.confirmManyTitle", "Delete {n} tasks?", { n: count }),
        description: tx(t, "trash.confirmMany", "Permanently delete {n} selected tasks? This cannot be undone.", { n: count }),
        confirmLabel: tx(t, "common.delete", "Delete"),
        destructive: true,
      }).then(function (r) {
        if (!r.confirmed) return null;
        const ids = Array.from(selectedIds);
        setSelectedIds(new Set());
        return Promise.all(ids.map(function (id) {
          return SDK.fetchJSON(withBoard(`${API}/tasks/${encodeURIComponent(id)}`, board), { method: "DELETE" });
        })).then(function () {
          loadBoard();
        }).catch(function (e) {
          if (linearDeleteRefused(e)) return offerArchive(ids, e);
          setError(String(e.message || e));
        });
      }).catch(function () { /* cancelled */ });
    }, [selectedIds, board, loadBoard, t, confirmFor, offerArchive]);

    // --- render -------------------------------------------------------------
    const renderMd = !config || config.render_markdown !== false;
    const loadedTasks = boardData
      ? boardData.columns.reduce(function (acc, c) { return acc.concat(c.tasks); }, []) : [];

    // The drawer reads its card from /tasks/:id, so a card link shows it without
    // waiting for the board. These are keyed: the same drawer (and a comment
    // being typed in it) stays mounted when the board arrives around it.
    const linkNote = taskLinkNote ? h("div", {
      key: "link-note", className: "text-xs text-muted-foreground px-2", "data-kanban-task-link-missing": "",
    },
      taskLinkNote.failed
        ? tx(t, "taskLinkFailed", "Could not look up card {id} right now; reload to try again.", { id: taskLinkNote.id })
        : tx(t, "taskLinkMissing", "Card {id} was not found on any board.", { id: taskLinkNote.id })) : null;
    const dialogs = h(KanbanDialogs, {
      key: "dialogs",
      dialogProps: kanbanDialogs.dialogProps,
      dialogState: kanbanDialogs.dialogState,
    });
    const notDoneNote = notDone ? h("div", { className: "text-xs text-destructive px-2 flex items-center gap-2", role: "alert", "data-kanban-not-done": "" },
      h("span", null, notDone),
      h("button", {
        type: "button", className: "underline", "aria-label": tx(t, "dismiss", "Dismiss"),
        onClick: function () { setNotDone(null); },
      }, "×")) : null;
    const drawer = selectedTaskId ? h(TaskDrawer, {
      key: `drawer:${board}:${selectedTaskId}`,  // a panel per card: text typed for one is never saved to another
      taskId: selectedTaskId,
      boardSlug: board,
      onClose: function () { setSelectedTaskId(null); },
      onOpenTask: setSelectedTaskId,
      onRefresh: loadBoard,
      renderMarkdown: renderMd,
      allTasks: loadedTasks,
      linkTasksUrl: linkTasksUrl,
      assignees: (boardData && boardData.assignees) || [],
      eventTick: taskEventTick[selectedTaskId] || 0,
      // Hook for the side-drawer's doPatch to use the same in-app
      // dialog machinery as the column-card flow. TaskDetail also
      // owns its own kanbanDialogs so the dialog portal mounts in
      // its tree; we expose requestDialog as the imperative API.
      requestDialog: function (req) { return kanbanDialogs.request(req); },
      whenCurrent: whenCurrent,
      notDoneNote: notDoneNote,  // the drawer can cover the page's own copy of it
    }) : null;

    const needsYou = props.onNeedsYou ? h("div", { key: "needs-you" },
      h(Button, { size: "sm", onClick: props.onNeedsYou }, tx(t, "needsYou.tab", "Needs you"))) : null;

    if (!filteredBoard) {
      return h(ErrorBoundary, null,
        h("div", { className: "hermes-kanban flex flex-col gap-4" },
          needsYou,
          loading ? h("div", { className: "p-8 text-sm text-muted-foreground" },
            tx(t, "loading", "Loading Kanban board…")) :
          loadError ? h(Card, null,
            h(CardContent, { className: "p-6" },
              h("div", { className: "text-sm text-destructive" },
                tx(t, "loadFailed", "Failed to load Kanban board: "), loadError),
              h("div", { className: "text-xs text-muted-foreground mt-2" },
                tx(t, "loadFailedHint",
                  "The backend auto-creates kanban.db on first read. If this persists, check the dashboard logs.")),
            ),
          ) : null,
          linkNote,
          dialogs,
          drawer,
        ),
      );
    }

    const deleteSelectedNow = function (count) {
      whenCurrent(Array.from(selectedIds), look(), function () { deleteSelected(count); });
    };
    // Anything but the server's latest answer says so: the saved copy from the
    // moment it shows, and a board whose refresh failed.
    const old = !isCurrent;
    const oldNote = old ? h("div", {
      key: "old-note", role: "status",
      className: cn("hermes-kanban-old-note", loadError ? "hermes-kanban-old-note--failed" : ""),
      "data-kanban-old": loadError ? "failed" : "updating",
    },
      h("span", null, (loadError
        ? tx(t, "savedCopy.failed", "Could not update: {error} This is not the current board. It is from {when}.", {
            error: loadError.replace(/([^.?!])\s*$/, "$1."), when: new Date(boardData ? loadedAt : savedCopy.at).toLocaleString(),
          })
        : tx(t, "savedCopy.updating", "Updating… This is the board from {when}.", {
            when: new Date(savedCopy.at).toLocaleString(),
          }))),
      loadError ? h("button", { type: "button", className: "underline", onClick: loadBoard },
        tx(t, "savedCopy.retry", "Try again")) : null,
    ) : null;

    return h(ErrorBoundary, null,
      h("div", { className: cn("hermes-kanban flex flex-col gap-4", old ? "hermes-kanban--old" : "") },
        needsYou,
        oldNote,
        h(BoardSwitcher, {
          board: board,
          boardList: boardList,
          onSwitch: function (slug) { switchBoard(slug); loadBoardList(); },
          onNewClick: function () { setShowNewBoard(true); },
          onSettingsClick: function () { needBoardMeta(); setShowBoardSettings(true); },
          onUnbindProject: function () {
            updateBoard(board, { project_id: "" })
              .catch(function (e) { setError(String(e.message || e)); });
          },
          onDeleteBoard: deleteBoard,
          requestDialog: function (req) { return kanbanDialogs.request(req); },
        }),
        showNewBoard ? h(NewBoardDialog, {
          onCancel: function () { setShowNewBoard(false); },
          onCreate: function (payload) {
            return createNewBoard(payload).then(function () { setShowNewBoard(false); });
          },
        }) : null,
        showBoardSettings && !boardMeta ? h("div", { className: "text-xs px-2", role: "status" }, boardMetaNote) : null,
        showBoardSettings && boardMeta ? h(BoardSettingsDialog, {
          board: boardMeta,
          onCancel: function () { setShowBoardSettings(false); },
          onSave: function (payload) {
            return updateBoard(board, payload).then(function () { setShowBoardSettings(false); });
          },
        }) : null,
        h(OrchestrationPanel, null),
        h(AttentionStrip, {
          boardData: shownBoard,
          onOpen: setSelectedTaskId,
        }),
        h(BoardToolbar, {
          board: shownBoard,
          tenantFilter, setTenantFilter,
          assigneeFilter, setAssigneeFilter,
          homeFilter, setHomeFilter, viewerSession,
          includeArchived, setIncludeArchived,
          laneByProfile, setLaneByProfile,
          search, setSearch,
          onNudgeDispatch: function () {
            SDK.fetchJSON(withBoard(`${API}/dispatch?max=8`, board), { method: "POST" })
              .then(loadBoard)
              .catch(function (e) { setError(String(e.message || e)); });
          },
          onRefresh: loadBoard,
        }),
       selectedIds.size > 0 ? h(BulkActionBar, {
         count: selectedIds.size,
         assignees: (boardData && boardData.assignees) || [],
         onApply: function (patch, confirmMsg) {
           whenCurrent(Array.from(selectedIds), look(), function () { applyBulk(patch, confirmMsg); });
         },
         onClear: clearSelected,
         onSelectAllVisible: selectAllVisible,
         onDelete: deleteSelectedNow,
       }) : null,
        error ? h("div", { className: "text-xs text-destructive px-2" }, error) : null,
        notDoneNote,
        linearReceiptFor(linearNotice, { board: board }) ? h("div", {
          className: "text-xs px-2 flex items-center gap-2 hermes-kanban-linear-notice hermes-kanban-linear-notice--" +
            linearNotice.status,
          "data-kanban-linear-notice": linearNotice.status,
        },
          h("span", null, (linearNotice.task ? linearNotice.task + ": " : "") +
            linearReceiptText(t, { linear: linearNotice })),
          h("button", {
            type: "button", className: "underline", "aria-label": tx(t, "dismiss", "Dismiss"),
            onClick: function () { setLinearNotice(null); },
          }, "×"),
        ) : null,
        linkNote,
        dialogs,
        h(BoardColumns, {
          board: filteredBoard,
          boardMeta: boardMeta,
          boardMetaNote: boardMetaNote,
          needBoardMeta: needBoardMeta,
          laneByProfile,
          selectedIds,
          failedIds,
          draggingTaskId,
          onDragStart: handleDragStart,
          onDragEnd: handleDragEnd,
          toggleSelected,
          toggleRange,
          selectAllInColumn,
          onMove: function (id, status) {
            whenCurrent([id], look(), function () { moveTask(id, status); });
          },
          onMoveSelected: function (status) {
            whenCurrent(Array.from(selectedIds), look(), function () { moveSelected(status); });
          },
          onDelete: function (id) {
            whenCurrent([id], look(), function () { deleteTask(id); });
          },
          onDeleteSelected: deleteSelectedNow,
          onOpen: setSelectedTaskId,
          onCreate: createTask,
          allTasks: loadedTasks,
          linkTasksUrl: linkTasksUrl,
          onShowMore: function () { setDoneLimit(function (n) { return n + DONE_PAGE; }); },
        }),
        drawer,
      ),
    );
  }

  // -------------------------------------------------------------------------
  // "Needs you" (dashboard.kanban.needs_you): every open saved question and
  // every card in the owner's lane, newest first. Read-only: options are
  // text, not buttons; the answer is given in the linked chat.
  // -------------------------------------------------------------------------

  // One example answer for the hint. It never goes against a recommendation:
  // it is the first recommended option, else "Done" for a card. A question
  // that cannot be undone, or that recommends nothing, is never the example.
  function needsYouExample(rows) {
    const safe = rows.map(function (row, i) {
      const pick = row.irreversible ? null
        : row.card ? row.options[0] : row.options.find(function (o) { return o.recommended; });
      return pick ? { n: i + 1, say: pick.say, card: !!row.card } : null;
    }).filter(Boolean);
    return safe.find(function (e) { return !e.card; }) || safe[0] || null;
  }

  // The address of the board itself: ``view`` would open the list again.
  function boardUrl(href) {
    const url = new URL(href);
    url.searchParams.delete("view");
    return url.href;
  }

  function NeedsYouRow(props) {
    const { t } = useI18n();
    const row = props.row;
    const chat = row.chat;
    const ext = { target: "_blank", rel: "noopener noreferrer" };
    return h("li", { className: "hermes-kanban-needs-row" },
      h("div", { className: "hermes-kanban-needs-number" }, props.number),
      h("div", { className: "hermes-kanban-needs-main" },
        h("div", { className: "hermes-kanban-needs-question" }, row.question),
        h("div", { className: "hermes-kanban-needs-meta" },
          tx(t, "needsYou.asked", "Asked {when}", { when: new Date(row.asked_at * 1000).toLocaleString([],
            { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) }),
          chat && chat.name ? ` · ${chat.name}` : "",
          row.card ? ` · ${row.card.id}` : ""),
        row.blocks ? h("div", { className: "hermes-kanban-needs-blocks" },
          tx(t, "needsYou.blocks", "Waiting on this: "), row.blocks) : null,
        row.irreversible ? h("div", { className: "hermes-kanban-needs-typed" },
          tx(t, "needsYou.typed", "Spends money or cannot be undone. Answer it in the chat.")) : null,
        h("ul", { className: "hermes-kanban-needs-options" }, row.options.map(function (o, i) {
          return h("li", {
            key: i,
            className: cn("hermes-kanban-needs-option", o.recommended && "hermes-kanban-needs-option--recommended"),
          },
            // A question's card in the chat letters its options; a board card has none there.
            h("span", null, row.card ? o.text : `${String.fromCharCode(65 + i)}. ${o.text}`),
            o.recommended ? h("strong", null, ` (${tx(t, "needsYou.recommended", "recommended")})`) : null,
            o.say === o.text ? null : h("span", { className: "hermes-kanban-needs-say" },
              tx(t, "needsYou.say", "say “{say}”", { say: o.say })));
        })),
        h("div", { className: "hermes-kanban-needs-links" },
          chat && chat.url ? h("a", Object.assign({ href: chat.url }, ext), tx(t, "needsYou.openChat", "Open the chat")) : null,
          row.card ? h("a", {
            href: taskLinkUrl(boardUrl(window.location.href), row.card.id, row.card.board),
          }, tx(t, "needsYou.openCard", "Open the card")) : null,
          row.link && !row.link.image ? h("a", Object.assign({ href: row.link.url }, ext),
            tx(t, "needsYou.openPage", "See the page")) : null)),
      row.link && row.link.image ? h("a", Object.assign({ href: row.link.url, className: "hermes-kanban-needs-picture" }, ext),
        h("img", { src: row.link.url, loading: "lazy", referrerPolicy: "no-referrer",
          alt: tx(t, "needsYou.picture", "Picture for question {n}", { n: props.number }) })) : null);
  }

  function NeedsYouView(props) {
    const { t } = useI18n();
    const [data, setData] = useState(null);
    const [error, setError] = useState(null);
    useEffect(function () {
      let live = true;
      function load() {
        SDK.fetchJSON(`${API}/needs-you`).then(function (d) {
          if (live) { setData(d); setError(null); }
        }).catch(function (e) { if (live) setError(parseApiErrorMessage(e)); });
      }
      load();
      const timer = setInterval(load, 60000);
      return function () { live = false; clearInterval(timer); };
    }, []);
    const rows = data ? data.rows : [];
    const example = needsYouExample(rows);
    return h("section", { className: "hermes-kanban hermes-kanban-needs", "data-kanban-needs-you": "" },
      h("div", { className: "hermes-kanban-needs-head" },
        h("h2", null, data ? tx(t, "needsYou.title", "Needs you: {n}", { n: rows.length })
          : tx(t, "needsYou.tab", "Needs you")),
        h(Button, { size: "sm", onClick: props.onClose }, tx(t, "needsYou.back", "Back to the board"))),
      error ? h("div", { className: "text-xs text-destructive" }, error) : null,
      data && data.unread.length ? h("div", { className: "hermes-kanban-needs-typed" },
        tx(t, "needsYou.unread", "Not shown, could not be read: "), data.unread.join(", ")) : null,
      data && data.left_out.length ? h("div", { className: "hermes-kanban-needs-meta" },
        tx(t, "needsYou.leftOut", "Questions left out: "), data.left_out.join("; ")) : null,
      !data && !error ? h("p", null, tx(t, "needsYou.loading", "Loading…")) : null,
      data && !rows.length ? h("p", null, tx(t, "needsYou.empty", "Nothing is waiting on you.")) : null,
      rows.length ? h("p", { className: "hermes-kanban-needs-meta" },
        tx(t, "needsYou.hint", "Newest first. Answer each one in its own chat; the short answer is enough."),
        example ? " " + tx(t, "needsYou.example", "For number {n}: “{say}”.", example) : "") : null,
      h("ol", null, rows.map(function (row, i) {
        return h(NeedsYouRow, { key: row.id, row: row, number: i + 1 });
      })));
  }

  // The switch and the two pages. Off (the default) this is the board alone;
  // ``?view=needs-you`` opens the list directly. The settings are read once here,
  // and the board page keeps its place in the tree when they come: it would
  // otherwise start again and send every request twice.
  function KanbanTab() {
    const { t } = useI18n();
    const [config, setConfig] = useState(null);
    const [open, setOpen] = useState(function () {
      return new URLSearchParams(window.location.search).get("view") === "needs-you";
    });
    useEffect(function () {
      SDK.fetchJSON(`${API}/config`).then(function (c) { setConfig(c || {}); })
        .catch(function () { setConfig({ render_markdown: true }); });
    }, []);
    const on = !!config && config.needs_you === true;
    if (open && !config) {
      return h("div", { className: "p-8 text-sm text-muted-foreground" }, tx(t, "needsYou.loading", "Loading…"));
    }
    if (open && on) return h(ErrorBoundary, null, h(NeedsYouView, { onClose: function () {
      window.history.replaceState(window.history.state, "", boardUrl(window.location.href));
      window.dispatchEvent(new PopStateEvent("popstate", { state: window.history.state }));  // as writeTaskLink
      setOpen(false);
    } }));
    return h(KanbanPage, { config: config, onNeedsYou: on ? function () { setOpen(true); } : null });
  }

  // -------------------------------------------------------------------------
  // Attention strip — surfaces every task with active diagnostics,
  // severity-marked (warning/error/critical). Collapsed by default; click
  // Show to expand into per-task rows with Open buttons. Dismissible
  // per session via state flag.
  // -------------------------------------------------------------------------

  function collectDiagTasks(boardData) {
    if (!boardData || !boardData.columns) return [];
    const out = [];
    for (const col of boardData.columns) {
      for (const t of col.tasks || []) {
        if (t.diagnostics && t.diagnostics.length > 0) out.push(t);
        else if (t.warnings && t.warnings.count > 0) out.push(t);
      }
    }
    // Sort: highest severity first (critical > error > warning), then by
    // most recent latest_at.
    const sevIdx = function (s) {
      if (s === "critical") return 3;
      if (s === "error") return 2;
      if (s === "warning") return 1;
      return 0;
    };
    out.sort(function (a, b) {
      const aSev = sevIdx((a.warnings && a.warnings.highest_severity) || "warning");
      const bSev = sevIdx((b.warnings && b.warnings.highest_severity) || "warning");
      if (aSev !== bSev) return bSev - aSev;
      const aLa = (a.warnings && a.warnings.latest_at) || 0;
      const bLa = (b.warnings && b.warnings.latest_at) || 0;
      return bLa - aLa;
    });
    return out;
  }

  function AttentionStrip(props) {
    const { t } = useI18n();
    const [expanded, setExpanded] = useState(false);
    const [dismissed, setDismissed] = useState(false);
    const diagTasks = useMemo(
      function () { return collectDiagTasks(props.boardData); },
      [props.boardData]
    );
    if (dismissed || diagTasks.length === 0) return null;
    // Pick the highest severity present so we can colour the strip.
    let topSev = "warning";
    for (const td of diagTasks) {
      const s = (td.warnings && td.warnings.highest_severity) || "warning";
      if (s === "critical") { topSev = "critical"; break; }
      if (s === "error" && topSev !== "critical") topSev = "error";
    }
    return h("div", {
      className: cn(
        "hermes-kanban-attention",
        "hermes-kanban-attention--" + topSev,
      ),
    },
      h("div", { className: "hermes-kanban-attention-bar" },
        h("span", { className: "hermes-kanban-attention-icon" },
          topSev === "critical" ? "!!!" : topSev === "error" ? "!!" : "⚠"),
        h("span", { className: "hermes-kanban-attention-text" },
          diagTasks.length === 1
            ? tx(t, "taskNeedsAttention", "1 task needs attention")
            // The translations hold the words only, without the number.
            : diagTasks.length + " " + tx(t, "tasksNeedAttention", "tasks need attention"),
        ),
        h("button", {
          className: "hermes-kanban-attention-toggle",
          onClick: function () { setExpanded(function (x) { return !x; }); },
          type: "button",
        }, expanded ? tx(t, "hide", "Hide") : tx(t, "show", "Show")),
        h("button", {
          className: "hermes-kanban-attention-dismiss",
          onClick: function () { setDismissed(true); },
          title: "Hide until next page reload",
          type: "button",
        }, "\u2715"),
      ),
      expanded
        ? h("div", { className: "hermes-kanban-attention-list" },
            diagTasks.map(function (task) {
              const sev = (task.warnings && task.warnings.highest_severity) || "warning";
              const kinds = task.warnings && task.warnings.kinds ? Object.keys(task.warnings.kinds) : [];
              return h("div", {
                key: task.id,
                className: cn(
                  "hermes-kanban-attention-row",
                  "hermes-kanban-attention-row--" + sev,
                ),
              },
                h("span", { className: "hermes-kanban-attention-row-sev" },
                  sev === "critical" ? "!!!" : sev === "error" ? "!!" : "⚠"),
                h("span", { className: "hermes-kanban-attention-row-id" }, task.id),
                h("span", { className: "hermes-kanban-attention-row-title" },
                  task.title || tx(t, "untitled", "(untitled)")),
                h("span", { className: "hermes-kanban-attention-row-meta" },
                  task.assignee ? "@" + task.assignee : tx(t, "unassigned", "unassigned"),
                  " \u00b7 ",
                  kinds.length > 0 ? kinds.join(", ") : tx(t, "diagnostic", "diagnostic"),
                ),
                h("button", {
                  className: "hermes-kanban-attention-row-btn",
                  onClick: function () { props.onOpen(task.id); },
                  type: "button",
                }, tx(t, "open", "Open")),
              );
            }),
          )
        : null,
    );
  }

  // -------------------------------------------------------------------------
  // Diagnostics section — generic renderer for a task's active distress
  // signals. Each diagnostic carries its own title, detail, data payload,
  // and a list of structured actions; the section renders them uniformly
  // regardless of kind. Replaces the hallucination-specific
  // ``RecoveryPopover`` from the previous iteration.
  //
  // Action kinds supported today:
  //   reclaim   → POST /tasks/:id/reclaim
  //   reassign  → POST /tasks/:id/reassign (with profile picker)
  //   unblock   → PATCH /tasks/:id  body: {status: "ready"}
  //   comment   → scroll to the comment input at the bottom of the drawer
  //   cli_hint  → copy payload.command to clipboard
  //   open_docs → open payload.url in a new tab
  // Unknown kinds are rendered as a disabled informational row so the
  // server can add new action kinds without breaking the UI.
  // -------------------------------------------------------------------------

  function DiagnosticActionButton(props) {
    const { t } = useI18n();
    const { action, onExec, busy, extra } = props;
    const label = (action.suggested ? "\u2606 " : "") + action.label;
    const cls = cn(
      "hermes-kanban-diag-action-btn",
      action.suggested ? "hermes-kanban-diag-action-btn--suggested" : "",
    );
    if (action.kind === "reclaim" || action.kind === "reassign" ||
        action.kind === "unblock") {
      return h("button", {
        className: cls,
        disabled: busy || (extra && extra.disabled),
        onClick: function () { onExec(action); },
        type: "button",
      }, label);
    }
    if (action.kind === "cli_hint") {
      return h("button", {
        className: cls,
        disabled: busy,
        onClick: function () { onExec(action); },
        type: "button",
        title: tx(t, "copyCommand", "Copy command to clipboard"),
      }, (extra && extra.copied) ? tx(t, "copied", "Copied") : label);
    }
    if (action.kind === "comment") {
      return h("button", {
        className: cls,
        onClick: function () { onExec(action); },
        type: "button",
      }, label);
    }
    if (action.kind === "open_docs") {
      return h("a", {
        className: cls,
        href: (action.payload && action.payload.url) || "#",
        target: "_blank",
        rel: "noreferrer",
      }, label);
    }
    // Unknown kind — render informational, non-interactive.
    return h("span", { className: cls + " hermes-kanban-diag-action-btn--unknown" },
      label);
  }

  function DiagnosticCard(props) {
    const { t } = useI18n();
    const { diag, task, boardSlug, assignees, onRefresh } = props;
    const [busy, setBusy] = useState(false);
    const [msg, setMsg] = useState(null);
    const [copiedKey, setCopiedKey] = useState(null);
    const [reassignProfile, setReassignProfile] = useState(task.assignee || "");

    const execAction = function (action) {
      if (busy) return;
      if (action.kind === "cli_hint") {
        const cmd = (action.payload && action.payload.command) || action.label;
        const fallback = function () {
          // The clipboard API is unavailable in this context. The native
          // window.prompt is acceptable here because:
          //   (a) The success path doesn't open a dialog at all (just
          //       sets `copiedKey` for 2 seconds), and
          //   (b) the fallback only fires when the browser blocks
          //       navigator.clipboard, which is rare.
          // Documented carve-out — see issue #50547 followups for the
          // dedicated copyFallback dialog body that will replace this
          // once ConfirmDialog grows a `disabled` prop upstream.
          window.prompt("Copy this command:", cmd);
        };
        try {
          const p = navigator.clipboard && navigator.clipboard.writeText(cmd);
          if (p && p.then) {
            p.then(function () {
              setCopiedKey(action.label);
              setTimeout(function () { setCopiedKey(null); }, 2000);
            }).catch(fallback);
          } else {
            fallback();
          }
        } catch (_) {
          fallback();
        }
        return;
      }
      if (action.kind === "comment") {
        // Scroll the comment input into view; the drawer already has one
        // at the bottom. Focus it so the operator can start typing.
        const ta = document.querySelector(".hermes-kanban-drawer-comment-row input, .hermes-kanban-drawer-comment-row textarea");
        if (ta) {
          ta.scrollIntoView({ behavior: "smooth", block: "nearest" });
          ta.focus();
        }
        return;
      }
      if (action.kind === "unblock") {
        setBusy(true); setMsg(null);
        const url = withBoard(`${API}/tasks/${encodeURIComponent(task.id)}`, boardSlug);
        SDK.fetchJSON(url, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ status: "ready" }),
        }).then(function () {
          setMsg({ ok: true, text: tx(t, "unblockedMessage",
            "Unblocked {id}. Task is ready for the next tick.", { id: task.id }) });
          if (onRefresh) onRefresh();
        }).catch(function (err) {
          setMsg({ ok: false, text: tx(t, "unblockFailed", "Unblock failed: ") + (err.message || err) });
        }).then(function () { setBusy(false); });
        return;
      }
      if (action.kind === "reclaim") {
        setBusy(true); setMsg(null);
        const url = withBoard(`${API}/tasks/${encodeURIComponent(task.id)}/reclaim`, boardSlug);
        SDK.fetchJSON(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ reason: `recovery action for ${diag.kind}` }),
        }).then(function () {
          setMsg({ ok: true, text: tx(t, "reclaimedMessage",
            "Reclaimed {id}. Task is back to ready.", { id: task.id }) });
          if (onRefresh) onRefresh();
        }).catch(function (err) {
          setMsg({ ok: false, text: tx(t, "reclaimFailed", "Reclaim failed: ") + (err.message || err) });
        }).then(function () { setBusy(false); });
        return;
      }
      if (action.kind === "reassign") {
        if (!reassignProfile) {
          setMsg({ ok: false, text: tx(t, "pickProfileFirst", "Pick a profile first.") });
          return;
        }
        setBusy(true); setMsg(null);
        const url = withBoard(`${API}/tasks/${encodeURIComponent(task.id)}/reassign`, boardSlug);
        const body = {
          profile: reassignProfile || null,
          reclaim_first: !!(action.payload && action.payload.reclaim_first),
          reason: `recovery action for ${diag.kind}`,
        };
        SDK.fetchJSON(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }).then(function () {
          setMsg({
            ok: true,
            text: tx(t, "reassignedMessage", "Reassigned {id} to {profile}.",
              { id: task.id, profile: reassignProfile }),
          });
          if (onRefresh) onRefresh();
        }).catch(function (err) {
          setMsg({ ok: false, text: tx(t, "reassignFailed", "Reassign failed: ") + (err.message || err) });
        }).then(function () { setBusy(false); });
        return;
      }
    };

    // Pull out the reassign action so we can render its picker inline.
    const reassignAction = (diag.actions || []).find(function (a) {
      return a.kind === "reassign";
    });

    const sevClass = "hermes-kanban-diag--" + (diag.severity || "warning");
    return h("div", { className: cn("hermes-kanban-diag", sevClass) },
      h("div", { className: "hermes-kanban-diag-header" },
        h("span", { className: "hermes-kanban-diag-sev" },
          diag.severity === "critical" ? "!!!" :
          diag.severity === "error" ? "!!" : "\u26a0"),
        h("span", { className: "hermes-kanban-diag-title" },
          diag.title),
      ),
      h("div", { className: "hermes-kanban-diag-detail" },
        diag.detail),
      diag.data && Object.keys(diag.data).length > 0
        ? h("div", { className: "hermes-kanban-diag-data" },
            Object.keys(diag.data).map(function (k) {
              const v = diag.data[k];
              if (Array.isArray(v) && v.length > 0 && typeof v[0] === "string" &&
                  v[0].indexOf("t_") === 0) {
                // Task-id list — render as chips.
                return h("div", { key: k, className: "hermes-kanban-diag-data-row" },
                  h("span", { className: "hermes-kanban-diag-data-key" }, k + ":"),
                  v.map(function (x) {
                    return h("code", {
                      key: x, className: "hermes-kanban-event-phantom-chip",
                    }, x);
                  }),
                );
              }
              return h("div", { key: k, className: "hermes-kanban-diag-data-row" },
                h("span", { className: "hermes-kanban-diag-data-key" }, k + ":"),
                h("span", { className: "hermes-kanban-diag-data-val" },
                  Array.isArray(v) ? v.join(", ") : String(v)),
              );
            }),
          )
        : null,
      // Inline reassign picker — only shown when the diagnostic offers
      // a reassign action. Profile list comes from the board payload.
      reassignAction
        ? h("div", { className: "hermes-kanban-diag-reassign-row" },
            h("span", { className: "hermes-kanban-diag-reassign-label" },
              tx(t, "reassignTo", "Reassign to:")),
            h("select", {
              className: "hermes-kanban-recovery-select",
              value: reassignProfile,
              onChange: function (e) { setReassignProfile(e.target.value); },
            },
              h("option", { value: "" }, "(unassigned)"),
              (assignees || []).map(function (a) {
                return h("option", { key: a, value: a }, a);
              }),
            ),
          )
        : null,
      h("div", { className: "hermes-kanban-diag-actions" },
        (diag.actions || []).map(function (a, i) {
          return h(DiagnosticActionButton, {
            key: a.kind + i,
            action: a,
            onExec: execAction,
            busy: busy,
            extra: {
              copied: copiedKey === a.label,
              disabled: (a.kind === "reassign" && !reassignProfile),
            },
          });
        }),
      ),
      msg
        ? h("div", {
            className: cn(
              "hermes-kanban-diag-msg",
              msg.ok ? "hermes-kanban-diag-msg--ok" : "hermes-kanban-diag-msg--err",
            ),
          }, msg.text)
        : null,
    );
  }

  function DiagnosticsSection(props) {
    const { t } = useI18n();
    const diags = props.diagnostics || [];
    const hasOpenDiags = diags.length > 0;
    const [open, setOpen] = useState(hasOpenDiags);
    useEffect(function () {
      if (hasOpenDiags) setOpen(true);
    }, [hasOpenDiags]);
    if (!hasOpenDiags && !props.alwaysVisible) {
      // Nothing active. Collapse the section entirely rather than showing
      // an empty "Recovery" header — keeps clean tasks visually clean.
      return null;
    }
    return h("div", { className: "hermes-kanban-section" },
      h("div", { className: "hermes-kanban-section-head-row" },
        h("span", { className: "hermes-kanban-section-head" },
          hasOpenDiags
            ? h("span", { className: "hermes-kanban-section-head-warning" },
                `\u26a0 ${tx(t, "diagnostics", "Diagnostics")} (${diags.length})`)
            : tx(t, "diagnostics", "Diagnostics"),
        ),
        h("button", {
          className: "hermes-kanban-section-toggle",
          onClick: function () { setOpen(function (x) { return !x; }); },
          type: "button",
        }, open ? tx(t, "hide", "Hide") : tx(t, "show", "Show")),
      ),
      open
        ? h("div", { className: "hermes-kanban-diag-list" },
            diags.map(function (d, i) {
              return h(DiagnosticCard, {
                key: props.task.id + ":" + d.kind + i,
                diag: d,
                task: props.task,
                boardSlug: props.boardSlug,
                assignees: props.assignees,
                onRefresh: props.onRefresh,
              });
            }),
          )
        : null,
    );
  }

    // -------------------------------------------------------------------------
  // Board switcher (multi-project)
  // -------------------------------------------------------------------------

  // Small `?` affordance next to the board controls. Opens the kanban docs
  // page in a new tab so users can look up what any of the widgets mean
  // without losing the current board view.
  function DocsLink() {
    return h("a", {
      href: DOCS_URL,
      target: "_blank",
      rel: "noopener noreferrer",
      className: "hermes-kanban-docs-link",
      title: "Open Hermes Kanban docs in a new tab",
      "aria-label": "Hermes Kanban documentation",
    }, "?");
  }

  // ---------------------------------------------------------------------
  // OrchestrationPanel — collapsible settings panel for the kanban
  // orchestrator (orchestrator profile picker, default assignee picker,
  // auto-decompose toggle, plus per-profile description editing with
  // auto-generate). Backed by /orchestration + /profiles endpoints.
  // ---------------------------------------------------------------------

  function OrchestrationPanel() {
    const [expanded, setExpanded] = useState(false);
    const [settings, setSettings] = useState(null);
    const [profiles, setProfiles] = useState([]);
    const [busy, setBusy] = useState({});
    const [msg, setMsg] = useState(null);

    const loadAll = useCallback(function () {
      Promise.all([
        SDK.fetchJSON(`${API}/orchestration`),
        SDK.fetchJSON(`${API}/profiles`),
      ]).then(function (results) {
        setSettings(results[0] || null);
        setProfiles((results[1] && results[1].profiles) || []);
        setMsg(null);
      }).catch(function (err) {
        setMsg({ ok: false, text: "Failed to load: " + (err.message || String(err)) });
      });
    }, []);

    useEffect(function () {
      // Load on mount so the collapsed pill shows the real mode without
      // requiring the user to expand the panel first.
      if (settings === null) loadAll();
    }, [settings, loadAll]);

    const saveSettings = function (patch) {
      setMsg(null);
      return SDK.fetchJSON(`${API}/orchestration`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      }).then(function (res) {
        setSettings(res);
        setMsg({ ok: true, text: "Settings saved." });
        return res;
      }).catch(function (err) {
        setMsg({ ok: false, text: "Save failed: " + (err.message || String(err)) });
      });
    };

    const saveProfileDescription = function (name, description) {
      setBusy(function (b) { return Object.assign({}, b, { [name]: "save" }); });
      return SDK.fetchJSON(`${API}/profiles/${encodeURIComponent(name)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ description: description }),
      }).then(function () {
        loadAll();
        setMsg({ ok: true, text: `Description saved for ${name}.` });
      }).catch(function (err) {
        setMsg({ ok: false, text: "Save failed: " + (err.message || String(err)) });
      }).then(function () {
        setBusy(function (b) {
          const next = Object.assign({}, b); delete next[name]; return next;
        });
      });
    };

    const autoGenerateDescription = function (name, overwrite) {
      setBusy(function (b) { return Object.assign({}, b, { [name]: "auto" }); });
      return SDK.fetchJSON(`${API}/profiles/${encodeURIComponent(name)}/describe-auto`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ overwrite: !!overwrite }),
      }).then(function (res) {
        if (res && res.ok) {
          loadAll();
          setMsg({ ok: true, text: `Auto-generated description for ${name}.` });
        } else {
          setMsg({
            ok: false,
            text: "Auto-generate failed: " + ((res && res.reason) || "unknown error"),
          });
        }
      }).catch(function (err) {
        setMsg({ ok: false, text: "Auto-generate failed: " + (err.message || String(err)) });
      }).then(function () {
        setBusy(function (b) {
          const next = Object.assign({}, b); delete next[name]; return next;
        });
      });
    };

    const headerLabel = expanded
      ? "▾ Orchestration settings"
      : "▸ Orchestration settings";

    // Mode pill — always visible (collapsed or expanded). One click flips
    // between Auto and Manual. Auto = dispatcher decomposes new triage tasks
    // every tick. Manual = pre-PR behavior, the user clicks ⚗ Decompose on
    // each triage card (or runs `hermes kanban decompose <id>`) and tasks
    // stay in triage until then.
    const autoOn = !!(settings && settings.auto_decompose);
    const modePillTitle = settings === null
      ? "Loading mode…"
      : (autoOn
          ? "Orchestration: Auto — the dispatcher decomposes new triage tasks automatically every tick. Click to switch to Manual (pre-PR behavior)."
          : "Orchestration: Manual — triage tasks stay in triage until you click ⚗ Decompose on each card. Click to switch to Auto.");
    const modePill = h("button", {
      type: "button",
      onClick: function () {
        if (settings === null) return;  // not loaded yet
        saveSettings({ auto_decompose: !autoOn });
      },
      disabled: settings === null,
      title: modePillTitle,
      className: "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 "
                 + "text-xs font-medium "
                 + (autoOn
                    ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                    : "border-muted-foreground/30 bg-muted/30 text-muted-foreground"),
    },
      "Orchestration: ",
      h("span", { className: "ml-1 font-semibold" },
        settings === null ? "…" : (autoOn ? "Auto" : "Manual"))
    );

    if (!expanded) {
      return h("div", { className: "flex items-center gap-3 text-xs" },
        modePill,
        h("button", {
          type: "button",
          onClick: function () { setExpanded(true); },
          className: "underline text-muted-foreground hover:text-foreground",
          title: "Configure the kanban orchestrator (profile picker, default assignee, auto-decompose, profile descriptions)",
        }, headerLabel),
      );
    }

    const profileOptions = profiles.map(function (p) {
      const tag = p.is_default ? " (default)" : "";
      return h(SelectOption, { key: p.name, value: p.name }, p.name + tag);
    });

    return h(Card, { className: "p-3" },
      h(CardContent, { className: "p-2 flex flex-col gap-3" },
        h("div", { className: "flex items-center justify-between" },
          h("button", {
            type: "button",
            onClick: function () { setExpanded(false); },
            className: "text-sm font-medium underline-offset-2 hover:underline",
          }, headerLabel),
          modePill,
          h(Button, { onClick: loadAll, size: "sm" }, "Reload"),
        ),
        msg ? h("div", {
          className: msg.ok ? "hermes-kanban-msg-ok" : "hermes-kanban-msg-err",
        }, msg.text) : null,

        settings ? h("div", { className: "grid gap-3 sm:grid-cols-3" },
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs text-muted-foreground" },
              "Orchestrator profile"),
            h(Select, Object.assign({
              value: settings.orchestrator_profile || "",
              className: "h-8",
            }, selectChangeHandler(function (v) {
              saveSettings({ orchestrator_profile: v });
            })),
              h(SelectOption, { value: "" },
                "(default: " + (settings.active_profile || "default") + ")"),
              profileOptions,
            ),
            h("div", { className: "text-[10px] text-muted-foreground" },
              "Resolved: " + (settings.resolved_orchestrator_profile || "default")),
            h("div", { className: "text-[10px] text-muted-foreground" },
              "Owns the root task after fan-out (wakes back up to judge completion). Does not drive how tasks split — configure the decomposer model under auxiliary.kanban_decomposer."),
          ),
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs text-muted-foreground" },
              "Default assignee"),
            h(Select, Object.assign({
              value: settings.default_assignee || "",
              className: "h-8",
            }, selectChangeHandler(function (v) {
              saveSettings({ default_assignee: v });
            })),
              h(SelectOption, { value: "" },
                "(default: " + (settings.active_profile || "default") + ")"),
              profileOptions,
            ),
            h("div", { className: "text-[10px] text-muted-foreground" },
              "Resolved: " + (settings.resolved_default_assignee || "default")),
          ),
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs text-muted-foreground" },
              "Orchestration mode"),
            h("label", { className: "flex items-center gap-2 text-xs h-8" },
              h(Checkbox, {
                checked: !!settings.auto_decompose,
                onCheckedChange: function (checked) {
                  saveSettings({ auto_decompose: checked === true });
                },
              }),
              "Auto-decompose triage tasks",
            ),
            h("div", { className: "text-[10px] text-muted-foreground" },
              settings.auto_decompose
                ? "The dispatcher decomposes new triage tasks automatically."
                : "Triage tasks stay in triage until you click ⚗ Decompose."),
          ),
        ) : h("div", { className: "text-xs text-muted-foreground" },
          "Loading…"),

        h("div", { className: "border-t pt-3" },
          h(Label, { className: "text-xs text-muted-foreground" },
            "Profile descriptions"),
          h("div", { className: "text-[10px] text-muted-foreground pb-2" },
            "Descriptions guide the decomposer's routing. Click ⚗ to auto-generate, or edit and save."),
          profiles.length === 0
            ? h("div", { className: "text-xs text-muted-foreground" }, "No profiles installed.")
            : h("div", { className: "flex flex-col gap-2" },
                profiles.map(function (p) {
                  return h(ProfileDescriptionRow, {
                    key: p.name,
                    profile: p,
                    busy: busy[p.name] || null,
                    onSave: saveProfileDescription,
                    onAuto: autoGenerateDescription,
                  });
                }),
              ),
        ),
      ),
    );
  }

  function ProfileDescriptionRow(props) {
    const p = props.profile;
    const [draft, setDraft] = useState(p.description || "");
    const busy = props.busy;
    // Re-sync the local draft if the server-side description changes (e.g.
    // after auto-generate). Cheap because re-runs only happen on prop change.
    useEffect(function () {
      setDraft(p.description || "");
    }, [p.description]);

    const tag = p.description_auto && p.description ? " [auto, review]" : "";
    return h("div", { className: "flex flex-col gap-1 border-l-2 pl-2",
      style: { borderColor: p.description ? "#888" : "#cc6" } },
      h("div", { className: "flex items-center gap-2 text-xs" },
        h("span", { className: "font-medium" }, p.name),
        p.is_default ? h("span", { className: "text-[10px] text-muted-foreground" }, "(default)") : null,
        p.description_auto && p.description
          ? h("span", { className: "text-[10px] text-yellow-600" }, "auto — review")
          : null,
        !p.description
          ? h("span", { className: "text-[10px] text-yellow-600" }, "⚠ no description")
          : null,
      ),
      h("div", { className: "flex items-center gap-2" },
        h(Input, {
          value: draft,
          onChange: function (e) { setDraft(e.target.value); },
          placeholder: "What is this profile good at?",
          className: "h-7 text-xs flex-1",
        }),
        h(Button, {
          onClick: function () { props.onSave(p.name, draft); },
          size: "sm",
          disabled: !!busy || draft === (p.description || ""),
          title: "Save the description above as user-authored",
        }, busy === "save" ? "Saving…" : "Save"),
        h(Button, {
          onClick: function () { props.onAuto(p.name, true); },
          size: "sm",
          disabled: !!busy,
          title: "Auto-generate a description from this profile's skills and model",
        }, busy === "auto" ? "Generating…" : "⚗ Auto"),
      ),
    );
  }

  // Readout of the board's project binding (GET /boards annotates every
  // board with project_id + project_name). The × sends PATCH
  // {project_id: ""} — the same clear the settings dialog uses — so the
  // binding is visible and removable without opening Settings.
  function BoardProjectBadge(props) {
    const { t } = useI18n();
    const b = props.board;
    if (!b || !b.project_id) return null;
    return h(Badge, {
      variant: "outline",
      className: "hermes-kanban-board-project text-xs font-normal gap-1",
      title: tx(t, "boardProjectBadgeTitle", "New tasks on this board inherit this project"),
    },
      tx(t, "boardProjectBadge", "Project: {name}", { name: b.project_name || b.project_id }),
      h("button", {
        type: "button",
        className: "hermes-kanban-board-project-unbind",
        "aria-label": tx(t, "unbindProject", "Unbind project"),
        title: tx(t, "unbindProject", "Unbind project"),
        onClick: props.onUnbind,
      }, "×"),
    );
  }

  function BoardSwitcher(props) {
    const { t } = useI18n();
    const list = props.boardList || [];
    const current = list.find(function (b) { return b.slug === props.board; });
    const currentName = current && current.name ? current.name : props.board;
    const currentTotal = current ? current.total : 0;
    const hasMultipleBoards = list.length > 1;

    // Hide entirely when only the default board exists AND it's empty —
    // single-project users never see boards UI unless they ask for it.
    // We show the [+ New board] affordance as soon as any board has a
    // task (so the user can discover multi-project before they need it)
    // OR when any non-default board exists.
    const totalAcrossAllBoards = list.reduce(function (n, b) { return n + (b.total || 0); }, 0);
    const shouldShow = hasMultipleBoards || totalAcrossAllBoards > 0;
    if (!shouldShow) {
      return h("div", {
        className: "hermes-kanban-boardswitcher-compact",
        title: tx(t, "boardSwitcherHint", "Boards let you separate unrelated streams of work"),
      },
        h(Button, {
          onClick: props.onNewClick,
          size: "sm",
          className: "h-7 text-xs",
        }, tx(t, "newBoard", "+ New board")),
        h(Button, {
          onClick: props.onSettingsClick,
          size: "sm",
          className: "h-7 text-xs",
          title: tx(t, "boardSettingsTitle",
            "Board settings — name, description, and the default project directory new tasks inherit"),
        }, tx(t, "boardSettings", "Settings")),
        h(BoardProjectBadge, { board: current, onUnbind: props.onUnbindProject }),
        h(DocsLink, null),
      );
    }

    return h("div", { className: "hermes-kanban-boardswitcher" },
      h("div", { className: "hermes-kanban-boardswitcher-inner" },
        h("div", { className: "flex flex-col gap-0.5" },
          h("div", { className: "text-[11px] tracking-wider text-muted-foreground" },
            tx(t, "board", "Board")),
          h("div", { className: "flex items-center gap-2" },
            h(Select, Object.assign({
              value: props.board,
              className: "h-8 min-w-[220px]",
              "aria-label": "Switch kanban board",
              title: "Boards are independent work streams. Each board has its own tasks, tenants, and assignees.",
            }, selectChangeHandler(function (v) { if (v) props.onSwitch(v); })),
              list.map(function (b) {
                const label = b.total > 0
                  ? `${b.name || b.slug} · ${b.total}`
                  : (b.name || b.slug);
                return h(SelectOption, { key: b.slug, value: b.slug }, label);
              }),
            ),
            h("span", { className: "text-xs text-muted-foreground" },
              `${currentTotal || 0} task${currentTotal === 1 ? "" : "s"}`),
            h(BoardProjectBadge, { board: current, onUnbind: props.onUnbindProject }),
          ),
        ),
        h("div", { className: "flex-1" }),
        h(DocsLink, null),
        h(Button, {
          onClick: props.onSettingsClick,
          size: "sm",
          className: "h-8",
          title: tx(t, "boardSettingsTitle",
            "Board settings — name, description, and the default project directory new tasks inherit"),
        }, tx(t, "boardSettings", "Settings")),
        h(Button, {
          onClick: props.onNewClick,
          size: "sm",
          className: "h-8",
          title: "Create a new board. Useful when you want an unrelated work stream (different project, different team, isolated scratch area).",
        }, tx(t, "newBoard", "+ New board")),
        props.board !== "default"
          ? h(Button, {
            onClick: function () {
              const msg = tx(t, "archiveBoardConfirm",
                "Archive board '{name}'? It will be moved to boards/_archived/ so you can recover it later. Tasks on this board will no longer appear anywhere in the UI.",
                { name: currentName });
              // Prefer the in-app dialog flow if the host wired one.
              if (props.requestDialog) {
                props.requestDialog({
                  kind: "confirm",
                  title: tx(t, "archiveBoardTitle", "Archive this board"),
                  description: msg,
                  confirmLabel: tx(t, "archive", "Archive"),
                  destructive: true,
                }).then(function (r) {
                  if (r.confirmed) props.onDeleteBoard(props.board);
                }).catch(function () { /* cancelled */ });
              } else if (window.confirm(msg)) {
                props.onDeleteBoard(props.board);
              }
            },
            size: "sm",
            className: "h-8",
            title: tx(t, "archiveBoardTitle", "Archive this board"),
          }, tx(t, "archive", "Archive"))
          : null,
      ),
    );
  }

  // Live (non-archived) Hermes projects available for board scoping,
  // fetched from GET /projects on mount. On failure the list stays empty
  // and both dialogs omit the project_id field from their payloads, so a
  // projects-store hiccup can never clear an existing binding.
  function useBoardProjects() {
    const [projects, setProjects] = useState([]);
    useEffect(function () {
      let cancelled = false;
      SDK.fetchJSON(`${API}/projects`)
        .then(function (res) {
          if (!cancelled) setProjects((res && res.projects) || []);
        })
        .catch(function () { /* optional field; keep the list empty */ });
      return function () { cancelled = true; };
    }, []);
    return projects;
  }

  function NewBoardDialog(props) {
    const { t } = useI18n();
    const [slug, setSlug] = useState("");
    const [name, setName] = useState("");
    const [description, setDescription] = useState("");
    const [icon, setIcon] = useState("");
    const [projectDirectory, setProjectDirectory] = useState("");
    const projects = useBoardProjects();
    const [projectId, setProjectId] = useState("");
    const [switchTo, setSwitchTo] = useState(true);
    const [submitting, setSubmitting] = useState(false);
    const [err, setErr] = useState(null);

    // Auto-derive a name from the slug if the user hasn't typed one.
    const autoName = useMemo(function () {
      if (!slug) return "";
      return slug.replace(/[-_]+/g, " ")
        .split(" ")
        .filter(Boolean)
        .map(function (w) { return w[0].toUpperCase() + w.slice(1); })
        .join(" ");
    }, [slug]);

    function onSubmit(ev) {
      if (ev) ev.preventDefault();
      if (!slug.trim()) { setErr("slug is required"); return; }
      setSubmitting(true);
      setErr(null);
      props.onCreate({
        slug: slug.trim(),
        name: name.trim() || autoName || undefined,
        description: description.trim() || undefined,
        icon: icon.trim() || undefined,
        default_workdir: projectDirectory.trim() || undefined,
        // Only send the binding when the selector was actually rendered
        // (projects loaded) and one was picked.
        project_id: (projects.length && projectId) || undefined,
        switch: switchTo,
      }).catch(function (e) {
        setErr(String(e && e.message ? e.message : e));
        setSubmitting(false);
      });
    }

    return h("div", {
      className: "hermes-kanban-dialog-backdrop",
      onClick: function (e) { if (e.target === e.currentTarget) props.onCancel(); },
    },
      h("form", {
        className: "hermes-kanban-dialog",
        onSubmit: onSubmit,
      },
        h("div", { className: "hermes-kanban-dialog-title" },
          tx(t, "newBoardTitle", "New board")),
        h("div", { className: "text-xs text-muted-foreground mb-2" },
          tx(t, "newBoardDescription",
            "Boards let you separate unrelated streams of work — one per project, repo, or domain. Workers on one board never see another board's tasks.")),
        h("div", { className: "flex flex-col gap-3" },
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" }, tx(t, "slug", "Slug"), " ",
              h("span", { className: "text-muted-foreground" },
                tx(t, "slugHint", "— lowercase, hyphens, e.g. atm10-server"))),
            h(Input, {
              value: slug,
              onChange: function (e) { setSlug(e.target.value.toLowerCase().replace(/[^a-z0-9\-_]/g, "-")); },
              placeholder: "atm10-server",
              autoFocus: true,
              className: "h-8",
            }),
          ),
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" }, tx(t, "displayName", "Display name"), " ",
              h("span", { className: "text-muted-foreground" },
                tx(t, "displayNameHint", "(optional)"))),
            h(Input, {
              value: name,
              onChange: function (e) { setName(e.target.value); },
              placeholder: autoName || tx(t, "displayName", "Display name"),
              className: "h-8",
            }),
          ),
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" }, tx(t, "description", "Description"), " ",
              h("span", { className: "text-muted-foreground" },
                tx(t, "descriptionHint", "(optional)"))),
            h(Input, {
              value: description,
              onChange: function (e) { setDescription(e.target.value); },
              placeholder: "What goes on this board?",
              className: "h-8",
            }),
          ),
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" },
              tx(t, "projectDirectory", "Project directory"), " ",
              h("span", { className: "text-muted-foreground" },
                tx(t, "projectDirectoryHint", "(recommended)"))),
            h(Input, {
              value: projectDirectory,
              onChange: function (e) { setProjectDirectory(e.target.value); },
              placeholder: tx(t, "projectDirectoryPlaceholder",
                "Absolute path to the project folder"),
              title: tx(t, "projectDirectoryHelp",
                "Git projects use preserved worktrees. Other folders use the directory directly. Leave blank only for temporary work."),
              className: "h-8",
              autoCapitalize: "none",
              autoCorrect: "off",
              spellCheck: false,
            }),
            h("div", { className: "text-xs text-muted-foreground" },
              tx(t, "projectDirectoryExplanation",
                "Sets the default location for task files so project output is preserved.")),
          ),
          projects.length ? h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" }, tx(t, "boardProject", "Project"), " ",
              h("span", { className: "text-muted-foreground" },
                tx(t, "boardProjectHint", "(optional)"))),
            h(Select, Object.assign({
              value: projectId,
              className: "h-8",
            }, selectChangeHandler(setProjectId)),
              h(SelectOption, { value: "" },
                tx(t, "boardProjectNone", "No project binding")),
              projects.map(function (p) {
                return h(SelectOption, { key: p.id, value: p.id },
                  p.name || p.slug || p.id);
              }),
            ),
            h("div", { className: "text-xs text-muted-foreground" },
              tx(t, "boardProjectExplanation",
                "Tasks created on this board inherit the bound project.")),
          ) : null,
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" }, tx(t, "icon", "Icon"), " ",
              h("span", { className: "text-muted-foreground" },
                tx(t, "iconHint", "(single character or emoji)"))),
            h(Input, {
              value: icon,
              onChange: function (e) { setIcon(e.target.value.slice(0, 4)); },
              placeholder: "📦",
              className: "h-8 w-24",
            }),
          ),
          h("label", { className: "flex items-center gap-2 text-xs" },
            h(Checkbox, {
              checked: switchTo,
              onCheckedChange: function (checked) { setSwitchTo(checked === true); },
            }),
            tx(t, "switchAfterCreate", "Switch to this board after creating it"),
          ),
        ),
        err ? h("div", { className: "text-xs text-destructive mt-2" }, err) : null,
        h("div", { className: "hermes-kanban-dialog-actions" },
          h(Button, {
            type: "button",
            onClick: props.onCancel,
            size: "sm",
            disabled: submitting,
          }, tx(t, "cancel", "Cancel")),
          h(Button, {
            type: "submit",
            size: "sm",
            disabled: submitting || !slug.trim(),
          }, submitting ? tx(t, "creating", "Creating…") : tx(t, "createBoard", "Create board")),
        ),
      ),
    );
  }

  // Board settings dialog — edit display name, description, the
  // board-level default project directory (default_workdir), and the
  // board's project binding (project_id). The workdir is the board-level
  // setting every new task's workspace kind/path is seeded from;
  // task-level values in the create dialog override it.
  function BoardSettingsDialog(props) {
    const { t } = useI18n();
    const b = props.board || {};
    const [name, setName] = useState(b.name || "");
    const [description, setDescription] = useState(b.description || "");
    const [projectDirectory, setProjectDirectory] = useState(b.default_workdir || "");
    const projects = useBoardProjects();
    const [projectId, setProjectId] = useState(b.project_id || "");
    const [submitting, setSubmitting] = useState(false);
    const [err, setErr] = useState(null);

    function onSubmit(ev) {
      if (ev) ev.preventDefault();
      setSubmitting(true);
      setErr(null);
      // Send default_workdir unconditionally: "" clears it on the server,
      // a path sets it (validated server-side: absolute + existing dir).
      // Exception: a blank directory next to a chosen project is omitted
      // so the server mirrors the project's primary folder into
      // default_workdir — the same seeding the create dialog gets.
      // project_id mirrors that only when the selector was rendered
      // (projects loaded): "" clears the binding, an id scopes the board.
      // When the projects store is unreachable the field is omitted so
      // saving unrelated settings never wipes an existing binding.
      const boundProject = projects.length ? projectId : undefined;
      props.onSave({
        name: name.trim() || undefined,
        description: description.trim() || undefined,
        default_workdir: projectDirectory.trim() || (boundProject ? undefined : ""),
        project_id: boundProject,
      }).catch(function (e) {
        setErr(parseApiErrorMessage(e));
        setSubmitting(false);
      });
    }

    return h("div", {
      className: "hermes-kanban-dialog-backdrop",
      onClick: function (e) { if (e.target === e.currentTarget) props.onCancel(); },
      onKeyDown: function (e) { if (e.key === "Escape") props.onCancel(); },
    },
      h("form", {
        className: "hermes-kanban-dialog",
        onSubmit: onSubmit,
      },
        h("div", { className: "hermes-kanban-dialog-title" },
          tx(t, "boardSettingsTitleFor", "Board settings — {name}",
            { name: b.name || b.slug || "default" })),
        h("div", { className: "flex flex-col gap-3" },
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" }, tx(t, "displayName", "Display name")),
            h(Input, {
              value: name,
              onChange: function (e) { setName(e.target.value); },
              className: "h-8",
            }),
          ),
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" }, tx(t, "description", "Description")),
            h(Input, {
              value: description,
              onChange: function (e) { setDescription(e.target.value); },
              className: "h-8",
            }),
          ),
          h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" },
              tx(t, "projectDirectory", "Project directory")),
            h(Input, {
              value: projectDirectory,
              onChange: function (e) { setProjectDirectory(e.target.value); },
              placeholder: tx(t, "projectDirectoryPlaceholder",
                "Absolute path to the project folder"),
              title: tx(t, "projectDirectoryHelp",
                "Git projects use preserved worktrees. Other folders use the directory directly. Leave blank only for temporary work."),
              className: "h-8",
              autoCapitalize: "none",
              autoCorrect: "off",
              spellCheck: false,
            }),
            h("div", { className: "text-xs text-muted-foreground" },
              tx(t, "projectDirectoryOverrideHint",
                "New tasks inherit this as their workspace default; each task can still override it in the create dialog.")),
          ),
          projects.length ? h("div", { className: "flex flex-col gap-1" },
            h(Label, { className: "text-xs" },
              tx(t, "boardProject", "Project")),
            h(Select, Object.assign({
              value: projectId,
              className: "h-8",
            }, selectChangeHandler(setProjectId)),
              h(SelectOption, { value: "" },
                tx(t, "boardProjectClear", "No binding (clears on save)")),
              projects.map(function (p) {
                return h(SelectOption, {
                  key: p.id,
                  value: p.id,
                }, p.name || p.slug || p.id);
              }),
            ),
            h("div", { className: "text-xs text-muted-foreground" },
              tx(t, "boardProjectSettingsExplanation",
                "Bound project tasks inherit the project. Select “No binding” to clear it.")),
          ) : null,
        ),
        err ? h("div", { className: "text-xs text-destructive mt-2" }, err) : null,
        h("div", { className: "hermes-kanban-dialog-actions" },
          h(Button, {
            type: "button",
            onClick: props.onCancel,
            size: "sm",
            disabled: submitting,
          }, tx(t, "cancel", "Cancel")),
          h(Button, {
            type: "submit",
            size: "sm",
            disabled: submitting,
          }, submitting ? tx(t, "saving", "Saving…") : tx(t, "save", "Save")),
        ),
      ),
    );
  }

  // -------------------------------------------------------------------------
  // Toolbar
  // -------------------------------------------------------------------------

  function BoardToolbar(props) {
    const { t } = useI18n();
    const tenants = (props.board && props.board.tenants) || [];
    const assignees = (props.board && props.board.assignees) || [];
    return h("div", { className: "flex flex-wrap items-end gap-3" },
      h("div", { className: "flex flex-col gap-1",
                 title: "Fuzzy-match tasks by id, title, or description. Matches across all columns." },
        h(Label, { className: "text-xs text-muted-foreground" }, tx(t, "search", "Search")),
        h(Input, {
          placeholder: tx(t, "filterCards", "Filter cards…"),
          value: props.search,
          onChange: function (e) { props.setSearch(e.target.value); },
          className: "w-56 h-8",
        }),
      ),
      h("div", { className: "flex flex-col gap-1",
                 title: "Tenants are free-form tags on a task (e.g. customer, project, team). Set them via the task drawer or kanban_create." },
        h(Label, { className: "text-xs text-muted-foreground" }, tx(t, "tenant", "Tenant")),
        h(Select, Object.assign({
          value: props.tenantFilter,
          className: "h-8",
        }, selectChangeHandler(props.setTenantFilter)),
          h(SelectOption, { value: "" }, tx(t, "allTenants", "All tenants")),
          tenants.map(function (tn) {
            return h(SelectOption, { key: tn, value: tn }, tn);
          }),
        ),
      ),
      h("div", { className: "flex flex-col gap-1",
                 title: "Filter by assigned Hermes profile. Profiles are the named agent identities that claim and work on tasks." },
        h(Label, { className: "text-xs text-muted-foreground" }, tx(t, "assignee", "Assignee")),
        h(Select, Object.assign({
          value: props.assigneeFilter,
          className: "h-8",
        }, selectChangeHandler(props.setAssigneeFilter)),
          h(SelectOption, { value: "" }, tx(t, "allProfiles", "All profiles")),
          assignees.map(function (a) {
            return h(SelectOption, { key: a, value: a }, a);
          }),
        ),
      ),
      h("div", { className: "flex flex-col gap-1" },
        h(Label, { className: "text-xs text-muted-foreground" }, "Home session"),
        h("div", { className: "hermes-kanban-home-facet", role: "group", "aria-label": "Home session filter" },
          [["this", "This session"], ["unstamped", "Unstamped"],
           ["worker", "Worker-created"], ["all", "All"]].map(function (item) {
            return h("button", {
              key: item[0], type: "button",
              className: cn("hermes-kanban-home-chip", props.homeFilter === item[0] && "hermes-kanban-home-chip--active"),
              "aria-pressed": props.homeFilter === item[0],
              disabled: item[0] === "this" && !props.viewerSession,
              title: item[0] === "worker" ? "Cards a dispatched Kanban worker created (worker-policy provenance on the create event)." :
                item[0] === "this" && !props.viewerSession ? "Open a /kanban?session=<id> link to filter this session." : undefined,
              onClick: function () { props.setHomeFilter(item[0]); },
            }, item[1]);
          }),
        ),
      ),
      h("label", { className: "flex items-center gap-2 text-xs",
                   title: "Include archived tasks in the board view. Archived tasks are hidden by default." },
        h(Checkbox, {
          checked: props.includeArchived,
          onCheckedChange: function (checked) { props.setIncludeArchived(checked === true); },
        }),
        tx(t, "showArchived", "Show archived"),
      ),
      h("label", { className: "flex items-center gap-2 text-xs",
                   title: "Group the Running column by assigned profile" },
        h(Checkbox, {
          checked: props.laneByProfile,
          onCheckedChange: function (checked) { props.setLaneByProfile(checked === true); },
        }),
        tx(t, "lanesByProfile", "Lanes by profile"),
      ),
      h("div", { className: "flex-1" }),
      h(Button, {
        onClick: props.onNudgeDispatch,
        size: "sm",
        title: "Wake the dispatcher to claim ready tasks now instead of waiting for the next tick. Use this after adding tasks if you want them picked up immediately.",
      }, tx(t, "nudgeDispatcher", "Nudge dispatcher")),
      h(Button, {
        onClick: props.onRefresh,
        size: "sm",
        title: "Reload the board from the database. The board auto-refreshes on task events; this is for forcing a re-read.",
      }, tx(t, "refresh", "Refresh")),
      h(Button, {
        onClick: function () {
          props.setSearch("");
          props.setTenantFilter("");
          props.setAssigneeFilter("");
          props.setHomeFilter("all");
          props.setIncludeArchived(false);
        },
        size: "sm",
        title: "Clear all active filters (search, tenant, assignee, home session, archived).",
      }, tx(t, "clearFilters", "Clear filters")),
    );
  }

  // -------------------------------------------------------------------------
  // Bulk action bar (appears when >= 1 card is selected)
  // -------------------------------------------------------------------------

  function BulkActionBar(props) {
    const { t } = useI18n();
    const [assignee, setAssignee] = useState("");
    const [reclaimFirst, setReclaimFirst] = useState(false);
    const [priority, setPriority] = useState("");
    return h("div", { className: "hermes-kanban-bulk" },
      h("span", { className: "hermes-kanban-bulk-count" },
        `${props.count} ${tx(t, "selected", "selected")}`),
      h(Button, {
        onClick: function () { props.onApply({ status: "todo" }); },
        size: "sm",
        title: "Move selected tasks to Todo.",
      }, "→ todo"),
      h(Button, {
        onClick: function () { props.onApply({ status: "ready" }); },
        size: "sm",
        title: "Move selected tasks to Ready. Ready tasks are picked up by the dispatcher on the next tick.",
      }, "→ ready"),
      h(Button, {
        onClick: function () { props.onApply({ status: "blocked" },
          `Block ${props.count} task(s)?`); },
        size: "sm",
        title: "Block selected tasks. Releases any active claims.",
      }, "Block"),
      h(Button, {
        onClick: function () { props.onApply({ status: "ready" },
          `Unblock ${props.count} task(s)?`); },
        size: "sm",
        title: "Unblock selected tasks (promote to Ready).",
      }, "Unblock"),
      h(Button, {
        onClick: function () {
          props.onApply({ status: "done" },
            tx(t, "markDone", "Mark {n} task(s) as done?", { n: props.count }));
        },
        size: "sm",
        title: "Mark selected tasks as done. Releases any claims and unblocks dependent children. You'll be asked for a completion summary.",
      }, tx(t, "complete", "Complete")),
      h(Button, {
        onClick: function () {
          props.onApply({ archive: true },
            tx(t, "markArchived", "Archive {n} task(s)?", { n: props.count }));
        },
        size: "sm",
        title: "Archive selected tasks. They disappear from the default board view but remain in the database.",
      }, tx(t, "archive", "Archive")),
      h(Button, {
        onClick: function () {
          props.onDelete(props.count);
        },
        size: "sm",
        variant: "destructive",
        title: "Permanently delete selected tasks. This cannot be undone.",
      }, tx(t, "delete", "Delete")),
      h("div", { className: "hermes-kanban-bulk-priority",
                 title: "Set priority on selected tasks. Higher = claimed first." },
        h(Input, {
          type: "number",
          value: priority,
          onChange: function (e) { setPriority(e.target.value); },
          placeholder: tx(t, "priority", "pri"),
          className: "h-7 text-xs w-16",
        }),
        h(Button, {
          onClick: function () {
            if (priority === "") return;
            props.onApply({ priority: Number(priority) });
            setPriority("");
          },
          disabled: priority === "",
          size: "sm",
        }, tx(t, "setPriority", "Set priority")),
      ),
      h("div", { className: "hermes-kanban-bulk-reassign",
                 title: "Reassign selected tasks to a different Hermes profile. Pick a profile (or unassign) and click Apply." },
        h(Select, Object.assign({
          value: assignee,
          className: "h-7 text-xs",
        }, selectChangeHandler(setAssignee)),
          h(SelectOption, { value: "" }, "— reassign —"),
          h(SelectOption, { value: "__none__" }, "(unassign)"),
          props.assignees.map(function (a) {
            return h(SelectOption, { key: a, value: a }, a);
          }),
        ),
        h(Button, {
          onClick: function () {
            if (!assignee) return;
            props.onApply({ assignee: assignee === "__none__" ? "" : assignee, reclaim_first: reclaimFirst });
            setAssignee("");
          },
          disabled: !assignee,
          size: "sm",
          title: "Apply the selected assignee to all selected tasks.",
        }, tx(t, "apply", "Apply")),
      ),
      h("label", { className: "hermes-kanban-bulk-reclaim-first", title: "Reclaim any active claims before reassigning" },
        h(Checkbox, {
          checked: reclaimFirst,
          onCheckedChange: function (checked) { setReclaimFirst(checked === true); },
        }),
        "Reclaim first",
      ),
      h("div", { className: "flex-1" }),
      h(Button, {
        onClick: props.onSelectAllVisible,
        size: "sm",
        title: "Select all visible cards across columns.",
      }, "Select all visible"),
      h(Button, {
        onClick: props.onClear,
        size: "sm",
        title: "Deselect all tasks and hide this bar.",
      }, tx(t, "clear", "Clear")),
    );
  }

  // -------------------------------------------------------------------------
  // Trash Drop Zone
  // -------------------------------------------------------------------------

  function TrashDropZone(props) {
    const { t } = useI18n();
    const [dragOver, setDragOver] = useState(false);
    const zoneRef = useRef(null);

    useEffect(function () {
      if (!zoneRef.current) return undefined;
      const el = zoneRef.current;
      function onTouchDelete(e) {
        const taskId = e.detail && e.detail.taskId;
        if (taskId && props.onDelete) props.onDelete(taskId);
      }
      el.addEventListener("hermes-kanban:delete", onTouchDelete);
      return function () { el.removeEventListener("hermes-kanban:delete", onTouchDelete); };
    }, [props.onDelete]);

    const handleDragOver = function (e) {
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      if (!dragOver) setDragOver(true);
    };
    const handleDragLeave = function () { setDragOver(false); };
    const handleDrop = function (e) {
      e.preventDefault();
      setDragOver(false);
      const taskId = e.dataTransfer.getData(MIME_TASK);
      if (!taskId) return;
      if (props.selectedIds && props.selectedIds.has(taskId) && props.selectedIds.size > 1) {
        // Delegate to the bulk-delete path on the parent so we use a
        // single in-app confirmation modal. Falling back to the per-id
        // onDelete path (which would prompt N times) is preserved for
        // hosts that haven't wired onDeleteSelected.
        if (props.onDeleteSelected) {
          props.onDeleteSelected(props.selectedIds.size);
        } else {
          Promise.all(
            Array.from(props.selectedIds).map(function (id) { return props.onDelete(id); })
          ).catch(function () {});
        }
      } else {
        props.onDelete(taskId);
      }
    };

    return h("div", {
      ref: zoneRef,
      "data-kanban-trash": "true",
      className: cn(
        "hermes-kanban-trash",
        dragOver ? "hermes-kanban-trash--drop" : "",
        props.draggingTaskId ? "hermes-kanban-trash--active" : "",
      ),
      onDragOver: handleDragOver,
      onDragLeave: handleDragLeave,
      onDrop: handleDrop,
    },
      h("span", { className: "hermes-kanban-trash-icon" }, "🗑️"),
      h("span", { className: "hermes-kanban-trash-label" },
        tx(t, "trash.dropHint", FALLBACK_TRASH.dropHint)),
    );
  }

  // -------------------------------------------------------------------------
  // Columns
  // -------------------------------------------------------------------------

  function BoardColumns(props) {
    const columnsRef = useRef(null);
    const panRef = useRef({ isPanning: false, startX: 0, scrollLeft: 0 });
    const [isPanning, setIsPanning] = useState(false);
    const [isScrollable, setIsScrollable] = useState(false);

    const checkScrollable = useCallback(function () {
      const el = columnsRef.current;
      setIsScrollable(!!el && el.scrollWidth > el.clientWidth + 1);
    }, []);

    useEffect(function () {
      const el = columnsRef.current;
      if (!el) return undefined;
      if (typeof ResizeObserver !== "undefined") {
        // It reports once when it starts, after the browser's own layout: reading the width here would force one more.
        const observer = new ResizeObserver(checkScrollable);
        observer.observe(el);
        return function () { observer.disconnect(); };
      }
      checkScrollable();
      window.addEventListener("resize", checkScrollable);
      return function () { window.removeEventListener("resize", checkScrollable); };
    }, [checkScrollable, props.board]);

    const isPanBlockedTarget = useCallback(function (target) {
      if (!target) return true;
      if (target.closest && target.closest(".hermes-kanban-card")) return true;
      if (target.closest && target.closest(".hermes-kanban-column-add")) return true;
      if (target.closest && target.closest(".hermes-kanban-col-check")) return true;
      if (target.closest && target.closest("button,input,textarea,select,a,[role='button']")) return true;
      return false;
    }, []);

    const stopPan = useCallback(function () {
      const el = columnsRef.current;
      if (!panRef.current.isPanning) return;
      panRef.current.isPanning = false;
      setIsPanning(false);
      if (el) {
        // Keep cursor feedback instant even before React flushes the state update.
        el.classList.remove("hermes-kanban-columns--panning");
        el.style.userSelect = "";
      }
      if (panRef.current.cleanup) panRef.current.cleanup();
      panRef.current.cleanup = null;
    }, []);

    useEffect(function () {
      return function () { stopPan(); };
    }, [stopPan]);

    const handleMouseDown = useCallback(function (e) {
      if (e.button !== 0) return;
      if (isPanBlockedTarget(e.target)) return;
      const el = columnsRef.current;
      if (!el) return;
      const rect = el.getBoundingClientRect();
      // Preserve the native horizontal scrollbar as a fallback; grab-pan starts above it.
      if (e.clientY >= rect.bottom - 20) return;
      if (el.scrollWidth <= el.clientWidth) return;

      panRef.current.isPanning = true;
      panRef.current.startX = e.clientX;
      panRef.current.scrollLeft = el.scrollLeft;
      setIsPanning(true);
      el.classList.add("hermes-kanban-columns--panning");
      el.style.userSelect = "none";

      function onMouseMove(ev) {
        if (!panRef.current.isPanning) return;
        const dx = ev.clientX - panRef.current.startX;
        el.scrollLeft = panRef.current.scrollLeft - dx;
        ev.preventDefault();
      }
      function onMouseUp() { stopPan(); }

      if (panRef.current.cleanup) panRef.current.cleanup();
      window.addEventListener("mousemove", onMouseMove);
      window.addEventListener("mouseup", onMouseUp, { once: true });
      window.addEventListener("blur", onMouseUp, { once: true });
      panRef.current.cleanup = function () {
        window.removeEventListener("mousemove", onMouseMove);
        window.removeEventListener("mouseup", onMouseUp);
        window.removeEventListener("blur", onMouseUp);
      };
      e.preventDefault();
    }, [isPanBlockedTarget, stopPan]);

    const handleDragStart = useCallback(function (e) {
      const card = e.target.closest && e.target.closest(".hermes-kanban-card");
      if (!card) return;
      const taskId = card.getAttribute("data-task-id");
      if (taskId && props.onDragStart) props.onDragStart(taskId);
    }, [props.onDragStart]);
    const handleDragEnd = useCallback(function () {
      if (props.onDragEnd) props.onDragEnd();
    }, [props.onDragEnd]);
    return h("div", {
      ref: columnsRef,
      className: cn(
        "hermes-kanban-columns",
        isScrollable ? "hermes-kanban-columns--scrollable" : "",
        isPanning ? "hermes-kanban-columns--panning" : "",
      ),
      onDragStart: handleDragStart,
      onDragEnd: handleDragEnd,
      onMouseDown: handleMouseDown,
    },
      props.board.columns.map(function (col, i) {
        return h(Column, {
          key: col.name,
          offScreen: i * COLUMN_PX > window.innerWidth,
          column: col,
          boardMeta: props.boardMeta,
          boardMetaNote: props.boardMetaNote,
          needBoardMeta: props.needBoardMeta,
          laneByProfile: props.laneByProfile,
          selectedIds: props.selectedIds,
          failedIds: props.failedIds,
          draggingTaskId: props.draggingTaskId,
          toggleSelected: props.toggleSelected,
          toggleRange: props.toggleRange,
          selectAllInColumn: props.selectAllInColumn,
          onMove: props.onMove,
          onMoveSelected: props.onMoveSelected,
          onOpen: props.onOpen,
          onCreate: props.onCreate,
          allTasks: props.allTasks,
          linkTasksUrl: props.linkTasksUrl,
          onShowMore: props.onShowMore,
        });
      }),
      h(TrashDropZone, {
        draggingTaskId: props.draggingTaskId,
        selectedIds: props.selectedIds,
        onDelete: props.onDelete,
        onDeleteSelected: props.onDeleteSelected,
      }),
    );
  }

  function Column(props) {
    const { t } = useI18n();
    const [dragOver, setDragOver] = useState(false);
    const [showCreate, setShowCreate] = useState(false);
    const colRef = useRef(null);

    // Listen for our synthetic touch-drop events from attachTouchDrag().
    useEffect(function () {
      if (!colRef.current) return undefined;
      const el = colRef.current;
      function onTouchDrop(e) {
        if (e.detail && e.detail.status === props.column.name) {
          const taskId = e.detail.taskId;
          if (props.selectedIds && props.selectedIds.has(taskId) && props.selectedIds.size > 1 && props.onMoveSelected) {
            props.onMoveSelected(props.column.name);
          } else {
            props.onMove(taskId, props.column.name);
          }
        }
      }
      el.addEventListener("hermes-kanban:drop", onTouchDrop);
      return function () { el.removeEventListener("hermes-kanban:drop", onTouchDrop); };
    }, [props.column.name, props.onMove, props.selectedIds, props.onMoveSelected]);

    const handleDragOver = function (e) {
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      if (!dragOver) setDragOver(true);
    };
    const handleDragLeave = function () { setDragOver(false); };
    const handleDrop = function (e) {
      e.preventDefault();
      setDragOver(false);
      const taskId = e.dataTransfer.getData(MIME_TASK);
      if (!taskId) return;
      if (props.selectedIds && props.selectedIds.has(taskId) && props.selectedIds.size > 1) {
        if (props.onMoveSelected) props.onMoveSelected(props.column.name);
      } else {
        props.onMove(taskId, props.column.name);
      }
    };

    const lanes = useMemo(function () {
      if (!props.laneByProfile || props.column.name !== "running") return null;
      const byProfile = {};
      for (const tk of props.column.tasks) {
        const key = tk.assignee || "(unassigned)";
        (byProfile[key] = byProfile[key] || []).push(tk);
      }
      return Object.keys(byProfile).sort().map(function (k) {
        return { assignee: k, tasks: byProfile[k] };
      });
    }, [props.column, props.laneByProfile]);

    // A column starts with the cards that can be on the screen; the rest follow
    // once those are painted.
    const [started, setStarted] = useState(false);
    useEffect(function () {
      // A timer alone can fire before the frame that shows them; one set inside a frame cannot.
      // A hidden tab draws no frames, so it does not wait for one.
      let timer = null, frame = null;
      const start = function () { timer = setTimeout(function () { setStarted(true); }, 0); };
      if (document.hidden) start(); else frame = requestAnimationFrame(start);
      return function () { clearTimeout(timer); if (frame !== null) cancelAnimationFrame(frame); };
    }, []);

    // Kept between renders: typing in the search box or opening a card must not
    // go through every card of the board.
    const { selectedIds, failedIds, draggingTaskId, toggleSelected, toggleRange, onOpen } = props;
    const cards = useMemo(function () {
      const draggingMany = draggingTaskId && selectedIds.size > 1 && selectedIds.has(draggingTaskId);
      let left = started ? Infinity : props.offScreen ? 0 : FIRST_CARDS;
      const draw = function (tasks) {
        const shown = tasks.slice(0, left);
        left -= shown.length;
        return shown.map(function (tk, i) {
          return h(TaskCard, {
            key: tk.id, task: tk, first: i < FIRST_CARDS,
            selected: selectedIds.has(tk.id),
            failed: failedIds && failedIds.has(tk.id),
            draggingSource: draggingMany && selectedIds.has(tk.id),
            toggleSelected: toggleSelected,
            toggleRange: toggleRange,
            onOpen: onOpen,
          });
        });
      };
      return !lanes ? draw(props.column.tasks) : lanes.map(function (lane) {
        return h("div", { key: lane.assignee, className: "hermes-kanban-lane" },
          h("div", { className: "hermes-kanban-lane-head" },
            h("span", { className: "hermes-kanban-lane-name" }, lane.assignee),
            h("span", { className: "hermes-kanban-lane-count" }, lane.tasks.length),
          ),
          draw(lane.tasks),
        );
      });
    }, [props.column, lanes, started, selectedIds, failedIds, draggingTaskId, toggleSelected, toggleRange, onOpen]);

    const colHelp = getColumnHelp(t, props.column.name);
    const colLabel = getColumnLabel(t, props.column.name);
    // ``total`` counts cards the server holds back (done column only).
    const loaded = props.column.tasks.length;
    const count = props.column.total == null ? loaded : props.column.total;

    return h("div", {
      ref: colRef,
      "data-kanban-column": props.column.name,
      className: cn(
        "hermes-kanban-column",
        dragOver ? "hermes-kanban-column--drop" : "",
      ),
      onDragOver: handleDragOver,
      onDragLeave: handleDragLeave,
      onDrop: handleDrop,
    },
      h("div", { className: "hermes-kanban-column-header",
                 title: colHelp || "" },
        h(Checkbox, {
          className: "hermes-kanban-col-check",
          title: "Select all tasks in this column",
          "aria-label": `Select all tasks in ${colLabel || props.column.name}`,
          checked: props.column.tasks.length > 0 && props.column.tasks.every(function (t) { return props.selectedIds.has(t.id); }),
          onCheckedChange: function () {
            if (props.selectAllInColumn) props.selectAllInColumn(props.column.name);
          },
          onClick: function (e) { e.stopPropagation(); },
        }),
        h("span", { className: cn("hermes-kanban-dot", COLUMN_DOT[props.column.name]) }),
        h("span", { className: "hermes-kanban-column-label" },
          colLabel || props.column.name),
        h("span", { className: "hermes-kanban-column-count",
                    title: `${count} task${count === 1 ? "" : "s"} in this column` },
          count),
        h("button", {
          type: "button",
          className: "hermes-kanban-column-add",
          title: tx(t, "createTask", "Create task in this column"),
          onClick: function () { props.needBoardMeta(); setShowCreate(function (v) { return !v; }); },
        }, showCreate ? "×" : "+"),
      ),
      h("div", { className: "hermes-kanban-column-sub" },
        colHelp || ""),
      showCreate && !props.boardMeta ? h("div", { className: "text-xs px-2", role: "status" }, props.boardMetaNote) : null,
      showCreate && props.boardMeta ? h(InlineCreate, {
        columnName: props.column.name,
        allTasks: props.allTasks,
        linkTasksUrl: props.linkTasksUrl,
        defaultWorkspaceKind: props.boardMeta.default_workspace_kind || "scratch",
        defaultWorkspacePath: props.boardMeta.default_workdir || "",
        onSubmit: function (body) {
          props.onCreate(body).then(function () { setShowCreate(false); });
        },
        onCancel: function () { setShowCreate(false); },
      }) : null,
      h("div", { className: "hermes-kanban-column-body" },
        props.column.tasks.length === 0
          ? h("div", { className: "hermes-kanban-empty" }, tx(t, "noTasks", "— no tasks —"))
          : cards,
        count > loaded ? h("button", {
          type: "button",
          className: "hermes-kanban-show-more",
          onClick: props.onShowMore,
          title: tx(t, "showMoreHint", "Search finds older cards without loading them all."),
        }, tx(t, "showMore", "Show more ({n} of {total})", { n: loaded, total: count })) : null,
      ),
    );
  }

  // -------------------------------------------------------------------------
  // Card
  // -------------------------------------------------------------------------

  // Staleness tiers — amber after a grace window, red when clearly stuck.
  // Values below are seconds.
  const STALENESS = {
    ready:   { amber: 1 * 60 * 60,   red: 24 * 60 * 60 },
    running: { amber: 10 * 60,       red: 60 * 60 },
    blocked: { amber: 1 * 60 * 60,   red: 24 * 60 * 60 },
    todo:    { amber: 7 * 24 * 60 * 60, red: 30 * 24 * 60 * 60 },
  };

  function stalenessClass(task) {
    if (!task || !task.age) return "";
    const age = task.status === "running"
      ? task.age.started_age_seconds
      : task.age.created_age_seconds;
    const tier = STALENESS[task.status];
    if (!tier || age == null) return "";
    if (age >= tier.red)   return "hermes-kanban-card--stale-red";
    if (age >= tier.amber) return "hermes-kanban-card--stale-amber";
    return "";
  }

  // Cards within this distance of a column's visible part are drawn in full.
  const NEAR_PX = 400;
  // Cards at the top of a column that are on the page, in full, at its first paint: a screen of them.
  const FIRST_CARDS = 5;
  const COLUMN_PX = 292;  // a column's width and gap (style.css)
  const nearObservers = new WeakMap();  // column body -> {observer, calls: Map(card element -> fn)}

  // Calls ``fn`` once, when ``el`` comes near the visible part of its column.
  function whenNear(el, fn) {
    const body = el.closest(".hermes-kanban-column-body");
    let near = nearObservers.get(body);
    if (!near) {
      near = { calls: new Map() };
      near.observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (e) {
          if (e.isIntersecting && near.calls.has(e.target)) near.calls.get(e.target)();
        });
      }, { root: body, rootMargin: `${NEAR_PX}px 0px` });
      nearObservers.set(body, near);
    }
    near.calls.set(el, fn);
    near.observer.observe(el);
    return function () { near.calls.delete(el); near.observer.unobserve(el); };
  }

  // Every card is on the page as one focusable, draggable element with its id and
  // title, so tabbing, dragging, multi-select and the browser's own find reach
  // all of them. The other dozen elements of a card come when it nears the
  // screen, and stay.
  function TaskCard(props) {
    const { t: i18n } = useI18n();
    const t = props.task;
    const cardRef = useRef(null);
    const [drawn, setDrawn] = useState(props.first || typeof IntersectionObserver === "undefined");

    useEffect(function () {
      return drawn ? undefined : whenNear(cardRef.current, function () { setDrawn(true); });
    }, [drawn]);

    useEffect(function () {
      return attachTouchDrag(cardRef.current, t.id);
    }, [t.id]);

    const handleDragStart = function (e) {
      e.dataTransfer.setData(MIME_TASK, t.id);
      e.dataTransfer.effectAllowed = "move";
      const selectedCards = document.querySelectorAll(".hermes-kanban-card--selected");
      if (selectedCards.length > 1 && props.selected) {
        const ghost = document.createElement("div");
        ghost.className = "hermes-kanban-drag-ghost";
        ghost.textContent = selectedCards.length + " cards";
        document.body.appendChild(ghost);
        e.dataTransfer.setDragImage(ghost, 0, 0);
        requestAnimationFrame(function () {
          if (ghost.parentNode) document.body.removeChild(ghost);
        });
      }
    };
    const handleClick = function (e) {
      if (e.shiftKey) {
        e.preventDefault();
        e.stopPropagation();
        if (props.toggleRange) props.toggleRange(t.id);
        return;
      }
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        e.stopPropagation();
        props.toggleSelected(t.id, true);
        return;
      }
      props.onOpen(t.id);
    };
    const handleKeyDown = function (e) {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        props.onOpen(t.id);
      }
      if (e.key === "Escape") {
        if (props.toggleSelected) props.toggleSelected(t.id, false);
      }
    };
    const handleCheckedChange = function () {
      props.toggleSelected(t.id, true);
    };

    const progress = t.progress;
    const needsAssignee = t.status === "ready" && !t.assignee;

    return h("div", {
      ref: cardRef,
      "data-task-id": t.id,
      className: cn(
        "hermes-kanban-card",
        props.selected ? "hermes-kanban-card--selected" : "",
        props.failed ? "hermes-kanban-card--failed" : "",
        props.draggingSource ? "hermes-kanban-card--dragging-source" : "",
        stalenessClass(t),
        drawn ? "" : "hermes-kanban-card--undrawn",
      ),
      draggable: true,
      tabIndex: 0,
      role: "button",
      "aria-label": `${t.title || "untitled"} — ${t.id} — ${t.status}`,
      onDragStart: handleDragStart,
      onClick: handleClick,
      onKeyDown: handleKeyDown,
    },
      !drawn ? `${t.id}\n${t.title || tx(i18n, "untitled", "(untitled)")}` : h(Card, null,
        h(CardContent, { className: "hermes-kanban-card-content" },
          h("div", { className: "hermes-kanban-card-row" },
            h("label", {
              className: "hermes-kanban-card-check-wrap",
              title: tx(i18n, "selectForBulk", "Select for bulk actions"),
              onClick: function (e) { e.stopPropagation(); },
            },
              h(Checkbox, {
                className: "hermes-kanban-card-check",
                checked: props.selected,
                onCheckedChange: handleCheckedChange,
                onClick: function (e) { e.stopPropagation(); },
                "aria-label": `Select task ${t.id}`,
              }),
            ),
            h("span", { className: "hermes-kanban-card-id",
                        title: `Task id: ${t.id}. Use this id with kanban_show, /kanban show, or hermes kanban show.` }, t.id),
            t.warnings && t.warnings.count > 0
              ? h("span", {
                  className: cn(
                    "hermes-kanban-warning-badge",
                    "hermes-kanban-warning-badge--" + (t.warnings.highest_severity || "warning"),
                  ),
                  title: (
                    `${t.warnings.count} active diagnostic` +
                    (t.warnings.count === 1 ? "" : "s") +
                    ` (severity: ${t.warnings.highest_severity || "warning"}). ` +
                    `Click to open for details.`
                  ),
                }, t.warnings.highest_severity === "critical" ? "!!!" :
                   t.warnings.highest_severity === "error" ? "!!" : "⚠")
              : null,
            t.priority > 0
              ? h(Badge, { className: "hermes-kanban-priority",
                           title: `Priority ${t.priority}. Higher-priority tasks are claimed first by the dispatcher.` }, `P${t.priority}`)
              : null,
            t.tenant
              ? h(Badge, { variant: "outline", className: "hermes-kanban-tag",
                           title: `Tenant: ${t.tenant}. Free-form tag for grouping tasks (customer, project, team).` }, t.tenant)
              : null,
            progress
              ? h("span", {
                  className: cn(
                    "hermes-kanban-progress",
                    progress.done === progress.total ? "hermes-kanban-progress--full" : "",
                  ),
                  title: `${progress.done} of ${progress.total} child tasks done`,
                }, `${progress.done}/${progress.total}`)
              : null,
            needsAssignee
              ? h(Badge, {
                  variant: "outline",
                  className: "hermes-kanban-needs-assignee",
                  title: tx(i18n, "needsAssigneeHint", "Dependencies are satisfied, but the dispatcher skips this task until you assign a profile."),
                }, tx(i18n, "needsAssignee", "Needs assignee"))
              : null,
          ),
          h("div", { className: "hermes-kanban-card-title" },
            t.title || tx(i18n, "untitled", "(untitled)")),
          h("div", { className: "hermes-kanban-card-row hermes-kanban-card-meta" },
            t.assignee
              ? h("span", { className: "hermes-kanban-assignee",
                            title: `Assigned to Hermes profile @${t.assignee}` }, "@", t.assignee)
              : h("span", { className: "hermes-kanban-unassigned",
                            title: needsAssignee
                              ? tx(i18n, "needsAssigneeHint", "Dependencies are satisfied, but the dispatcher skips this task until you assign a profile.")
                              : "No profile assigned." },
                  tx(i18n, "unassigned", "unassigned")),
            t.home_channel
              ? h("span", { className: "hermes-kanban-home-channel",
                            title: `Home channel: ${t.home_channel}` }, t.home_channel)
              : null,
            t.comment_count > 0
              ? h("span", { className: "hermes-kanban-count",
                            title: `${t.comment_count} comment${t.comment_count === 1 ? "" : "s"} on this task` }, "💬 ", t.comment_count)
              : null,
            t.link_counts && (t.link_counts.parents + t.link_counts.children) > 0
              ? h("span", { className: "hermes-kanban-count",
                            title: `${t.link_counts.parents} parent${t.link_counts.parents === 1 ? "" : "s"}, ${t.link_counts.children} child${t.link_counts.children === 1 ? "" : "ren"}. Children stay blocked until their parent is done.` },
                  "↔ ", t.link_counts.parents + t.link_counts.children)
              : null,
            h("span", { className: "hermes-kanban-ago",
                        title: t.created_at ? `Created ${t.created_at}` : "" },
              timeAgo ? timeAgo(t.created_at) : ""),
          ),
        ),
      ),
    );
  }

  // -------------------------------------------------------------------------
  // Create-task dialog (modal, with parent selector)
  //
  // Launched from a column's [+] button. Was an inline form squeezed into
  // the ~280px column (8 fields, unlabeled, no room to breathe); now a
  // centered modal reusing the hermes-kanban-dialog chrome so the form is
  // resizable-window friendly and every field has a visible label.
  // -------------------------------------------------------------------------

  // Cards a dependency picker offers: the ones on the page (a search can bring in
  // an old done card), plus the unfiltered board while a filter hides cards.
  function useLinkTasks(props) {
    const shown = props.allTasks || [];
    const url = props.linkTasksUrl;
    const [extra, setExtra] = useState({ url: null, tasks: [] });
    useEffect(function () {
      if (!url) return undefined;
      let live = true;
      SDK.fetchJSON(url).then(function (data) {
        if (live) setExtra({ url: url, tasks: data.columns.reduce(function (acc, c) { return acc.concat(c.tasks); }, []) });
      }).catch(function () { /* the cards on the page are still offered */ });
      return function () { live = false; };
    }, [url]);
    if (!url || extra.url !== url) return shown;
    const ids = new Set(shown.map(function (tk) { return tk.id; }));
    return shown.concat(extra.tasks.filter(function (tk) { return !ids.has(tk.id); }));
  }

  function InlineCreate(props) {
    const { t } = useI18n();
    const linkTasks = useLinkTasks(props);
    const [title, setTitle] = useState("");
    const [assignee, setAssignee] = useState("");
    const [priority, setPriority] = useState(0);
    const [parent, setParent] = useState("");
    const [skills, setSkills] = useState("");
    // A board with a configured workdir defaults to a persistent workspace:
    // worktree for git repositories, dir for ordinary directories. Boards
    // without one keep scratch for disposable research and ops tasks.
    const defaultWorkspaceKind = props.defaultWorkspaceKind || "scratch";
    const defaultWorkspacePath = props.defaultWorkspacePath || "";
    const [workspaceKind, setWorkspaceKind] = useState(defaultWorkspaceKind);
    const [workspacePath, setWorkspacePath] = useState(defaultWorkspacePath);
    // Goal-mode: when on, the dispatched worker runs the Ralph-style /goal
    // loop — a judge re-checks the card after each turn and the worker keeps
    // going in the same session until done, or the turn budget runs out
    // (which blocks the card for review). goalMaxTurns is optional; blank
    // = backend default.
    const [goalMode, setGoalMode] = useState(false);
    const [goalMaxTurns, setGoalMaxTurns] = useState("");

    const submit = function () {
      const trimmed = title.trim();
      if (!trimmed) return;
      const body = {
        title: trimmed,
        assignee: assignee.trim() || null,
        priority: Number(priority) || 0,
        triage: props.columnName === "triage",
      };
      if (parent) body.parents = [parent];
      // Parse comma-separated skills into a clean list. Blank = no
      // extras (omit key so backend leaves it null). The dispatcher
      // always auto-loads kanban-worker; these are extras on top.
      const skillList = skills
        .split(",")
        .map(function (s) { return s.trim(); })
        .filter(function (s) { return s.length > 0; });
      if (skillList.length > 0) body.skills = skillList;
      // Only send workspace_kind when it's non-default. Keeps the request
      // shape small and interoperable with older dispatcher versions.
      if (workspaceKind && workspaceKind !== "scratch") {
        body.workspace_kind = workspaceKind;
      }
      const wpTrim = workspacePath.trim();
      if (wpTrim) body.workspace_path = wpTrim;
      // Goal-mode toggle. Only send the keys when enabled so the request
      // shape stays small and old dispatchers ignore it cleanly.
      if (goalMode) {
        body.goal_mode = true;
        const gmt = parseInt(goalMaxTurns, 10);
        if (Number.isFinite(gmt) && gmt > 0) body.goal_max_turns = gmt;
      }
      props.onSubmit(body);
      setTitle(""); setAssignee(""); setPriority(0); setParent(""); setSkills("");
      setWorkspaceKind(defaultWorkspaceKind); setWorkspacePath(defaultWorkspacePath);
      setGoalMode(false); setGoalMaxTurns("");
    };

    const showPathInput = workspaceKind !== "scratch";
    const pathPlaceholder = workspaceKind === "dir"
      ? tx(t, "workspacePathDir", "workspace path (required without a board workdir)")
      : tx(t, "workspacePathOptional",
          "repository path (optional when the board has a workdir)");

    const fieldLabel = function (text, hint) {
      return h(Label, { className: "text-xs" }, text,
        hint ? h("span", { className: "text-muted-foreground" }, " ", hint) : null);
    };

    return h("div", {
      className: "hermes-kanban-dialog-backdrop",
      onClick: function (e) { if (e.target === e.currentTarget) props.onCancel(); },
      onKeyDown: function (e) { if (e.key === "Escape") props.onCancel(); },
    },
      h("form", {
        className: "hermes-kanban-dialog hermes-kanban-create-dialog",
        onSubmit: function (e) { e.preventDefault(); submit(); },
      },
        h("div", { className: "hermes-kanban-dialog-title" },
          tx(t, "newTaskTitle", "New task — {column}",
            { column: getColumnLabel(t, props.columnName) || props.columnName })),
        h("div", { className: "flex flex-col gap-3" },
          h("div", { className: "flex flex-col gap-1" },
            fieldLabel(tx(t, "taskTitleLabel", "Title")),
            h("textarea", {
              value: title,
              onChange: function (e) { setTitle(e.target.value); },
              onKeyDown: function (e) {
                if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); submit(); }
              },
              placeholder: props.columnName === "triage"
                ? tx(t, "triagePlaceholder", "Rough idea — AI will spec it…")
                : tx(t, "taskTitlePlaceholder", "New task title…"),
              autoFocus: true,
              className: "text-sm min-h-[3rem] max-h-48 resize-y w-full border border-input bg-transparent px-2 py-1 rounded-md focus:outline-none focus:ring-2 focus:ring-ring",
              rows: 3,
            }),
          ),
          h("div", { className: "flex gap-2" },
            h("div", { className: "flex flex-col gap-1 flex-1" },
              fieldLabel(props.columnName === "triage"
                ? tx(t, "specifier", "specifier")
                : tx(t, "assigneeLabel", "Assignee"),
                tx(t, "assigneeLabelHint", "(blank = dispatcher picks)")),
              h(Input, {
                value: assignee,
                onChange: function (e) { setAssignee(e.target.value); },
                placeholder: props.columnName === "triage"
                  ? tx(t, "specifier", "specifier")
                  : tx(t, "assigneePlaceholder", "assignee"),
                className: "h-8 text-sm",
                title: props.columnName === "triage"
                  ? "Hermes profile that will spec this task (default: the dispatcher's configured specifier). Leave blank to let the dispatcher pick."
                  : "Hermes profile to assign. Leave blank and the dispatcher will pick from available profiles when the task is Ready.",
                style: { textTransform: "none" },
                autoCapitalize: "none",
                autoCorrect: "off",
                spellCheck: false,
              }),
            ),
            h("div", { className: "flex flex-col gap-1 w-20" },
              fieldLabel(tx(t, "priority", "Priority")),
              h(Input, {
                type: "number",
                value: priority,
                onChange: function (e) { setPriority(e.target.value); },
                placeholder: "pri",
                className: "h-8 text-sm",
                title: "Priority. Higher-priority tasks are claimed first by the dispatcher. 0 = default.",
              }),
            ),
          ),
          h("div", { className: "flex flex-col gap-1" },
            fieldLabel(tx(t, "skillsLabel", "Skills"),
              tx(t, "skillsLabelHint", "(optional, comma-separated)")),
            h(Input, {
              value: skills,
              onChange: function (e) { setSkills(e.target.value); },
              placeholder: tx(t, "skillsPlaceholder",
                "skills (optional, comma-separated): translation, github-code-review"),
              title: "Force-load these skills into the worker (in addition to the built-in kanban-worker).",
              className: "h-8 text-sm",
            }),
          ),
          h("div", { className: "flex flex-col gap-1" },
            fieldLabel(tx(t, "workspace", "Workspace")),
            h("div", { className: "flex gap-2" },
              h(Select, Object.assign({
                value: workspaceKind,
                title: "Choose whether task files are temporary or preserved after completion.",
                className: "h-8 text-sm flex-1",
              }, selectChangeHandler(setWorkspaceKind)),
                h(SelectOption, { value: "scratch" },
                  tx(t, "workspaceScratch", "Temporary — deleted on completion")),
                h(SelectOption, { value: "worktree" },
                  tx(t, "workspaceWorktree", "Git worktree — preserved")),
                h(SelectOption, { value: "dir" },
                  tx(t, "workspaceDir", "Directory — preserved")),
              ),
              showPathInput ? h(Input, {
                value: workspacePath,
                onChange: function (e) { setWorkspacePath(e.target.value); },
                placeholder: pathPlaceholder,
                className: "h-8 text-sm flex-1",
              }) : null,
            ),
            workspaceKind === "scratch" ? h("div", {
              className: "text-xs text-destructive",
              role: "alert",
            }, tx(t, "workspaceScratchWarning",
              "This workspace and any files left in it are deleted when the task completes.")) : null,
          ),
          h("div", { className: "flex flex-col gap-1" },
            fieldLabel(tx(t, "parentLabel", "Parent task"),
              tx(t, "parentLabelHint", "(child stays blocked until the parent is done)")),
            h(Select, Object.assign({
              value: parent,
              className: "h-8 text-sm",
              title: "Optional parent task. A child stays blocked in its current column until the parent is marked done.",
            }, selectChangeHandler(setParent)),
              h(SelectOption, { value: "" }, tx(t, "noParent", "— no parent —")),
              linkTasks.map(function (task) {
                return h(SelectOption, { key: task.id, value: task.id },
                  `${task.id} — ${(task.title || "").slice(0, 50)}`);
              }),
            ),
          ),
          h("div", { className: "flex gap-2 items-center" },
            h("label", {
              className: "flex items-center gap-1.5 text-xs cursor-pointer select-none",
              title: "Goal mode: the worker keeps going in the same session until a judge agrees the card is done (or the turn budget runs out, which blocks it for review). Best for open-ended cards one shot rarely finishes.",
            },
              h("input", {
                type: "checkbox",
                checked: goalMode,
                onChange: function (e) { setGoalMode(!!e.target.checked); },
                className: "h-3.5 w-3.5 accent-current",
              }),
              tx(t, "goalMode", "goal mode"),
            ),
            goalMode ? h(Input, {
              type: "number",
              value: goalMaxTurns,
              onChange: function (e) { setGoalMaxTurns(e.target.value); },
              placeholder: tx(t, "goalMaxTurns", "max turns (default 20)"),
              className: "h-8 text-sm w-44",
              title: "Turn budget for the goal loop. Blank = backend default (20).",
              min: 1,
            }) : null,
          ),
        ),
        h("div", { className: "hermes-kanban-dialog-actions" },
          h(Button, {
            type: "button",
            onClick: props.onCancel,
            size: "sm",
          }, tx(t, "cancel", "Cancel")),
          h(Button, {
            type: "submit",
            size: "sm",
            disabled: !title.trim(),
          }, tx(t, "create", "Create")),
        ),
      ),
    );
  }

  // -------------------------------------------------------------------------
  // Task drawer
  // -------------------------------------------------------------------------

  function TaskDrawer(props) {
    const { t } = useI18n();
    const [data, setData] = useState(null);
    const [loading, setLoading] = useState(true);
    const [err, setErr] = useState(null);
    // Surface PATCH failures (e.g. 409 "parent not done") right next to
    // the drawer's action row — without it, the drawer's only error
    // surface (``err``) is hidden behind the loaded ``data`` and the
    // Ready/Block/Complete buttons feel like no-ops.  See #26744.
    // Scoped to its board and card like ``lastSave``. A reload keeps it (any event on the card
    // reloads the drawer); the next save, the × or another card takes it away.
    const [patchErr, setPatchErr] = useState(null);
    const saveSeq = useRef(0);  // the newest save: an older one's refusal says nothing about it
    const answeredSeq = useRef(0);  // the newest save whose answer the card shows
    // Receipt of the drawer's last write on a Linear board (pending / conflict), scoped to the
    // board and card it wrote (linearReceiptFor drops it once the drawer shows another card).
    const [lastSave, setLastSave] = useState(null);
    const [newComment, setNewComment] = useState("");
    const [uploadBusy, setUploadBusy] = useState(false);
    const [uploadErr, setUploadErr] = useState(null);
    const [editing, setEditing] = useState(false);
    // Home-channel notification toggles. homeChannels is the list of platforms
    // the user has a /sethome on; each entry has a `subscribed` bool telling
    // us whether this task is currently subscribed via that platform's home.
    const [homeChannels, setHomeChannels] = useState([]);
    const [homeBusy, setHomeBusy] = useState({});
    const boardSlug = props.boardSlug;

    const load = useCallback(function () {
      return SDK.fetchJSON(withBoard(`${API}/tasks/${encodeURIComponent(props.taskId)}`, boardSlug))
        .then(function (d) { setData(d); setErr(null); })
        .catch(function (e) { setErr(String(e.message || e)); })
        .finally(function () { setLoading(false); });
    }, [props.taskId, boardSlug]);

    const loadHomeChannels = useCallback(function () {
      const qs = new URLSearchParams({ task_id: props.taskId });
      const url = withBoard(`${API}/home-channels?${qs}`, boardSlug);
      return SDK.fetchJSON(url)
        .then(function (d) { setHomeChannels(d.home_channels || []); })
        .catch(function () { /* silent — endpoint optional on older gateways */ });
    }, [props.taskId, boardSlug]);

    // Reload when the WS stream reports new events for this task id
    // (completion, block, crash, etc. — anything that'd make the drawer
    // show stale data if we only loaded on mount).
    useEffect(function () { load(); }, [load, props.eventTick]);
    useEffect(function () { loadHomeChannels(); }, [loadHomeChannels]);
    // Escape and a click beside the panel: not while an editor is open or a comment is half written,
    // wherever the focus is, as closing throws the text away. The × closes anyway.
    const closeUnlessEditing = useCallback(function () {
      if (!document.querySelector(".hermes-kanban-drawer [data-kanban-editing]")) props.onClose();
    }, [props.onClose]);
    useEffect(function () {
      // Not when an editor took the key (it is off the page by now), nor on the repeats of a held key.
      function onKey(e) {
        if (e.key === "Escape" && !e.defaultPrevented && !e.repeat) closeUnlessEditing();
      }
      window.addEventListener("keydown", onKey);
      return function () { window.removeEventListener("keydown", onKey); };
    }, [closeUnlessEditing]);

    const handleComment = function () {
      const body = newComment.trim();
      if (!body) return;
      SDK.fetchJSON(withBoard(`${API}/tasks/${encodeURIComponent(props.taskId)}/comments`, boardSlug), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ body }),
      }).then(function (res) {
        setLastSave(linearSaveReceipt(boardSlug, props.taskId, res));
        setNewComment("");
        load();
        props.onRefresh();
      }).catch(function (e) { setErr(String(e.message || e)); });
    };

    // File upload uses raw fetch (not SDK.fetchJSON, which JSON-encodes)
    // so the browser sets the multipart boundary. Auth rides the session
    // cookie + bearer token, matching the rest of the dashboard.
    const handleUpload = function (fileList) {
      const files = Array.prototype.slice.call(fileList || []);
      if (!files.length) return;
      setUploadBusy(true);
      setUploadErr(null);
      const url = withBoard(`${API}/tasks/${encodeURIComponent(props.taskId)}/attachments`, boardSlug);
      // Upload sequentially so a partial failure leaves a clear state.
      let chain = Promise.resolve();
      files.forEach(function (f) {
        chain = chain.then(function () {
          const fd = new FormData();
          fd.append("file", f, f.name);
          // SDK.authedFetch handles auth in BOTH modes (loopback token header /
          // gated cookie) and applies the dashboard base-path prefix. The old
          // hand-rolled Authorization:Bearer + credentials:'same-origin' sent
          // an empty token and 401'd in gated mode.
          return SDK.authedFetch(url, { method: "POST", body: fd })
            .then(function (resp) {
              if (!resp.ok) {
                return resp.text().then(function (txt) {
                  throw new Error(parseApiErrorMessage(new Error(resp.status + ": " + txt)));
                });
              }
            });
        });
      });
      chain.then(function () {
        load();
        props.onRefresh();
      }).catch(function (e) {
        setUploadErr(String(e.message || e));
      }).finally(function () {
        setUploadBusy(false);
      });
    };

    const handleDeleteAttachment = function (attachmentId) {
      return SDK.fetchJSON(withBoard(`${API}/attachments/${attachmentId}`, boardSlug), { method: "DELETE" })
        .then(function () { load(); props.onRefresh(); })
        .catch(function (e) { setUploadErr(String(e.message || e)); });
    };

    // doPatch is invoked by the side-drawer's StatusActions (block / unblock
    // / complete / archive), PriorityEditor, AssigneeEditor, etc. Two
    // requirements differ from the column-card drag path:
    //
    // 1. Confirmation: this happens via the in-app dialog flow exposed
    //    on `props` by the parent (KanbanPage passes a `requestDialog`
    //    function down). Falls back to a native window.confirm if the
    //    parent didn't wire one up.
    //
    // 2. Completion summary for status=done: until ConfirmDialog grows a
    //    `disabled` prop upstream (see #50547 followups), we keep the
    //    prompt + alert as a documented carve-out for this single call
    //    site. The prompt body, validation copy, and requirement are
    //    unchanged from the pre-migration implementation.
    //
    // The card can move behind either question, so after the last one the page
    // checks it against the status this drawer showed when the button was pressed.
    //
    // Resolves to true when the save worked, and to false when it was refused or not
    // sent. It does not reject. An editor closes only on true.
    const doPatch = function (patch, opts) {
      if (opts && opts.confirm && props.requestDialog) {
        return props.requestDialog({
          kind: "confirm",
          title: opts.confirmTitle || tx(t, "confirmTitle", "Confirm change"),
          description: opts.confirm,
          confirmLabel: opts.confirmLabel || tx(t, "common.confirm", "Confirm"),
          destructive: !!opts.destructive,
        }).then(function (r) {
          if (!r.confirmed) return false;
          return applyPatch(patch);
        });
      }
      if (opts && opts.confirm && !window.confirm(opts.confirm)) {
        return Promise.resolve(false);
      }
      return applyPatch(patch);

      function applyPatch(patch) {
        const finalPatch = withCompletionSummary(patch);
        if (!finalPatch) return Promise.resolve(false);
        if (!(opts && opts.confirm) && finalPatch === patch) return send(finalPatch);
        return new Promise(function (resolve) {
          props.whenCurrent([props.taskId], { [props.taskId]: data.task.status },
            function () { resolve(send(finalPatch)); }, true);
        });
      }

      function send(finalPatch) {
        const seq = ++saveSeq.current;
        setPatchErr(null);
        return SDK.fetchJSON(withBoard(`${API}/tasks/${encodeURIComponent(props.taskId)}`, boardSlug), {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(finalPatch),
        }).then(function (res) {
          setLastSave(linearSaveReceipt(boardSlug, props.taskId, res));
          // The card shows what was saved even when the reload fails: the next edit starts from it.
          // This answer has no run summary (the server sends null), so the card keeps the one it has.
          if (res && res.task && seq > answeredSeq.current) {
            answeredSeq.current = seq;
            setData(function (d) {
              return d && Object.assign({}, d, { task: Object.assign({}, d.task, res.task, { latest_summary: d.task.latest_summary }) });
            });
          }
          load();
          props.onRefresh();
          return true;
        })
          .catch(function (e) {
            if (seq === saveSeq.current) {
              setLastSave(null);
              setPatchErr({ board: boardSlug || null, task: props.taskId, text: parseApiErrorMessage(e) });
            }
            return false;
          });
      }
    };

    // Local completion-summary prompt used only by doPatch above.
    // Documented carve-out — see the doPatch comment.
    function withCompletionSummary(patch) {
      if (!patch || patch.status !== "done") return patch;
      const value = window.prompt(
        tx(t, "completionSummary",
          "Completion summary for this task. This is stored as the task result."),
        "",
      );
      if (value === null) return null;
      const summary = value.trim();
      if (!summary) {
        window.alert(tx(t, "completionSummaryRequired",
          "Completion summary is required before marking a task done."));
        return null;
      }
      return Object.assign({}, patch, { result: summary, summary: summary });
    }

    // Triage specifier — calls the auxiliary LLM to flesh out a rough
    // idea in the Triage column into a concrete spec (title + body with
    // goal, approach, acceptance criteria) and promotes it to todo.
    // Not a PATCH: runs through a dedicated POST endpoint because the
    // LLM call can take tens of seconds, and its outcome is richer than
    // a status flip (may update title AND body AND emit an audit
    // comment — or fail with a human-readable reason that the UI
    // surfaces inline without treating it as an HTTP error).
    const doSpecify = function () {
      return SDK.fetchJSON(
        withBoard(`${API}/tasks/${encodeURIComponent(props.taskId)}/specify`, boardSlug),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        }
      ).then(function (res) {
        load();
        props.onRefresh();
        return res;
      });
    };

    // POST /tasks/:id/decompose — fan a triage task out into a graph
    // of child tasks routed to specialist profiles by description.
    // Refreshes both the drawer (so the user sees the root flip to
    // todo) and the board (so the new children appear in the columns).
    const doDecompose = function () {
      return SDK.fetchJSON(
        withBoard(`${API}/tasks/${encodeURIComponent(props.taskId)}/decompose`, boardSlug),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        }
      ).then(function (res) {
        load();
        props.onRefresh();
        return res;
      });
    };

    const addLink = function (parentId) {
      return SDK.fetchJSON(withBoard(`${API}/links`, boardSlug), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ parent_id: parentId, child_id: props.taskId }),
      }).then(function () { load(); props.onRefresh(); })
        .catch(function (e) { setErr(String(e.message || e)); });
    };
    const removeLink = function (parentId) {
      const qs = new URLSearchParams({ parent_id: parentId, child_id: props.taskId });
      return SDK.fetchJSON(withBoard(`${API}/links?${qs}`, boardSlug), { method: "DELETE" })
        .then(function () { load(); props.onRefresh(); })
        .catch(function (e) { setErr(String(e.message || e)); });
    };
    const addChild = function (childId) {
      return SDK.fetchJSON(withBoard(`${API}/links`, boardSlug), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ parent_id: props.taskId, child_id: childId }),
      }).then(function () { load(); props.onRefresh(); })
        .catch(function (e) { setErr(String(e.message || e)); });
    };
    const removeChild = function (childId) {
      const qs = new URLSearchParams({ parent_id: props.taskId, child_id: childId });
      return SDK.fetchJSON(withBoard(`${API}/links?${qs}`, boardSlug), { method: "DELETE" })
        .then(function () { load(); props.onRefresh(); })
        .catch(function (e) { setErr(String(e.message || e)); });
    };

    const toggleHomeSubscription = function (platform, currentlySubscribed) {
      // Optimistic flip + busy flag to keep double-clicks idempotent.
      setHomeBusy(function (b) { return Object.assign({}, b, { [platform]: true }); });
      setHomeChannels(function (list) {
        return list.map(function (h) {
          return h.platform === platform
            ? Object.assign({}, h, { subscribed: !currentlySubscribed })
            : h;
        });
      });
      const method = currentlySubscribed ? "DELETE" : "POST";
      const url = withBoard(
        `${API}/tasks/${encodeURIComponent(props.taskId)}/home-subscribe/${encodeURIComponent(platform)}`,
        boardSlug,
      );
      return SDK.fetchJSON(url, { method: method })
        .then(function () { return loadHomeChannels(); })
        .catch(function (e) {
          // Revert optimistic flip on failure.
          setHomeChannels(function (list) {
            return list.map(function (h) {
              return h.platform === platform
                ? Object.assign({}, h, { subscribed: currentlySubscribed })
                : h;
            });
          });
          setErr(String(e.message || e));
        })
        .finally(function () {
          setHomeBusy(function (b) {
            const next = Object.assign({}, b);
            delete next[platform];
            return next;
          });
        });
    };

    const refused = linearReceiptFor(patchErr, { board: boardSlug || null, task: props.taskId });
    const patchErrNote = refused ? h("div", { className: "text-xs text-destructive px-2 flex items-center gap-2", role: "alert", "data-kanban-refused": "" },
      h("span", null, refused.text),
      h("button", {
        type: "button", className: "underline", "aria-label": tx(t, "dismiss", "Dismiss"),
        onClick: function () { setPatchErr(null); },
      }, "×")) : null;

    return h("div", { className: "hermes-kanban-drawer-shade", onClick: closeUnlessEditing },
      h("div", {
        className: "hermes-kanban-drawer",
        onClick: function (e) { e.stopPropagation(); },
      },
        h("div", { className: "hermes-kanban-drawer-head" },
          h("span", { className: "text-xs text-muted-foreground" }, props.taskId),
          h("button", {
            type: "button",
            onClick: props.onClose,
            className: "hermes-kanban-drawer-close",
            title: tx(t, "close", "Close (Esc)"),
          }, "×"),
        ),
        props.notDoneNote,
        loading ? h("div", { className: "p-4 text-sm text-muted-foreground" },
          tx(t, "loadingDetail", "Loading…")) :
        err ? h("div", { className: "p-4 text-sm text-destructive" }, err) : null,
        // Stays when a reload fails: taking it away would take an open editor's text with it.
        data ? h(TaskDetail, {
          data, editing, setEditing,
          linearSave: linearReceiptFor(lastSave, { board: boardSlug || null, task: props.taskId }),
          renderMarkdown: props.renderMarkdown,
          allTasks: props.allTasks,
          linkTasksUrl: props.linkTasksUrl,
          assignees: props.assignees || [],
          boardSlug: boardSlug,
          onPatch: doPatch,
          patchErrNote: patchErrNote,
          onSpecify: doSpecify,
          onDecompose: doDecompose,
          onAddParent: addLink,
          onRemoveParent: removeLink,
          onAddChild: addChild,
          onRemoveChild: removeChild,
          homeChannels: homeChannels,
          homeBusy: homeBusy,
          onToggleHomeSub: toggleHomeSubscription,
          onRefresh: props.onRefresh,
          onUpload: handleUpload,
          onDeleteAttachment: handleDeleteAttachment,
          uploadBusy: uploadBusy,
          uploadErr: uploadErr,
          onOpenTask: function (taskId) {
            props.onClose();
            if (props.onOpenTask) props.onOpenTask(taskId);
          },
                    requestDialog: props.requestDialog,
        }) : null,
        data ? h("div", { className: "hermes-kanban-drawer-comment-foot" },
          h("div", {
            className: "hermes-kanban-comment-hint text-xs text-muted-foreground",
            title: tx(t, "commentHintTitle",
              "Comments are the channel for talking to a task's worker. They land on the thread immediately — no need to block the task first. A running worker picks the thread up on its next kanban_show() or respawn; blocking is only for when you want the worker to STOP and wait for your input."),
          },
            "ⓘ ",
            tx(t, "commentHint",
              "Comments reach the worker on its next run or kanban_show() — no need to block the task first."),
          ),
          h("div", { className: "hermes-kanban-drawer-comment-row", "data-kanban-editing": newComment ? "" : undefined },
            h(Input, {
              value: newComment,
              onChange: function (e) { setNewComment(e.target.value); },
              onKeyDown: function (e) {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault(); handleComment();
                }
              },
              placeholder: tx(t, "addComment", "Add a comment… (Enter to submit)"),
              className: "h-8 text-sm flex-1",
            }),
            h(Button, {
              onClick: handleComment,
              size: "sm",
            }, tx(t, "comment", "Comment")),
          ),
        ) : null,
      ),
    );
  }

  function _fmtBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / (1024 * 1024)).toFixed(1) + " MB";
  }

  // Attachments section in the task drawer (#35338). Upload button +
  // list with download links and a delete (×) per row. The download
  // link hits GET /attachments/:id which streams the file; the worker
  // context surfaces the same files' absolute paths so a kanban worker
  // can read them with the file/terminal tools.
  function AttachmentsSection(props) {
    const i18n = props.i18n;
    const atts = props.attachments || [];
    const fileRef = useRef(null);
    const [dlErr, setDlErr] = useState(null);
    // Download via authenticated fetch → blob → synthetic anchor click.
    // A plain <a href> can't carry the auth the dashboard middleware requires,
    // so fetch authenticated and hand the browser a blob URL instead.
    function downloadAttachment(a) {
      // SDK.authedFetch handles auth in BOTH modes (loopback token header /
      // gated cookie) and applies the dashboard base-path prefix. The old
      // hand-rolled Authorization:Bearer + credentials:'same-origin' sent an
      // empty token and 401'd in gated mode.
      const url = withBoard(`${API}/attachments/${a.id}`, props.boardSlug);
      setDlErr(null);
      SDK.authedFetch(url)
        .then(function (resp) {
          if (!resp.ok) {
            return resp.text().then(function (txt) {
              throw new Error(parseApiErrorMessage(new Error(resp.status + ": " + txt)));
            });
          }
          return resp.blob();
        })
        .then(function (blob) {
          const objUrl = URL.createObjectURL(blob);
          const link = document.createElement("a");
          link.href = objUrl;
          link.download = a.filename || "attachment";
          document.body.appendChild(link);
          link.click();
          document.body.removeChild(link);
          setTimeout(function () { URL.revokeObjectURL(objUrl); }, 10000);
        })
        .catch(function (e) { setDlErr(String(e.message || e)); });
    }
    return h("div", { className: "hermes-kanban-section" },
      h("div", { className: "hermes-kanban-section-head" },
        `${tx(i18n, "attachments", "Attachments")} (${atts.length})`),
      h("input", {
        ref: fileRef,
        type: "file",
        multiple: true,
        style: { display: "none" },
        onChange: function (e) {
          if (props.onUpload) props.onUpload(e.target.files);
          // Reset so selecting the same file again re-triggers onChange.
          try { e.target.value = ""; } catch (_e) { /* ignore */ }
        },
      }),
      h("div", { className: "flex items-center gap-2 mb-2" },
        h(Button, {
          size: "sm",
          variant: "outline",
          disabled: !!props.uploadBusy,
          onClick: function () { if (fileRef.current) fileRef.current.click(); },
        }, props.uploadBusy
            ? tx(i18n, "uploading", "Uploading…")
            : tx(i18n, "uploadFile", "Upload file")),
      ),
      (props.uploadErr || dlErr)
        ? h("div", { className: "text-xs text-destructive mb-2" }, props.uploadErr || dlErr)
        : null,
      atts.length === 0
        ? h("div", { className: "text-xs text-muted-foreground" },
            tx(i18n, "noAttachments", "— no attachments —"))
        : atts.map(function (a) {
            return h("div", {
              key: a.id,
              className: "flex items-center justify-between gap-2 py-1 text-sm",
            },
              h("button", {
                type: "button",
                className: "hermes-kanban-attachment-link truncate",
                title: a.filename,
                onClick: function () { downloadAttachment(a); },
              }, a.filename),
              h("span", { className: "text-xs text-muted-foreground whitespace-nowrap" },
                _fmtBytes(a.size)),
              h("button", {
                type: "button",
                className: "hermes-kanban-drawer-close",
                title: tx(i18n, "removeAttachment", "Remove attachment"),
                onClick: function () {
                  if (props.requestDialog) {
                    props.requestDialog({
                      kind: "confirm",
                      title: tx(i18n, "removeAttachment", "Remove attachment"),
                      description: tx(i18n, "confirmRemoveAttachment",
                        "Remove this attachment?"),
                      confirmLabel: tx(i18n, "common.delete", "Delete"),
                      destructive: true,
                    }).then(function (r) {
                      if (r.confirmed && props.onDelete) props.onDelete(a.id);
                    }).catch(function () { /* cancelled */ });
                  } else if (window.confirm(tx(i18n, "confirmRemoveAttachment",
                      "Remove this attachment?"))) {
                    if (props.onDelete) props.onDelete(a.id);
                  }
                },
              }, "×"),
            );
          }),
    );
  }

  function TaskDetail(props) {
    const { t: i18n } = useI18n();
    const t = props.data.task;
    const comments = props.data.comments || [];
    const events = props.data.events || [];
    const attachments = props.data.attachments || [];
    const links = props.data.links || { parents: [], children: [] };
    const childResults = props.data.child_results || [];

    return h("div", { className: "hermes-kanban-drawer-body" },
      h("div", { className: "hermes-kanban-drawer-title" },
        h("span", { className: cn("hermes-kanban-dot", COLUMN_DOT[t.status]) }),
        props.editing
          ? h(TitleEditor, {
              initial: t.title || "",
              onSave: function (newTitle) {
                return props.onPatch({ title: newTitle });
              },
              onClose: function () { props.setEditing(false); },
            })
          : h("span", {
              className: "hermes-kanban-drawer-title-text",
              title: tx(i18n, "clickToEdit", "Click to edit"),
              onClick: function () { props.setEditing(true); },
            }, t.title || tx(i18n, "untitled", "(untitled)")),
      ),
      h("div", { className: "hermes-kanban-drawer-meta" },
        h(MetaRow, { label: tx(i18n, "status", "Status"), value: t.status }),
        h(AssigneeEditor, { task: t, onPatch: props.onPatch }),
        h(PriorityEditor, { task: t, onPatch: props.onPatch }),
        h(ModelEditor, { task: t, onPatch: props.onPatch }),
        t.tenant ? h(MetaRow, { label: tx(i18n, "tenant", "Tenant"), value: t.tenant }) : null,
        h(MetaRow, {
          label: tx(i18n, "workspace", "Workspace"),
          value: `${t.workspace_kind}${t.workspace_path ? ": " + t.workspace_path : ""}`,
        }),
        (t.skills && t.skills.length > 0) ? h(MetaRow, {
          label: tx(i18n, "skills", "Skills"),
          value: t.skills.join(", "),
        }) : null,
        t.goal_mode ? h(MetaRow, {
          label: tx(i18n, "goalMode", "Goal mode"),
          value: t.goal_max_turns
            ? `on (max ${t.goal_max_turns} turns)`
            : "on",
        }) : null,
        t.created_by ? h(MetaRow, { label: tx(i18n, "createdBy", "Created by"), value: t.created_by }) : null,
        // Linear (t_a57ce071): two rows. "Linear" is the card's state read from the board file on
        // every load; "Last save" is this drawer's last write receipt for this card, until the next
        // write. A held conflict in the receipt is never replaced by the state row. Absent on a
        // board not enrolled for Linear.
        ...linearDrawerRows(i18n, t.linear, props.linearSave).map(function (row) {
          return h("div", {
            key: "linear-" + row.kind,
            className: "hermes-kanban-linear-" + row.kind + " hermes-kanban-meta-row hermes-kanban-linear-" +
              row.kind + "--" + row.status,
            "data-kanban-linear": row.kind,
          },
            h("span", { className: "hermes-kanban-meta-label" }, row.kind === "save"
              ? tx(i18n, "linearLastSave", "Last save") : tx(i18n, "linear", "Linear")),
            h("span", { className: "hermes-kanban-meta-value" }, row.text),
          );
        }),
      ),
      h(StatusActions, {
        task: t,
        onPatch: props.onPatch,
        onSpecify: props.onSpecify,
        onDecompose: props.onDecompose,
      }),
      props.patchErrNote,
      h(DiagnosticsSection, {
        task: t,
        boardSlug: props.boardSlug,
        assignees: props.assignees,
        diagnostics: t.diagnostics || [],
        onRefresh: props.onRefresh,
      }),
      h(HomeSubsSection, {
        homeChannels: props.homeChannels || [],
        homeBusy: props.homeBusy || {},
        onToggle: props.onToggleHomeSub,
      }),
      h(BodyEditor, {
        task: t,
        renderMarkdown: props.renderMarkdown,
        onPatch: props.onPatch,
      }),
      h(DependencyEditor, {
        task: t,
        links, allTasks: props.allTasks, linkTasksUrl: props.linkTasksUrl,
        onAddParent: props.onAddParent,
        onRemoveParent: props.onRemoveParent,
        onAddChild: props.onAddChild,
        onRemoveChild: props.onRemoveChild,
      }),
      (function () {
        var finalResult = t.result || t.latest_summary || null;
        var isDone = t.status === "done";
        var isParent = links.children.length > 0;
        if (finalResult) {
          var label = t.result
            ? tx(i18n, "result", "Result")
            : tx(i18n, "finalResult", "Final Result (run summary)");
          return h("div", { className: "hermes-kanban-section" },
            h("div", { className: "hermes-kanban-section-head" }, label),
            h(MarkdownBlock, { source: finalResult, enabled: props.renderMarkdown }),
          );
        }
        if (isDone && isParent) {
          return h("div", { className: "hermes-kanban-section" },
            h("div", { className: "hermes-kanban-section-head" }, tx(i18n, "result", "Result")),
            h("div", { className: "hermes-kanban-done-no-result hermes-kanban-done-parent-note" },
              tx(i18n, "doneParentNote",
                "This card is an orchestrator / parent task. Review the child results section for the substantive work."),
            ),
          );
        }
        if (isDone) {
          return h("div", { className: "hermes-kanban-section" },
            h("div", { className: "hermes-kanban-section-head" }, tx(i18n, "result", "Result")),
            h("div", { className: "hermes-kanban-done-no-result" },
              tx(i18n, "doneNoResult",
                "No final result was recorded. Check Run History, Logs, or Child Tasks for the worker output."),
            ),
          );
        }
        return null;
      })(),
      childResults.length > 0 ? h("div", { className: "hermes-kanban-section" },
        h("div", { className: "hermes-kanban-section-head" },
          `${tx(i18n, "childResults", "Child Results")} (${childResults.length})`),
        childResults.map(function (child) {
          var childResult = child.result || child.latest_summary || null;
          return h("div", { key: child.id, className: "hermes-kanban-comment" },
            h("div", { className: "hermes-kanban-comment-head" },
              h("span", { className: "hermes-kanban-comment-author" },
                `${child.id} · ${child.title || tx(i18n, "untitled", "(untitled)")}`),
              h(Badge, { variant: "outline" }, child.status),
              h("button", {
                type: "button",
                className: "hermes-kanban-diag-action-btn",
                onClick: function () { if (props.onOpenTask) props.onOpenTask(child.id); },
              }, tx(i18n, "open", "Open")),
            ),
            childResult
              ? h(MarkdownBlock, { source: childResult, enabled: props.renderMarkdown })
              : h("div", { className: "text-xs text-muted-foreground" },
                  tx(i18n, "noChildResult", "No result recorded yet.")),
          );
        }),
      ) : null,
      h(AttachmentsSection, {
        attachments: attachments,
        boardSlug: props.boardSlug,
        onUpload: props.onUpload,
        onDelete: props.onDeleteAttachment,
        uploadBusy: props.uploadBusy,
        uploadErr: props.uploadErr,
        i18n: i18n,
        requestDialog: props.requestDialog,
      }),
      h("div", { className: "hermes-kanban-section" },
        h("div", { className: "hermes-kanban-section-head" },
          `${tx(i18n, "comments", "Comments")} (${comments.length})`),
        comments.length === 0
          ? h("div", { className: "text-xs text-muted-foreground" },
              tx(i18n, "noComments", "— no comments —"))
          : comments.map(function (c) {
              return h("div", { key: c.id, className: "hermes-kanban-comment" },
                h("div", { className: "hermes-kanban-comment-head" },
                  // author_display carries per-run / per-session provenance so
                  // two concurrent sessions on the SAME profile are visibly
                  // different writers. Falls back to the bare author for a
                  // pre-migration board or an older backend.
                  h("span", { className: "hermes-kanban-comment-author" },
                    c.author_display || c.author || "anon"),
                  h("span", { className: "hermes-kanban-comment-ago" },
                    timeAgo ? timeAgo(c.created_at) : ""),
                ),
                h(MarkdownBlock, { source: c.body, enabled: props.renderMarkdown }),
              );
            }),
      ),
      h("div", { className: "hermes-kanban-section" },
        h("div", { className: "hermes-kanban-section-head" },
          `${tx(i18n, "events", "Events")} (${events.length})`),
        events.slice().reverse().slice(0, 20).map(function (e) {
          const isDiag = isDiagnosticEvent(e.kind);
          const phantoms = isDiag ? phantomIdsFromEvent(e) : [];
          return h("div", {
            key: e.id,
            className: cn(
              "hermes-kanban-event",
              isDiag ? "hermes-kanban-event--hallucination" : "",
            ),
          },
            isDiag
              ? h("div", { className: "hermes-kanban-event-header" },
                  h("span", { className: "hermes-kanban-event-warning-icon" }, "⚠"),
                  h("span", { className: "hermes-kanban-event-warning-label" },
                    getDiagnosticEventLabel(i18n, e.kind) || e.kind),
                  h("span", { className: "hermes-kanban-event-ago" },
                    timeAgo ? timeAgo(e.created_at) : ""),
                )
              : h("div", { className: "hermes-kanban-event-header-plain" },
                  h("span", { className: "hermes-kanban-event-kind" }, e.kind),
                  h("span", { className: "hermes-kanban-event-ago" },
                    timeAgo ? timeAgo(e.created_at) : ""),
                ),
            isDiag && phantoms.length > 0
              ? h("div", { className: "hermes-kanban-event-phantom-row" },
                  h("span", { className: "hermes-kanban-event-phantom-label" },
                    tx(i18n, "phantomIds", "Phantom ids:")),
                  phantoms.map(function (pid) {
                    return h("code", {
                      key: pid,
                      className: "hermes-kanban-event-phantom-chip",
                    }, pid);
                  }),
                )
              : null,
            e.payload && !isDiag
              ? h("code", { className: "hermes-kanban-event-payload" },
                  JSON.stringify(e.payload))
              : null,
          );
        }),
      ),
      h(WorkerLogSection, { taskId: t.id, boardSlug: props.boardSlug }),
      h(RunHistorySection, { runs: props.data.runs || [] }),
    );
  }

  // Per-attempt history. Closed runs first (most recent last), then the
  // active run if any. Each row shows profile / outcome / elapsed /
  // summary. Collapsed by default when there are more than three runs.
  function RunHistorySection(props) {
    const { t } = useI18n();
    const runs = props.runs || [];
    const [expanded, setExpanded] = useState(false);
    if (runs.length === 0) return null;
    const showAll = expanded || runs.length <= 3;
    const visible = showAll ? runs : runs.slice(-3);

    const fmtElapsed = function (run) {
      if (!run || !run.started_at) return "";
      const end = run.ended_at || Math.floor(Date.now() / 1000);
      const secs = Math.max(0, end - run.started_at);
      if (secs < 60) return `${secs}s`;
      if (secs < 3600) return `${Math.round(secs / 60)}m`;
      return `${(secs / 3600).toFixed(1)}h`;
    };

    return h("div", { className: "hermes-kanban-section" },
      h("div", { className: "hermes-kanban-section-head-row" },
        h("span", { className: "hermes-kanban-section-head" },
          `${tx(t, "runHistory", "Run history")} (${runs.length})`),
        !showAll
          ? h("button", {
              type: "button",
              onClick: function () { setExpanded(true); },
              className: "hermes-kanban-edit-link",
              title: tx(t, "showAllAttempts", "Show all attempts"),
            }, `+${runs.length - 3} earlier`)
          : null,
      ),
      visible.map(function (r) {
        const outcomeClass = r.ended_at
          ? `hermes-kanban-run--${r.outcome || r.status || "ended"}`
          : "hermes-kanban-run--active";
        return h("div", { key: r.id, className: cn("hermes-kanban-run", outcomeClass) },
          h("div", { className: "hermes-kanban-run-head" },
            h("span", { className: "hermes-kanban-run-outcome" },
              r.ended_at ? (r.outcome || r.status || tx(t, "ended", "ended")) : tx(t, "active", "active")),
            h("span", { className: "hermes-kanban-run-profile" },
              r.profile ? `@${r.profile}` : tx(t, "noProfile", "(no profile)")),
            h("span", { className: "hermes-kanban-run-elapsed" }, fmtElapsed(r)),
            h("span", { className: "hermes-kanban-run-ago" },
              timeAgo ? timeAgo(r.started_at) : ""),
          ),
          r.summary
            ? h("div", { className: "hermes-kanban-run-summary" }, r.summary)
            : null,
          r.error
            ? h("div", { className: "hermes-kanban-run-error" }, r.error)
            : null,
          (r.metadata && Object.keys(r.metadata).length > 0)
            ? (function () {
                var json = JSON.stringify(r.metadata, null, 2);
                var collapsed = json.length > 300;
                return h("details", {
                    className: "hermes-kanban-run-meta-block",
                    open: !collapsed,
                  },
                  h("summary", { className: "hermes-kanban-run-meta-label" }, "Metadata"),
                  h("code", { className: "hermes-kanban-run-meta" }, json),
                );
              })()
            : null,
        );
      }),
    );
  }

  // Worker log: loads lazily (one GET on mount), refresh button, tail cap.
  function WorkerLogSection(props) {
    const { t } = useI18n();
    const [state, setState] = useState({ loading: false, data: null, err: null });
    const load = useCallback(function () {
      setState({ loading: true, data: null, err: null });
      SDK.fetchJSON(withBoard(`${API}/tasks/${encodeURIComponent(props.taskId)}/log?tail=100000`, props.boardSlug))
        .then(function (d) { setState({ loading: false, data: d, err: null }); })
        .catch(function (e) { setState({ loading: false, data: null, err: String(e.message || e) }); });
    }, [props.taskId, props.boardSlug]);

    // Auto-load when the section mounts; the user opened the drawer so the
    // cost is one small HTTP round-trip.
    useEffect(function () { load(); }, [load]);

    const data = state.data;
    let body;
    if (state.loading) {
      body = h("div", { className: "text-xs text-muted-foreground" },
        tx(t, "loadingLog", "Loading log…"));
    } else if (state.err) {
      body = h("div", { className: "text-xs text-destructive" }, state.err);
    } else if (!data || !data.exists) {
      body = h("div", { className: "text-xs text-muted-foreground italic" },
        tx(t, "noWorkerLog",
          "— no worker log yet (task hasn't spawned or log was rotated away) —"));
    } else {
      body = h("pre", { className: "hermes-kanban-pre hermes-kanban-log" },
        data.content || "(empty)");
    }

    return h("div", { className: "hermes-kanban-section" },
      h("div", { className: "hermes-kanban-section-head-row" },
        h("span", { className: "hermes-kanban-section-head" },
          tx(t, "workerLog", "Worker log") + (data && data.size_bytes ? ` (${data.size_bytes} B)` : "")),
        h("button", {
          type: "button",
          onClick: load,
          className: "hermes-kanban-edit-link",
          title: "Refresh log",
        }, "refresh"),
      ),
      body,
      data && data.truncated
        ? h("div", { className: "text-xs text-muted-foreground" },
            tx(t, "logTruncated", "(showing last 100 KB — full log at "),
            data.path,
            tx(t, "logAt", ")"))
        : null,
    );
  }

  function MetaRow(props) {
    return h("div", { className: "hermes-kanban-meta-row" },
      h("span", { className: "hermes-kanban-meta-label" }, props.label),
      h("span", { className: "hermes-kanban-meta-value" }, props.value),
    );
  }

  // The text of an open editor. Until something is typed it is the card's own value, so a reload
  // shows; what was typed stays until it is saved or cancelled. ``save`` takes doPatch's promise and
  // closes the editor when that save worked, unless the text was changed or cancelled since.
  function useDraft(fromCard, close) {
    const [typed, setTyped] = useState(null);
    const edits = useRef(0);
    const set = function (v) { edits.current += 1; setTyped(v); };
    const cancel = function () { set(null); close(); };
    return {
      v: typed === null ? fromCard : typed, set, cancel,
      save: function (sent) {
        const at = edits.current;
        sent.then(function (saved) { if (saved && edits.current === at) cancel(); });
      },
    };
  }

  function TitleEditor(props) {
    const { t } = useI18n();
    const draft = useDraft(props.initial, props.onClose);
    const save = function () {
      const trimmed = draft.v.trim();
      if (!trimmed) return;
      draft.save(props.onSave(trimmed));
    };
    return h("div", { className: "hermes-kanban-edit-row", "data-kanban-editing": "" },
      h(Input, {
        value: draft.v, autoFocus: true,
        onChange: function (e) { draft.set(e.target.value); },
        onKeyDown: function (e) {
          if (e.key === "Enter") { e.preventDefault(); save(); }
          if (e.key === "Escape") { e.preventDefault(); draft.cancel(); }
        },
        className: "h-8 text-sm flex-1",
      }),
      h(Button, { onClick: save,
        size: "sm",
      }, tx(t, "save", "Save")),
      h(Button, { onClick: draft.cancel,
        size: "sm",
      }, tx(t, "cancel", "Cancel")),
    );
  }

  function AssigneeEditor(props) {
    const { t } = useI18n();
    const [editing, setEditing] = useState(false);
    const draft = useDraft(props.task.assignee || "", function () { setEditing(false); });
    if (!editing) {
      return h("div", { className: "hermes-kanban-meta-row" },
        h("span", { className: "hermes-kanban-meta-label" }, tx(t, "assignee", "Assignee")),
        h("span", {
          className: "hermes-kanban-meta-value hermes-kanban-editable",
          onClick: function () { setEditing(true); },
          title: tx(t, "clickToEditAssignee", "Click to edit assignee"),
        }, props.task.assignee || tx(t, "unassigned", "unassigned")),
      );
    }
    const save = function () {
      draft.save(props.onPatch({ assignee: draft.v.trim() || "" }));
    };
    return h("div", { className: "hermes-kanban-meta-row", "data-kanban-editing": "" },
      h("span", { className: "hermes-kanban-meta-label" }, tx(t, "assignee", "Assignee")),
      h(Input, {
        value: draft.v, autoFocus: true,
        onChange: function (e) { draft.set(e.target.value); },
        onKeyDown: function (e) {
          if (e.key === "Enter") { e.preventDefault(); save(); }
          if (e.key === "Escape") { e.preventDefault(); draft.cancel(); }
        },
        placeholder: tx(t, "emptyAssignee", "(empty = unassign)"),
        className: "h-7 text-xs flex-1",
        style: { textTransform: "none" },
        autoCapitalize: "none",
        autoCorrect: "off",
        spellCheck: false,
      }),
    );
  }

  function PriorityEditor(props) {
    const { t } = useI18n();
    const [editing, setEditing] = useState(false);
    const draft = useDraft(String(props.task.priority || 0), function () { setEditing(false); });
    if (!editing) {
      return h("div", { className: "hermes-kanban-meta-row" },
        h("span", { className: "hermes-kanban-meta-label" }, tx(t, "priority", "Priority")),
        h("span", {
          className: "hermes-kanban-meta-value hermes-kanban-editable",
          onClick: function () { setEditing(true); },
          title: tx(t, "clickToEdit", "Click to edit"),
        }, String(props.task.priority)),
      );
    }
    const save = function () {
      draft.save(props.onPatch({ priority: Number(draft.v) || 0 }));
    };
    return h("div", { className: "hermes-kanban-meta-row", "data-kanban-editing": "" },
      h("span", { className: "hermes-kanban-meta-label" }, tx(t, "priority", "Priority")),
      h(Input, {
        type: "number", value: draft.v, autoFocus: true,
        onChange: function (e) { draft.set(e.target.value); },
        onKeyDown: function (e) {
          if (e.key === "Enter") { e.preventDefault(); save(); }
          if (e.key === "Escape") { e.preventDefault(); draft.cancel(); }
        },
        className: "h-7 text-xs w-20",
      }),
    );
  }

  // Module-level cache for the model-options catalog so opening several
  // task drawers doesn't refetch. { providers: [{slug,label,models}] }
  let _modelCatalogCache = null;
  let _modelCatalogPromise = null;
  function fetchModelCatalog() {
    if (_modelCatalogCache) return Promise.resolve(_modelCatalogCache);
    if (_modelCatalogPromise) return _modelCatalogPromise;
    _modelCatalogPromise = SDK.fetchJSON(`${API}/model-options`)
      .then(function (data) {
        _modelCatalogCache = data && Array.isArray(data.providers) ? data : { providers: [] };
        return _modelCatalogCache;
      })
      .catch(function () {
        _modelCatalogPromise = null; // allow retry on next open
        return { providers: [] };
      });
    return _modelCatalogPromise;
  }

  // Per-task model override dropdown. Value encoding: "" = profile
  // default; "<slug>\u0000<model>" = provider+model pair (the separator
  // can't appear in either half). A catalog fetch failure degrades to a
  // free-text input so the override is still settable.
  function ModelEditor(props) {
    const { t } = useI18n();
    const task = props.task;
    const [editing, setEditing] = useState(false);
    const [catalog, setCatalog] = useState(_modelCatalogCache);
    const [busy, setBusy] = useState(false);
    const [freeText, setFreeText] = useState("");

    useEffect(function () {
      if (!editing || catalog) return;
      let alive = true;
      fetchModelCatalog().then(function (data) {
        if (alive) setCatalog(data);
      });
      return function () { alive = false; };
    }, [editing, catalog]);

    const current = task.model_override
      ? (task.provider_override
          ? `${task.provider_override}: ${task.model_override}`
          : task.model_override)
      : tx(t, "modelProfileDefault", "profile default");

    if (!editing) {
      return h("div", { className: "hermes-kanban-meta-row" },
        h("span", { className: "hermes-kanban-meta-label" }, tx(t, "model", "Model")),
        h("span", {
          className: cn(
            "hermes-kanban-meta-value hermes-kanban-editable",
            !task.model_override ? "text-muted-foreground" : "",
          ),
          onClick: function () { setEditing(true); },
          title: tx(t, "clickToEditModel",
            "Click to override the model for this task's next run"),
        }, current),
      );
    }

    const apply = function (patch) {
      setBusy(true);
      props.onPatch(patch).then(function (saved) {
        if (saved) setEditing(false);
        setBusy(false);
      });
    };

    const onPick = function (value) {
      if (value === "") {
        apply({ clear_model_override: true });
        return;
      }
      const sep = value.indexOf("\u0000");
      if (sep === -1) {
        apply({ model_override: value });
        return;
      }
      apply({
        provider_override: value.slice(0, sep),
        model_override: value.slice(sep + 1),
      });
    };

    const providers = (catalog && catalog.providers) || [];
    const loading = editing && !catalog;
    const currentValue = task.model_override
      ? (task.provider_override
          ? `${task.provider_override}\u0000${task.model_override}`
          : task.model_override)
      : "";

    // Free-text fallback when the catalog is empty (inventory unavailable
    // or zero authenticated providers).
    if (!loading && providers.length === 0) {
      const saveFree = function () {
        const v = freeText.trim();
        if (!v) { apply({ clear_model_override: true }); return; }
        apply({ model_override: v });
      };
      return h("div", { className: "hermes-kanban-meta-row", "data-kanban-editing": "" },
        h("span", { className: "hermes-kanban-meta-label" }, tx(t, "model", "Model")),
        h(Input, {
          value: freeText, autoFocus: true, disabled: busy,
          placeholder: tx(t, "modelFreeTextPlaceholder", "model name (empty = profile default)"),
          onChange: function (e) { setFreeText(e.target.value); },
          onKeyDown: function (e) {
            if (e.key === "Enter") { e.preventDefault(); saveFree(); }
            if (e.key === "Escape") { e.preventDefault(); setFreeText(""); setEditing(false); }
          },
          className: "h-7 text-xs flex-1",
          style: { textTransform: "none" },
          autoCapitalize: "none", autoCorrect: "off", spellCheck: false,
        }),
      );
    }

    // Ensure the current override is selectable even when it's not in the
    // catalog (e.g. set from the CLI with a model the catalog doesn't list).
    let currentInCatalog = currentValue === "";
    for (let i = 0; i < providers.length && !currentInCatalog; i++) {
      const p = providers[i];
      for (let j = 0; j < p.models.length; j++) {
        const enc = `${p.slug}\u0000${p.models[j]}`;
        if (enc === currentValue || p.models[j] === currentValue) {
          currentInCatalog = true;
          break;
        }
      }
    }

    return h("div", { className: "hermes-kanban-meta-row" },
      h("span", { className: "hermes-kanban-meta-label" }, tx(t, "model", "Model")),
      loading
        ? h("span", { className: "hermes-kanban-meta-value text-muted-foreground" },
            tx(t, "modelLoading", "loading models…"))
        : h("select", {
            "data-kanban-editing": "",
            className: "hermes-kanban-recovery-select",
            value: currentValue,
            disabled: busy,
            autoFocus: true,
            onChange: function (e) { onPick(e.target.value); },
            onKeyDown: function (e) {
              if (e.key === "Escape") { e.preventDefault(); setEditing(false); }
            },
          },
            h("option", { value: "" },
              tx(t, "modelProfileDefaultOption", "(profile default)")),
            !currentInCatalog
              ? h("option", { value: currentValue }, current)
              : null,
            providers.map(function (p) {
              return h("optgroup", { key: p.slug, label: p.label || p.slug },
                p.models.map(function (m) {
                  return h("option", {
                    key: `${p.slug}\u0000${m}`,
                    value: `${p.slug}\u0000${m}`,
                  }, m);
                }),
              );
            }),
          ),
    );
  }

  function BodyEditor(props) {
    const { t } = useI18n();
    const [editing, setEditing] = useState(false);
    const draft = useDraft(props.task.body || "", function () { setEditing(false); });
    const save = function () {
      draft.save(props.onPatch({ body: draft.v }));
    };
    return h("div", { className: "hermes-kanban-section" },
      h("div", { className: "hermes-kanban-section-head-row" },
        h("span", { className: "hermes-kanban-section-head" }, tx(t, "description", "Description")),
        editing
          ? h("div", { className: "flex gap-1" },
              h(Button, { onClick: save,
                size: "sm",
              }, tx(t, "save", "Save")),
              h(Button, { onClick: draft.cancel,
                size: "sm",
              }, tx(t, "cancel", "Cancel")),
            )
          : h("button", {
              type: "button",
              onClick: function () { setEditing(true); },
              className: "hermes-kanban-edit-link",
              title: "Edit description",
            }, tx(t, "edit", "edit")),
      ),
      editing
        ? h("textarea", {
            "data-kanban-editing": "",
            className: "hermes-kanban-textarea",
            value: draft.v,
            rows: 8,
            onChange: function (e) { draft.set(e.target.value); },
          })
        : props.task.body
          ? h(MarkdownBlock, { source: props.task.body, enabled: props.renderMarkdown })
          : h("div", { className: "text-xs text-muted-foreground italic" },
              tx(t, "noDescription", "— no description —")),
    );
  }

  function DependencyEditor(props) {
    const { t } = useI18n();
    const { task, links } = props;
    const allTasks = useLinkTasks(props);
    const [newParent, setNewParent] = useState("");
    const [newChild, setNewChild] = useState("");
    // Filter out self + existing links when offering the "add" dropdown.
    const candidatesFor = function (excludeSet) {
      return allTasks.filter(function (tk) {
        return tk.id !== task.id && !excludeSet.has(tk.id);
      });
    };
    const parentExclude = new Set([task.id, ...(links.parents || [])]);
    const childExclude  = new Set([task.id, ...(links.children || [])]);

    return h("div", { className: "hermes-kanban-section" },
      h("div", { className: "hermes-kanban-section-head" }, tx(t, "dependencies", "Dependencies")),
      h("div", { className: "hermes-kanban-deps-row" },
        h("span", { className: "hermes-kanban-deps-label" }, tx(t, "parents", "Parents:")),
        h("div", { className: "hermes-kanban-deps-chips" },
          (links.parents || []).length === 0
            ? h("span", { className: "hermes-kanban-deps-empty" }, tx(t, "none", "none"))
            : (links.parents || []).map(function (id) {
                return h("span", { key: id, className: "hermes-kanban-dep-chip" },
                  id,
                  h("button", {
                    type: "button",
                    className: "hermes-kanban-dep-chip-x",
                    onClick: function () { props.onRemoveParent(id); },
                    title: tx(t, "removeDependency", "Remove dependency"),
                  }, "×"),
                );
              }),
        ),
      ),
      h("div", { className: "hermes-kanban-deps-row" },
        h(Select, Object.assign({
          value: newParent,
          className: "h-7 text-xs flex-1",
        }, selectChangeHandler(setNewParent)),
          h(SelectOption, { value: "" }, tx(t, "addParent", "— add parent —")),
          candidatesFor(parentExclude).map(function (tk) {
            return h(SelectOption, { key: tk.id, value: tk.id },
              `${tk.id} — ${(tk.title || "").slice(0, 50)}`);
          }),
        ),
        h(Button, {
          onClick: function () {
            if (!newParent) return;
            props.onAddParent(newParent).then(function () { setNewParent(""); });
          },
          disabled: !newParent,
          size: "sm",
        }, "+ parent"),
      ),
      h("div", { className: "hermes-kanban-deps-row" },
        h("span", { className: "hermes-kanban-deps-label" }, tx(t, "children", "Children:")),
        h("div", { className: "hermes-kanban-deps-chips" },
          (links.children || []).length === 0
            ? h("span", { className: "hermes-kanban-deps-empty" }, tx(t, "none", "none"))
            : (links.children || []).map(function (id) {
                return h("span", { key: id, className: "hermes-kanban-dep-chip" },
                  id,
                  h("button", {
                    type: "button",
                    className: "hermes-kanban-dep-chip-x",
                    onClick: function () { props.onRemoveChild(id); },
                    title: tx(t, "removeDependency", "Remove dependency"),
                  }, "×"),
                );
              }),
        ),
      ),
      h("div", { className: "hermes-kanban-deps-row" },
        h(Select, Object.assign({
          value: newChild,
          className: "h-7 text-xs flex-1",
        }, selectChangeHandler(setNewChild)),
          h(SelectOption, { value: "" }, tx(t, "addChild", "— add child —")),
          candidatesFor(childExclude).map(function (tk) {
            return h(SelectOption, { key: tk.id, value: tk.id },
              `${tk.id} — ${(tk.title || "").slice(0, 50)}`);
          }),
        ),
        h(Button, {
          onClick: function () {
            if (!newChild) return;
            props.onAddChild(newChild).then(function () { setNewChild(""); });
          },
          disabled: !newChild,
          size: "sm",
        }, "+ child"),
      ),
    );
  }

  function StatusActions(props) {
    const { t } = useI18n();
    const task = props.task;
    const [specifyBusy, setSpecifyBusy] = useState(false);
    const [specifyMsg, setSpecifyMsg] = useState(null);
    const [decomposeBusy, setDecomposeBusy] = useState(false);
    const [decomposeMsg, setDecomposeMsg] = useState(null);
    const b = function (label, patch, enabled, confirmMsg) {
      return h(Button, {
        onClick: function () { if (enabled !== false) props.onPatch(patch, { confirm: confirmMsg }); },
        disabled: enabled === false,
        size: "sm",
      }, label);
    };

    // "Specify" appears only when the task is in the Triage column — the
    // one column where an auxiliary LLM pass is meaningful. Elsewhere
    // the backend would return ok:false with "not in triage" anyway,
    // so hiding the button keeps the action row uncluttered.
    const specifyButton = (task.status === "triage" && props.onSpecify)
      ? h(Button, {
          onClick: function () {
            if (specifyBusy) return;
            setSpecifyBusy(true);
            setSpecifyMsg(null);
            props.onSpecify().then(function (res) {
              if (res && res.ok) {
                const suffix = res.new_title
                  ? ` — retitled: ${res.new_title}`
                  : "";
                setSpecifyMsg({ ok: true, text: `Specified${suffix}` });
              } else {
                setSpecifyMsg({
                  ok: false,
                  text: "Specify failed: " + ((res && res.reason) || "unknown error"),
                });
              }
            }).catch(function (err) {
              setSpecifyMsg({
                ok: false,
                text: "Specify failed: " + (err.message || String(err)),
              });
            }).then(function () {
              setSpecifyBusy(false);
            });
          },
          disabled: specifyBusy,
          size: "sm",
        }, specifyBusy ? "Specifying…" : "✨ Specify")
      : null;

    // "Decompose" is the built-in decomposer fan-out. Like Specify, only
    // makes sense on triage-column tasks — elsewhere the backend short-
    // circuits with ok:false. When the decomposer returns fanout:false
    // we render the same single-task message as Specify; when it fans
    // out we report the child count for quick at-a-glance verification.
    const decomposeButton = (task.status === "triage" && props.onDecompose)
      ? h(Button, {
          onClick: function () {
            if (decomposeBusy) return;
            setDecomposeBusy(true);
            setDecomposeMsg(null);
            props.onDecompose().then(function (res) {
              if (res && res.ok) {
                if (res.fanout && res.child_ids && res.child_ids.length) {
                  setDecomposeMsg({
                    ok: true,
                    text: `Decomposed into ${res.child_ids.length} children: ${res.child_ids.join(", ")}`,
                  });
                } else {
                  const suffix = res.new_title
                    ? ` — retitled: ${res.new_title}`
                    : "";
                  setDecomposeMsg({
                    ok: true,
                    text: `Single task (no fanout)${suffix}`,
                  });
                }
              } else {
                setDecomposeMsg({
                  ok: false,
                  text: "Decompose failed: " + ((res && res.reason) || "unknown error"),
                });
              }
            }).catch(function (err) {
              setDecomposeMsg({
                ok: false,
                text: "Decompose failed: " + (err.message || String(err)),
              });
            }).then(function () {
              setDecomposeBusy(false);
            });
          },
          disabled: decomposeBusy,
          size: "sm",
        }, decomposeBusy ? "Decomposing…" : "⚗ Decompose")
      : null;

    return h("div", null,
      h("div", { className: "hermes-kanban-actions" },
        specifyButton,
        decomposeButton,
        b("→ triage",  { status: "triage" },   task.status !== "triage"),
        b("→ ready",   { status: "ready" },    task.status !== "ready"),
        // No direct → running button: /tasks/:id PATCH rejects status=running
        // with 400 (issue #19535). Tasks enter running only through the
        // dispatcher's claim_task path, which atomically creates the run row,
        // claim lock, and worker process metadata.
        b(tx(t, "block", "Block"),     { status: "blocked" },
          task.status === "running" || task.status === "ready",
          getDestructiveConfirm(t, "blocked")),
        b(tx(t, "unblock", "Unblock"),   { status: "ready" },    task.status === "blocked"),
        b(tx(t, "complete", "Complete"),  { status: "done" },
          task.status === "running" || task.status === "ready" || task.status === "blocked",
          getDestructiveConfirm(t, "done")),
        b(tx(t, "archive", "Archive"),   { status: "archived" }, task.status !== "archived",
          getDestructiveConfirm(t, "archived")),
      ),
      specifyMsg ? h("div", {
        className: specifyMsg.ok
          ? "hermes-kanban-msg-ok"
          : "hermes-kanban-msg-err",
      }, specifyMsg.text) : null,
      decomposeMsg ? h("div", {
        className: decomposeMsg.ok
          ? "hermes-kanban-msg-ok"
          : "hermes-kanban-msg-err",
      }, decomposeMsg.text) : null,
    );
  }


  // One toggle per gateway platform the user has a home channel set on
  // (telegram, discord, slack, etc.). Toggling on creates a kanban_notify_subs
  // row routed to that platform's home; toggling off removes it. Nothing
  // renders when no platforms have a home configured — this section stays
  // invisible for users who haven't set one up.
  function HomeSubsSection(props) {
    const { t } = useI18n();
    const channels = props.homeChannels || [];
    if (channels.length === 0) return null;
    const busy = props.homeBusy || {};
    return h("div", { className: "hermes-kanban-section" },
      h("div", { className: "hermes-kanban-section-head" },
        tx(t, "notifyHomeChannels", "Notify home channels")),
      h("div", { className: "hermes-kanban-home-subs" },
        channels.map(function (hc) {
          const isBusy = !!busy[hc.platform];
          const label = hc.subscribed ? "✓ " + hc.platform : hc.platform;
          const target = `${hc.name} (${hc.chat_id}${hc.thread_id ? " / " + hc.thread_id : ""})`;
          const title = hc.subscribed
            ? `${tx(t, "sendingUpdates", "Sending updates to")} ${target}. Click to stop.`
            : `${tx(t, "sendNotifications", "Send completed / blocked / gave_up notifications to")} ${target}.`;
          return h(Button, {
            key: hc.platform,
            size: "sm",
            title: title,
            disabled: isBusy || !props.onToggle,
            onClick: function () {
              if (props.onToggle) props.onToggle(hc.platform, hc.subscribed);
            },
            className: hc.subscribed
              ? "hermes-kanban-home-sub hermes-kanban-home-sub--on"
              : "hermes-kanban-home-sub",
          }, label);
        })
      )
    );
  }

  // -------------------------------------------------------------------------
  // Register
  // -------------------------------------------------------------------------

  if (window.__HERMES_PLUGINS__ && typeof window.__HERMES_PLUGINS__.register === "function") {
    window.__HERMES_PLUGINS__.register("kanban", KanbanTab);
  }
})();
