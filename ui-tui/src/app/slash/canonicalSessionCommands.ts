// Ink slash commands whose legacy RPCs (`session.title`, `session.undo`, `session.usage`, the
// `/tools` slash worker) the canonical gateway does not serve, mapped onto what it does serve:
// `session.mutate` rename / rewind (`gateway/session_mutations.py`), the committed admission
// result (`prompt.receipt include_result`) and the frozen launch policy (`session.info`).

import type { SessionAccountUsage, SessionStats } from '@hermes/shared/gateway-events'
import type { RollbackListResponse, SessionInfo } from '@hermes/shared/gateway-types'
import { JsonRpcGatewayError } from '@hermes/shared/json-rpc-channel'
import { CANONICAL_REASONING_EFFORTS } from '@hermes/shared/slash-input'

import { introMsg, toTranscriptMessages } from '../../domain/messages.js'
import { usageFromTick } from '../../domain/usage.js'
import { t } from '../../i18n/runtime.js'
import { asRpcResult } from '../../lib/rpc.js'
import { getUiState, patchUiState } from '../uiStore.js'

import { mutateCanonical, type MutationSnapshot, undoneOperations } from './canonicalSessionControls.js'
import type { SlashRunCtx } from './types.js'
import { usageTotalsSections } from './usagePanel.js'

const COMPACTION_MARKERS = ['[CONTEXT COMPACTION', '[CONTEXT SUMMARY]:', '[END OF PRIOR CONTEXT']

/** A human-authored live user turn (`agent/context_compressor.py::split_user_originated_turn`): no
 * display-only kind other than a typed /steer, not a compaction handoff carrier, and not a row a
 * compression archived (history the snapshot shows, never a turn to rewind to). */
export const isUserTurn = (row: Record<string, unknown>) =>
  row.role === 'user' &&
  (!row.display_kind || row.display_kind === 'steer') &&
  Number.isSafeInteger(row.row_id) &&
  !row.archived &&
  !(typeof row.content === 'string' && COMPACTION_MARKERS.some(marker => row.content!.toString().includes(marker)))

const TEXT_PARTS = new Set(['input_text', 'output_text', 'text'])

/** Lossless /retry text (session_rules/turns.py::retryable_user_text): '' when the turn has
 * no text, null when it carries media, unknown or annotated parts (no replay protocol: fail closed). */
export function retryText(content: unknown): null | string {
  let text = ''

  for (const part of typeof content === 'string' ? [content] : Array.isArray(content) ? content : [null]) {
    if (typeof part === 'string') {
      text += part
    } else if (
      part?.type &&
      TEXT_PARTS.has(part.type) &&
      typeof part.text === 'string' &&
      Object.keys(part).length === 2
    ) {
      text += part.text
    } else {
      return null
    }
  }

  return text.trim() ? text : ''
}

/** /retry's rewind payload: validated on the CAS snapshot, so a refusal archives nothing. The owner's own
 * reading of the request wins over these rows: it knows a wake's, and one a compaction joined to its summary. */
export function retryTurnRewind(snapshot: MutationSnapshot): null | { target_message_id: number } {
  const target =
    snapshot.retry_target === undefined
      ? (snapshot.stored_messages ?? snapshot.messages ?? []).findLast(isUserTurn)
      : snapshot.retry_target

  const text = target ? retryText(target.content) : ''

  if (text === null) {
    throw new Error(t('canonical.controls.retryUnsupported'))
  }

  return target && text ? { target_message_id: target.row_id as number } : null
}

// sid → the last admission whose completion this view saw; `/usage` reads its committed result.
const lastAdmission = new Map<string, string>()

export function noteCanonicalCompletion(sid: null | string | undefined, admissionId: unknown) {
  if (sid && typeof admissionId === 'string' && admissionId) {
    lastAdmission.set(sid, admissionId)
  }
}

export function canonicalTitle(arg: string, ctx: SlashRunCtx) {
  const sid = ctx.sid!
  const title = arg.trim()

  if (!title) {
    // The live listing is the authority's projection of the stored title.
    return void ctx.gateway.gw
      .request<{ sessions?: Array<{ id?: string; title?: string }> }>('session.list', { limit: 200 })
      .then(r => {
        const current = (r?.sessions?.find(row => row.id === sid)?.title ?? '').trim()

        if (!ctx.stale()) {
          ctx.transcript.sys(current ? t('slashCmd.core.title.current', current) : t('slashCmd.core.title.none'))
        }
      })
      .catch(ctx.guardedErr)
  }

  void renameCanonicalSession(ctx.gateway.gw, sid, title, ctx.stale)
    .then(next => {
      if (next !== undefined && !ctx.stale()) {
        patchUiState({ sessionTitle: next })
        ctx.transcript.sys(t('slashCmd.core.title.set', next, ''))
      }
    })
    .catch(ctx.guardedErr)
}

/** `session.mutate operation=rename`; resolves to the stored (sanitized) title. */
export async function renameCanonicalSession(
  gw: SlashRunCtx['gateway']['gw'],
  sid: string,
  title: string,
  stale?: () => boolean
): Promise<string | undefined> {
  const mutation = await mutateCanonical(gw, sid, 'rename', { title }, stale)

  return mutation?.result ? String(mutation.result.title ?? title).trim() : undefined
}

/** Session-scope `/reasoning <level>`: the owner's revision-fenced `reasoning` mutation of the frozen
 * policy. False when the shared gateway has no verb for it (`--global`, a display word). */
export function canonicalReasoning(payload: { scope?: string; value: string }, ctx: SlashRunCtx): boolean {
  const effort = payload.value.trim().toLowerCase()

  if (payload.scope === 'global' || !CANONICAL_REASONING_EFFORTS.has(effort)) {
    return false
  }

  void mutateCanonical(ctx.gateway.gw, ctx.sid!, 'reasoning', { effort }, ctx.stale)
    .then(mutation => {
      if (mutation?.result) {
        ctx.ran?.() // the owner accepted it; a refusal rejects and reports nothing

        if (!ctx.stale()) {
          ctx.transcript.sys(t('slashCmd.session.reasoning.current', effort))
        }
      }
    })
    .catch(ctx.guardedErr)

  return true
}

/** The `[N]` of `/undo` and `/redo` (default 1); null for anything but a positive whole number. */
const stepCount = (arg: string) => (/^\d*$/.test(arg.trim()) ? Number(arg.trim() || 1) : 0) || null

/** Repaint the transcript from the owner's rows after an /undo or /redo. Those are committed by now, so a
 * failed read leaves the old picture and never hides their report. */
async function repaint(sid: string, ctx: SlashRunCtx) {
  const snapshot = asRpcResult<{ info?: SessionInfo; messages?: unknown[] }>(
    await ctx.gateway.gw.request('session.resume', { session_id: sid }).catch(() => null)
  )

  if (!ctx.stale() && Array.isArray(snapshot?.messages)) {
    const info = { ...getUiState().info, ...snapshot.info } as SessionInfo

    ctx.transcript.setHistoryItems([introMsg(info), ...toTranscriptMessages(snapshot.messages)])
    patchUiState({ info })
  }
}

/** `/undo [N]` (fork): N half-turns, each one side of an exchange. The owner picks the cut. */
export async function canonicalUndo(arg: string, ctx: SlashRunCtx) {
  const sid = ctx.sid!
  const count = stepCount(arg)

  if (!count) {
    return ctx.transcript.sys(t('slashCmd.core.undo.usage'))
  }

  try {
    const mutation = await mutateCanonical(ctx.gateway.gw, sid, 'rewind', { half_turns: count }, ctx.stale)
    const ids = (mutation?.result?.rewound_ids ?? []) as number[]

    if (ids.length) {
      await repaint(sid, ctx)
    }

    if (mutation && !ctx.stale()) {
      ctx.transcript.sys(
        ids.length
          ? t(ids.length === 1 ? 'slashCmd.core.undo.undidOne' : 'slashCmd.core.undo.undidOther', String(ids.length))
          : t('slashCmd.core.undo.nothing')
      )

      if (ids.length) {
        showUndoRollbackHint(
          ctx,
          sid,
          mutation.result?.target_message as undefined | { id?: unknown; timestamp?: unknown }
        )
      }
    }
  } catch (error) {
    reportRewindError(error, 'undo', ctx)
  }
}

/** `/redo [N]` (fork): put back what the last N rewinds took. One `restore` each, newest first: the owner
 * restores nothing once a newer turn replaced an operation, and nothing older can come back past it. */
export async function canonicalRedo(arg: string, ctx: SlashRunCtx) {
  const sid = ctx.sid!
  const count = stepCount(arg)
  const operations = undoneOperations.get(sid) ?? []
  let redone = 0
  let restored = 0
  let failure: unknown

  if (!count) {
    return ctx.transcript.sys(t('slashCmd.core.redo.usage'))
  }

  try {
    while (operations.length && redone < count) {
      const mutation = await mutateCanonical(
        ctx.gateway.gw,
        sid,
        'restore',
        { message_ids: operations.at(-1)! },
        ctx.stale
      )

      if (!mutation) {
        return // the view moved to another session: nothing was sent
      }

      const rows = Number(mutation.result?.restored_count ?? 0)

      if (!rows) {
        operations.length = 0

        break
      }

      operations.pop()
      redone += 1
      restored += rows
    }

    if (redone) {
      await repaint(sid, ctx)
    }
  } catch (error) {
    failure = error // that operation stays banked; what came back before it is still reported
  }

  if (!ctx.stale() && (redone || !failure)) {
    ctx.transcript.sys(
      redone ? t('slashCmd.core.redo.redid', String(redone), String(restored)) : t('slashCmd.core.redo.nothing')
    )
  }

  if (failure) {
    reportRewindError(failure, 'redo', ctx)
  }
}

// sid → the request the owner named to the newest /retry that read a snapshot. A /retry repeated after a lost reply
// reads none: it re-presents that one's rewind, so it sends that one's text.
const askedAgain = new Map<string, MutationSnapshot['retry_target']>()

/** `/retry`: rewind to before the newest user turn, then resubmit its text. */
export function canonicalRetry(ctx: SlashRunCtx) {
  const sid = ctx.sid!

  const onRead = (snapshot: MutationSnapshot) => {
    askedAgain.set(sid, snapshot.retry_target)
  }

  void mutateCanonical(ctx.gateway.gw, sid, 'rewind', retryTurnRewind, ctx.stale, onRead)
    .then(async mutation => {
      if (!mutation || ctx.stale()) {
        return
      }

      const result = mutation.result
      const removed = Number(result?.rewound_count ?? 0)

      if (!result || removed <= 0) {
        return ctx.transcript.sys(t('slashCmd.core.retry.nothing'))
      }

      const target = askedAgain.get(sid)

      if (target !== undefined) {
        // The view may not show that request (a wake's is nobody's message): cutting the last one shown would
        // take an older exchange off the screen.
        await repaint(sid, ctx)

        // The turn is gone by now, so a newer command does not drop the resend; only leaving the session does.
        if (getUiState().sid !== sid) {
          return
        }
      } else {
        ctx.transcript.setHistoryItems(prev => ctx.transcript.trimLastExchange(prev))
      }

      // The text `retryTurnRewind` validated. Without one, main's /retry: the rewound user turn's own text, not
      // whatever this view typed last.
      const text = retryText((target ?? (result.target_message as undefined | { content?: unknown }))?.content)

      return text ? ctx.transcript.send(text) : ctx.transcript.sys(t('slashCmd.core.retry.nothing'))
    })
    .catch(error => reportRewindError(error, 'retry', ctx))
}

function reportRewindError(error: unknown, intent: 'redo' | 'retry' | 'undo', ctx: SlashRunCtx) {
  const busy = rewindBusyText(error, intent)

  if (!busy) {
    return ctx.guardedErr(error)
  }

  if (!ctx.stale()) {
    ctx.transcript.sys(busy)
  }
}

/** `/undo`'s line naming the files the undone turns changed (and pointing at `/rollback`); silent when none. */
function showUndoRollbackHint(ctx: SlashRunCtx, sid: string, target?: { id?: unknown; timestamp?: unknown }) {
  if (typeof target?.timestamp !== 'number') {
    return
  }

  // The rewound row's id pins the span to the rewind's own boundary: a turn started since cannot move it.
  const undoMessageId = typeof target.id === 'number' ? { undo_message_id: target.id } : {}

  void ctx.gateway
    .rpc<RollbackListResponse>('rollback.list', { session_id: sid, undo_since: target.timestamp, ...undoMessageId })
    .then(r => {
      if (r?.undo_hint?.text && !ctx.stale()) {
        ctx.transcript.sys(r.undo_hint.text)
      }
    })
    .catch(() => undefined) // advisory: an older owner refuses `undo_since`, and main printed nothing
}

/** Main's busy text for a refused rewind: wait for a running /compress, else stop the reply; null otherwise. */
export function rewindBusyText(error: unknown, intent: 'redo' | 'retry' | 'rewind' | 'undo'): null | string {
  if (!(error instanceof JsonRpcGatewayError)) {
    return null
  }

  const data = asRpcResult(error.data)

  if (data?.reason !== 'session_busy') {
    return null
  }

  return t(data.field === 'compression' ? 'slashCmd.core.busy.compressing' : 'slashCmd.core.busy.replying', intent)
}

interface CommittedResult {
  api_calls?: number
  estimated_cost_usd?: number
  input_tokens?: number
  model?: string
  output_tokens?: number
  total_tokens?: number
}

const NO_ROUTE: SessionAccountUsage = { lines: [], nous_lines: [], nous_route: false }

/** `/usage`: main's session totals panel. The owner's `session.stats` is the same session-cumulative
 * dict its `session.usage` ticks carry (`gateway/session_usage.py`), mapped onto main's `Usage` shape
 * and rendered as the classic CLI's `/usage` is (Usage panel, or "no API calls yet", then the provider
 * plan limits and the Nous section from `session.account_usage`, then the plan CTA on a Nous route). */
export function canonicalUsage(ctx: SlashRunCtx) {
  const sid = ctx.sid!

  // A failed read says nothing about the route, so it shows no plan bars and no Nous CTA.
  const limits = ctx.gateway.gw
    .request<SessionAccountUsage>('session.account_usage', { session_id: sid })
    .catch((): SessionAccountUsage => NO_ROUTE)

  void ctx.gateway.gw
    .request('session.stats', { session_id: sid })
    .then(async raw => {
      if (ctx.stale()) {
        return
      }

      const usage = usageFromTick(asRpcResult<SessionStats>(raw))

      if (!usage?.calls) {
        ctx.transcript.sys(t('slashCmd.session.usage.noCalls'))
      } else {
        patchUiState(state => ({ ...state, usage: { ...state.usage, ...usage } }))
        ctx.transcript.panel(t('slashCmd.session.usage.usageTitle'), usageTotalsSections(usage))
      }

      const account = await limits

      if (ctx.stale()) {
        return
      }

      // The route's provider limits, then the Nous section (signed in only; its own heading off a Nous route).
      for (const line of [...(account.lines ?? []), ...(account.nous_lines ?? [])]) {
        ctx.transcript.sys(line)
      }

      if (account.nous_route) {
        ctx.transcript.sys(t('slashCmd.session.usage.cta'))
      }
    })
    .catch(ctx.guardedErr)
}

interface ToolsShowResult {
  sections?: { name: string; tools?: { description?: string; name: string }[] }[]
  total?: number
}

/** Main's `/tools` text (hermes_cli/cli_info_mixin.py show_tools): kawaii header box, one
 *  `[toolset]` block per section with the first description sentence, then the total. */
export function renderToolsListing(result: ToolsShowResult): string {
  const sections = result.sections ?? []

  if (!sections.some(section => section.tools?.length)) {
    return '(;_;) No tools available'
  }

  const title = '(^_^)/ Available Tools'
  const pad = 78 - title.length
  const rule = `+${'-'.repeat(78)}+`
  const lines = [rule, `|${' '.repeat(Math.floor(pad / 2))}${title}${' '.repeat(pad - Math.floor(pad / 2))}|`, rule, '']

  for (const section of sections) {
    lines.push(`  [${section.name}]`)

    for (const tool of section.tools ?? []) {
      lines.push(`    * ${tool.name.padEnd(20)} - ${tool.description ?? ''}`)
    }

    lines.push('')
  }

  lines.push(`  Total: ${result.total ?? 0} tools  ヽ(^o^)ノ`)

  return lines.join('\n')
}

/** `/tools`: the session's catalog from the owner's `tools.show` (its toolsets, MCP and plugin
 *  tools), rendered as main's listing in the pager. */
export function canonicalTools(ctx: SlashRunCtx) {
  const sid = ctx.sid!

  void ctx.gateway.gw
    .request<ToolsShowResult>('tools.show', { session_id: sid })
    .then(raw => {
      if (ctx.stale()) {
        return
      }

      ctx.transcript.page(renderToolsListing(asRpcResult<ToolsShowResult>(raw) ?? {}), t('slashCmd.ops.slashWorker.toolsTitle'))
    })
    .catch(ctx.guardedErr)
}
