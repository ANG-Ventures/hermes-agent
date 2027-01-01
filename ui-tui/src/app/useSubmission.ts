import type { ShellExecResponse } from '@hermes/shared/gateway-types'
import { INTERPOLATION_RE } from '@hermes/shared/interpolation'
import { looksLikeSlashCommand, parseSlashCommand } from '@hermes/shared/slash'
import { completionToApplyOnSubmit } from '@hermes/shared/slash-input'
import { type MutableRefObject, useCallback, useEffect, useRef } from 'react'

import { TYPING_IDLE_MS } from '../config/timing.js'
import { expandTokens, imageAttachments } from '../domain/attachments.js'
import { tokenChips } from '../domain/pasteExpand.js'
import type { GatewayClient } from '../gatewayClient.js'
import { isExpansion, queueItem, type QueueItem, typedChips, type TypedInput, typedInput } from '../hooks/useQueue.js'
import { t } from '../i18n/runtime.js'
import { asRpcResult } from '../lib/rpc.js'
import type { Msg } from '../types.js'

import { cancelPendingRewind, disarmsRewind, sendPendingRewind } from './backtrackStore.js'
import { reportSlashCommand } from './createSlashHandler.js'
import type { BusyInputMode, ComposerActions, ComposerRefs, ComposerState, ComposerToken, SlashHandler } from './interfaces.js'
import { stagePastes } from './pasteStore.js'
import { applyQueuePlan, planQueueSlash } from './queueSlash.js'
import { findSlashCommand } from './slash/registry.js'
import { $slashCatalog } from './slashCatalog.js'
import { isRegistrySlashCommand } from './slashOffer.js'
import { submitPrompt } from './submissionCore.js'
import { captureDestination, isCurrentDestination, type SubmissionDestination } from './submissionDestination.js'
import { turnController } from './turnController.js'
import { getUiState, patchUiState } from './uiStore.js'
import { describeShellExecError } from './userMessages.js'

const DOUBLE_ENTER_MS = 450

const NO_SHELL = { command: undefined, markers: [], withheld: false }

/**
 * The one place that reads text for shell: a whole `!cmd` line, or its `{!cmd}` markers. Nothing from a
 * paste is shell input, and a chip's label is not typed text, so every label is blanked first and the
 * commands are cut from the blanked text. One that would hold a chip is `withheld`: it goes out as text.
 * `chips` is undefined for text the user did not type.
 */
export const readShell = (
  typed: string,
  chips: ComposerToken[] | undefined
): { command?: string; markers: RegExpMatchArray[]; withheld: boolean } => {
  if (!chips) {
    return NO_SHELL
  }

  // Longest first: a file's name can itself hold another chip's label.
  const labels = chips.map(chip => chip.label).sort((a, b) => b.length - a.length)
  const blanked = labels.reduce((text, label) => text.replaceAll(label, '\0'.repeat(label.length)), typed)
  const holdsChip = (text: string) => text.includes('\0')

  if (blanked.startsWith('!')) {
    return holdsChip(blanked) ? { ...NO_SHELL, withheld: true } : { ...NO_SHELL, command: blanked.slice(1).trim() }
  }

  const found = [...blanked.matchAll(new RegExp(INTERPOLATION_RE.source, 'g'))]

  return { markers: found.filter(([marker]) => !holdsChip(marker)), withheld: found.some(([marker]) => holdsChip(marker)) }
}

const spliceMatches = (text: string, matches: RegExpMatchArray[], results: string[]) =>
  matches.reduceRight((acc, m, i) => acc.slice(0, m.index!) + results[i] + acc.slice(m.index! + m[0].length), text)

export const expandPasteTokens = (tokens: ComposerToken[]) =>
  expandTokens(tokens.filter(token => token.kind === 'paste'))

const slashArgument = (command: string) => /^\/\S+\s+([\s\S]+)$/.exec(command)?.[1] ?? ''

/** What of the draft counts as typed: nothing, when it came from a text the user did not type. */
const typedDraft = (full: string, tokens: ComposerToken[], actions: ComposerActions) => {
  const typed = actions.isRowData(full) ? undefined : typedInput(tokens)

  return { chips: typed?.chips, typed }
}

/** A slash command's argument as typed; undefined when a chip supplied part of the command word, which cuts its label. */
const typedArgument = (full: string, tokens: ComposerToken[] | undefined) => {
  const display = slashArgument(full)

  return tokens && tokenChips(display, tokens).length === tokenChips(full, tokens).length ? { ...typedInput(tokens), display } : undefined
}

export const queueItemFromSlash = (displayCommand: string, expandedCommand: string): QueueItem | undefined => {
  const display = slashArgument(displayCommand)

  if (!display.trim()) {
    return undefined
  }

  return queueItem(slashArgument(expandedCommand), display)
}

/**
 * Enter on `typed` while a queued row may be selected. Its own command edits the row instead of running
 * again; another command runs and leaves the row queued. A row that is an expansion shows only its label,
 * so it cannot be edited: `refused` keeps it, the draft and the selection, as `locked` (being sent) does.
 */
const readQueueEdit = (typed: string, chips: ComposerToken[] | undefined, refs: ComposerRefs, actions: ComposerActions) => {
  const editIdx = refs.queueEditRef.current
  const isSlash = looksLikeSlashCommand(typed)
  const { command } = readShell(typed, chips)

  if (editIdx === null) {
    return { command, editIdx, locked: false, refused: false, runsCommand: isSlash }
  }

  const row = refs.queueRef.current[editIdx]
  const label = actions.queueDraft(editIdx)
  const sameCommand = looksLikeSlashCommand(label) && parseSlashCommand(typed).name === parseSlashCommand(label).name

  return {
    editIdx,
    locked: Boolean(row?.inFlight),
    refused: Boolean(row && isExpansion(row) && typed !== row.display),
    runsCommand: isSlash && !sameCommand,
    command: row && typedChips(row) ? command : undefined
  }
}

export const prepareSubmission = (display: string, tokens: ComposerToken[]) => ({
  display,
  text: expandTokens(tokens)(display),
  attachments: imageAttachments(display, tokens)
})

/**
 * Split a slash submission into the two things it has to be at once.
 *
 * A slash command's argument is ordinary user text, so a collapsed paste in it
 * must resolve BEFORE the command runs — otherwise `/pr-triage [[ … [412 lines]
 * … ]]` hands the skill the label and the agent faithfully reports that the
 * paste is truncated. The transcript still shows the compact form, because a
 * 412-line paste inlined into the scrollback is exactly what collapsing it was
 * for.
 *
 * Image tokens stay as labels: the gateway already holds those files in
 * `attached_images` and splices them in at submit.
 */
export const prepareSlashSubmission = (display: string, tokens: ComposerToken[]) => ({
  command: expandPasteTokens(tokens)(display),
  display
})

/**
 * Where and how a busy-time input is admitted. Captured synchronously at the
 * moment the user commits the input: a continuation that runs after an await
 * (an edited row waiting for its original to retire) must not re-read the
 * live focus, which may have moved to another session in the meantime.
 */
export interface BusyControl {
  destination: SubmissionDestination
  mode: BusyInputMode
  executionGeneration?: number
}

export const captureBusyControl = (): BusyControl => {
  const live = getUiState()

  return { destination: captureDestination(), mode: live.busyInputMode, executionGeneration: live.info?.execution_generation }
}

/**
 * No session yet (boot, or the socket is down): the input joins the local queue and the sid/connected
 * drain effect sends it once the session is bound. On an attached gateway the first session.create lands
 * seconds after the composer accepts input, so an Enter in that window must not be refused.
 */
const isUnbound = (live: ReturnType<typeof getUiState>) => !live.sid || live.gatewayConnected === false

export function useSubmission(opts: UseSubmissionOptions) {
  const { appendMessage, composerActions, composerRefs, composerState, gw, setLastUserMsg, slashRef, submitRef, sys } =
    opts

  const lastEmptyAt = useRef(0)
  const typingIdleTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  useEffect(() => {
    if (typingIdleTimer.current) {
      clearTimeout(typingIdleTimer.current)
      typingIdleTimer.current = null
    }

    if (!composerState.input && !composerState.inputBuf.length) {
      turnController.relaxStreaming()

      return
    }

    if (getUiState().busy) {
      turnController.boostStreamingForTyping()
    }

    typingIdleTimer.current = setTimeout(() => {
      typingIdleTimer.current = null
      turnController.relaxStreaming()
    }, TYPING_IDLE_MS)

    return () => {
      if (typingIdleTimer.current) {
        clearTimeout(typingIdleTimer.current)
        typingIdleTimer.current = null
      }
    }
  }, [composerState.input, composerState.inputBuf])

  const send = useCallback(
    (
      text: string,
      showUserMessage = true,
      displayText?: string,
      expandOverride?: (value: string) => string,
      submitOpts: { attachments?: Array<{ path: string; mime: string }>; skipDetectDrop?: boolean; destination?: SubmissionDestination; queueItem?: QueueItem; behindTurn?: boolean; typed?: TypedInput; goalResume?: string; saved?: () => void } = {}
    ) => {
      // Read tokens off the ref, not render state: a paste immediately followed
      // by Enter submits before React has re-rendered with the new token.
      const expand = expandOverride ?? expandTokens(composerRefs.tokensRef.current)

      const destination = submitOpts.destination ?? captureDestination()

      const item =
        submitOpts.queueItem ?? (destination.sid ? composerActions.stage?.(text, displayText, destination, submitOpts.attachments, submitOpts.typed) : undefined)

      submitOpts.saved?.()

      submitPrompt(
        text,
        {
          appendMessage,
          enqueue: composerActions.enqueue,
          expand,
          gw,
          setLastUserMsg,
          sys
        },
        showUserMessage,
        displayText,
        { ...submitOpts, destination, queueItem: item }
      )
    },
    [appendMessage, composerActions, composerRefs, gw, setLastUserMsg, sys]
  )

  const shellExec = useCallback(
    (cmd: string, destination = captureDestination(), item?: QueueItem) => {
      const focused = () => isCurrentDestination(destination)
      appendMessage({ role: 'user', text: `!${cmd}`, userSource: 'shell' })
      patchUiState({ busy: true, status: 'running…' })

      gw.request<ShellExecResponse>('shell.exec', { command: cmd, session_id: destination.sid })
        .then(raw => {
          const r = asRpcResult<ShellExecResponse>(raw)
          item?.settle?.(Boolean(r))

          if (!focused()) {
            return
          }

          if (!r) {
            return sys('error: invalid response: shell.exec')
          }

          const out = [r.stdout, r.stderr].filter(Boolean).join('\n').trim()

          if (out) {
            sys(out)
          }

          if (r.code !== 0 || !out) {
            sys(`exit ${r.code}`)
          }
        })
        .catch((e: Error) => {
          item?.settle?.(false)

          if (focused()) {
            sys(`error: ${describeShellExecError(e)}`)
          }
        })
        .finally(() => {
          if (focused()) {
            patchUiState({ busy: false, status: 'ready' })
          }
        })
    },
    [appendMessage, gw, sys]
  )

  // A `{!cmd}` that could not run refuses the whole submit: the model never receives a
  // placeholder such as `(error)` standing in for output the user expected (dokterdok N22). The
  // staged row settles as not accepted, so the input stays retained for Alt+K / an edit.
  const interpolate = useCallback(
    (text: string, matches: RegExpMatchArray[], then: (result: string) => void, destination: SubmissionDestination, item?: QueueItem) => {
      patchUiState({ status: 'interpolating…' })

      Promise.all(
        matches.map(m =>
          gw
            .request<ShellExecResponse>('shell.exec', { command: m[1], session_id: destination.sid })
            .then(raw => {
              const r = asRpcResult<ShellExecResponse>(raw)

              if (!r) {
                throw new Error(t('session.common.invalidResponse', 'shell.exec'))
              }

              return [r.stdout, r.stderr].filter(Boolean).join('\n').trim()
            })
        )
      ).then(
        results => then(spliceMatches(text, matches, results)),
        (error: unknown) => {
          item?.settle?.(false)

          if (isCurrentDestination(destination)) {
            sys(t('session.common.interpolationFailed', describeShellExecError(error)))
            patchUiState({ busy: false, status: 'ready' })
          }
        }
      )
    },
    [gw, sys]
  )

  // Text that reads as a shell command and goes to the model instead says so. A slash command's text never runs.
  const sayNotRun = useCallback(
    (text: string, chips: ComposerToken[] | undefined) => {
      const { command, markers, withheld } = readShell(text, chips ?? [])

      if (withheld) {
        sys(t('canonical.queue.pasteNotRun'))
      } else if (!chips && (command !== undefined || markers.length) && !looksLikeSlashCommand(text)) {
        sys(t('canonical.queue.untypedNotRun'))
      }
    },
    [sys]
  )

  const sendQueued = useCallback(
    (item: QueueItem) => {
      const { display, preparedText, text } = item
      const destination = item.destination ?? captureDestination()

      if (preparedText !== undefined) {
        return send(preparedText, true, display, value => value, { destination, queueItem: item, skipDetectDrop: true })
      }

      // As in a fresh submit: only what the user typed is read for shell, never a paste or an expansion.
      const chips = typedChips(item)
      const { command, markers } = readShell(display, chips)

      if (command !== undefined) {
        return shellExec(command, destination, item)
      }

      sayNotRun(display, chips)

      if (chips && markers.length) {
        patchUiState({ busy: true })

        return interpolate(
          display,
          markers,
          result => send(expandTokens(chips)(result), true, undefined, value => value, { destination, queueItem: item }),
          destination,
          item
        )
      }

      send(text, true, undefined, value => value, { destination, queueItem: item })
    },
    [interpolate, sayNotRun, send, shellExec]
  )

  // Honors `display.busy_input_mode` from config.yaml (CLI parity):
  //   - 'queue'     (legacy): append to queueRef; drains on busy → false
  //   - 'steer'     : inject into the current turn via session.steer; falls
  //                   back to queue when steer is rejected (no agent / no
  //                   tool window).
  //   - 'interrupt' (default): submit immediately; the backend redirects the
  //                   active model request (or safely steers after a tool),
  //                   with legacy interrupt + queue as its compatibility path.
  //
  // `opts.fallbackToFront` re-inserts at the queue head (queue-edit picks keep
  // their position); the mainline submit path appends.
  const handleBusyInput = useCallback(
    (item: QueueItem, opts: { fallbackToFront?: boolean; control?: BusyControl; saved?: () => void } = {}) => {
      const { destination, mode, executionGeneration } = opts.control ?? captureBusyControl()
      const chips = typedChips(item)
      const typed = chips && typedInput(chips)

      // A row that stays in the local queue says so when it is sent.
      if (gw.isCanonical || mode !== 'queue') {
        sayNotRun(item.display, chips)
      }

      const enqueueText = () => {
        if (opts.fallbackToFront) {
          composerActions.prependQueue(item, destination)
        } else {
          composerActions.enqueue(item.text, item.display, destination, item.attachments, typed)
        }
      }

      if (gw.isCanonical && mode !== 'queue') {
        const staged = item.settle ? item : composerActions.stage?.(item.text, item.display, destination, item.attachments, typed)

        if (!staged) { return }
        staged.controlMethod ??= mode === 'steer' ? 'session.steer' : 'session.redirect'
        staged.executionGeneration ??= executionGeneration
        staged.attachments ??= item.attachments

        return send(item.text, true, item.display, value => value, {
          destination, behindTurn: true, queueItem: staged, attachments: item.attachments })
      }

      if (mode === 'queue') {
        // Canonical authority: admit now so the input is crash-durable and in
        // every viewer's pending list; the server FIFO orders it behind the
        // running turn. Legacy gateways keep the renderer-side queue.
        if (gw.isCanonical) {
          return send(item.text, true, item.display, value => value, {
            destination, behindTurn: true, queueItem: item.settle ? item : undefined, attachments: item.attachments, typed })
        }

        return enqueueText()
      }

      if (item.settle) {
        item.queued = false
      }

      // The gateway owns the atomic redirect decision because it knows whether
      // the agent is in model generation, tool execution, or an older runtime.
      // Reuse the normal submit pipeline so the correction gets its user bubble
      // and file-drop interpolation exactly once.
      send(item.text, true, item.display, value => value, { destination, queueItem: item.settle ? item : undefined, attachments: item.attachments, typed, saved: opts.saved })
    },
    [composerActions, gw, sayNotRun, send]
  )

  const dispatchSubmission = useCallback(
    (input: string | QueueItem) => {
      if (typeof input !== 'string') {
        return sendQueued(input)
      }

      const full = input

      if (!full.trim()) {
        return
      }

      // An armed backtrack edit: a plain message rewinds to before the picked prompt and sends;
      // a slash or shell command disarms it (nothing cut) and runs as usual.
      const submissionTokens = [...composerRefs.tokensRef.current]
      const submission = prepareSubmission(full, submissionTokens)
      const { chips, typed } = typedDraft(full, submissionTokens, composerActions)

      // Expanded here, before clearIn() empties the tokens the async rewind would expand against;
      // the tokens ride along so a rewind that cuts nothing restores the draft whole.
      if (sendPendingRewind({ ...submission, data: !typed, tokens: submissionTokens }, getUiState().sid)) {
        // The sent row shows each chip and expands it from these bodies, as an ordinary submit's does.
        stagePastes(full, submission.text, submissionTokens)
        sayNotRun(full, chips)
        composerActions.pushHistory(full)
        composerActions.clearIn()

        return
      }

      const destination = captureDestination()

      // The composer is the only copy of a draft until the pending-input
      // journal holds it, so it is cleared after that first durable write and
      // kept — text and image tokens — when the write fails. A legacy gateway takes images by path: a
      // write that also sends calls `saved` in between, so an image cleared here is detached before the
      // send can attach the same file again.
      const journaled = <T,>(write: (saved: () => void) => T): { value: T } | undefined => {
        let cleared = false

        const clear = () => {
          if (!cleared) {
            cleared = true
            composerActions.clearIn()
          }
        }

        try {
          const value = write(() => gw.isCanonical || clear())
          clear()

          return { value }
        } catch (error) {
          sys(t('canonical.queue.notSavedDraftKept', (error as Error).message))
          patchUiState({ status: t('canonical.queue.statusInputNotSaved') })

          return undefined
        }
      }

      const live = getUiState()

      const unbound = isUnbound(live)
      const { command, editIdx, locked, refused, runsCommand } = readQueueEdit(full, chips, composerRefs, composerActions)

      if (runsCommand) {
        const slash = prepareSlashSubmission(full, submissionTokens)

        appendMessage({ kind: 'slash', role: 'system', text: slash.display })
        composerActions.pushHistory(full)

        const parsed = parseSlashCommand(full)

        if (parsed.name === 'queue' || parsed.name === 'q') {
          // The catalog advertises list/edit/rm/move/clear. Enqueueing those words
          // is what sent them to the model. Handle them before the slash handler.
          reportSlashCommand(gw, parsed.name, getUiState().sid)
          const plan = planQueueSlash(full, expandPasteTokens(submissionTokens))

          if (plan.kind === 'enqueue') {
            const preview = plan.display.slice(0, 50)

            const saved = journaled(() =>
              composerActions.enqueue(plan.text, plan.display, destination, submission.attachments, typed)
            )

            if (saved) {
              sys(`queued: "${preview}${plan.display.length > 50 ? '…' : ''}"`)
            }
          } else {
            composerActions.clearIn()
            sys(
              applyQueuePlan(plan, {
                items: composerRefs.queueRef.current,
                refresh: () => composerActions.setQueueEdit(null),
                removeAt: index => composerActions.removeQueue(index),
                rows: composerState.queuedDisplay,
                typed
              })
            )
          }
        } else {
          // Attachment commands capture the cleared composer's revision.
          composerActions.clearIn()
          // Image tokens are labels in the command; the descriptors and their
          // expander ride along so a skill/alias send still carries the image.
          slashRef.current(slash.command, {
            argument: typedArgument(full, chips),
            attachments: submission.attachments,
            expand: expandTokens(submissionTokens),
            unsaved: error => {
              // A row picked while the command ran owns the composer now.
              const kept =
                composerRefs.queueEditRef.current === null && composerActions.restoreDraft(full, submissionTokens, destination, !typed)

              sys(kept ? t('canonical.queue.notSavedDraftKept', error.message) : `error: ${error.message}`)
              patchUiState({ status: t('canonical.queue.statusInputNotSaved') })
            }
          })
        }

        return
      }

      if (command !== undefined) {
        composerActions.clearIn()

        return shellExec(command)
      }

      // The user row shows each chip and expands it from these payloads.
      stagePastes(full, submission.text, submissionTokens)

      if (unbound && editIdx === null) {
        composerActions.pushHistory(full)
        journaled(() =>
          composerActions.enqueue(submission.text, submission.display, destination, submission.attachments, typed))

        return
      }

      if (editIdx !== null) {
        // Already being sent, so it cannot change: the draft and the selection stay.
        if (locked) {
          return
        }

        if (refused) {
          return sys(t('canonical.queue.expansionNotEditable'))
        }

        // The selection goes with the draft (clearIn): a failed write keeps both, so Enter edits the row again.
        const picked = journaled(() => composerActions.takeQueue(editIdx, full, submissionTokens, !typed))?.value

        if (!picked) {
          return
        }

        // An edited authority row is admitted only after its original retires.
        // The edit belongs to the session it was made in: focus may move to
        // another (busy) session before the retirement resolves.
        const control = captureBusyControl()
        const editedWhileBusy = live.busy

        return void Promise.resolve(picked).then(item => {
          if (!item) {
            return
          }

          // No session to send it to yet: the edited row keeps its place and the drain sends it.
          if (unbound) {
            return composerActions.prependQueue(item, destination)
          }

          if (editedWhileBusy) {
            // 'interrupt' / 'steer' should reach the live turn instead of
            // silently going back to the queue.  handleBusyInput resolves
            // mode-specific behavior (interrupt-and-send, steer, or queue).
            if (control.mode === 'queue' && !gw.isCanonical) {
              return composerActions.prependQueue(item, control.destination)
            }

            return handleBusyInput(item, { fallbackToFront: true, control })
          }

          return sendQueued(item)
        })
      }

      composerActions.pushHistory(full)

      if (getUiState().busy) {
        return void journaled(saved =>
          handleBusyInput({
            ...queueItem(submission.text, submission.display), attachments: submission.attachments, ...typed }, { saved }))
      }

      sayNotRun(full, chips)
      const { markers } = readShell(full, chips)

      if (markers.length) {
        const staged = journaled(() =>
          composerActions.stage?.(submission.text, submission.display, destination, submission.attachments, typed))

        if (!staged) { return }
        patchUiState({ busy: true })
        const item = staged.value

        return interpolate(
          full,
          markers,
          text =>
            send(prepareSubmission(text, submissionTokens).text, true, text, value => value, {
              destination,
              queueItem: item, attachments: submission.attachments
            }),
          destination,
          item
        )
      }

      journaled(saved => send(submission.text, true, submission.display, value => value, {
        attachments: submission.attachments, saved, typed }))
    },
    [
      appendMessage,
      composerActions,
      composerRefs,
      composerState.queuedDisplay,
      gw,
      handleBusyInput,
      interpolate,
      sayNotRun,
      send,
      sendQueued,
      shellExec,
      slashRef,
      sys
    ]
  )

  const submit = useCallback(
    (value: string) => {
      if (composerState.completions.length) {
        const row = composerState.completions[composerState.compIdx]

        // A command typed in full (Ink's own, or any registry name, messaging-only ones too) runs as
        // typed: Enter must not swap it for the completer's top row (`/platform` -> `/platforms`).
        const next = completionToApplyOnSubmit(
          value,
          row?.text,
          composerState.compReplace,
          name => Boolean(findSlashCommand(name)) || isRegistrySlashCommand(name, $slashCatalog.get())
        )

        if (next !== null) {
          composerActions.markInserted(row!.text)

          return composerActions.setInput(next)
        }
      }

      if (!value.trim() && !composerRefs.inputBufRef.current.length) {
        // An image-only rewind has no text until its first chip lands.
        if (composerRefs.deferRestoreSubmit?.current?.(value)) {
          return
        }

        cancelPendingRewind(sys)
        const live = getUiState()
        const now = Date.now()
        const doubleTap = now - lastEmptyAt.current < DOUBLE_ENTER_MS
        lastEmptyAt.current = now

        if (doubleTap && live.busy && live.sid) {
          // Force-send: keep busy when a message is queued so the settle edge
          // drains it once (no race). Empty queue = plain Stop → 'ready'.
          const hasQueued = composerRefs.queueRef.current.length > 0
          // A confirmed admission has already left the local queue. Double Enter still
          // advances the owner's FIFO in that case, rather than stopping automation.
          const userStop = !hasQueued && !live.info?.pending_submissions?.some(row => row.status === 'queued')

          return turnController.interruptTurn({ appendMessage, gw, sid: live.sid, sys }, { keepBusy: hasQueued, userStop })
        }

        if (doubleTap && live.sid && composerRefs.queueRef.current.length) {
          const next = composerActions.dequeue(true)

          if (next) {
            composerActions.setQueueEdit(null)
            dispatchSubmission(next)
          }
        }

        return
      }

      lastEmptyAt.current = 0
      // An expanded paste goes out as a chip again: the transcript shows the
      // chip, the model gets the text as edited.
      value = composerActions.collapsePaste(value)

      if (value.endsWith('\\')) {
        composerActions.setInputBuf(prev => [...prev, value.slice(0, -1)])

        return composerActions.setInput('')
      }

      // Live, not rendered: the editor empties the buffer just before it submits the whole draft.
      const full = [...composerRefs.inputBufRef.current, value].join('\n')

      if (!disarmsRewind(full, composerActions.isRowData(full)) && composerRefs.deferRestoreSubmit?.current?.(value)) {
        return
      }

      dispatchSubmission(full)
    },
    [appendMessage, composerActions, composerRefs, composerState, dispatchSubmission, gw, sys]
  )

  submitRef.current = submit

  // Literal submission: route text straight to the prompt pipeline, skipping
  // slash-command routing, `!` shell dispatch, [[token]] expansion, and
  // $(...) interpolation. Startup `-q` queries use this — they're arbitrary
  // launcher/script text, and one-shot mode already treats them literally.
  const submitLiteral = useCallback(
    (value: string, attachments?: Array<{ path: string; mime: string }>) => {
      if (!value.trim()) {
        return
      }

      send(value, true, value, v => v, { skipDetectDrop: true, attachments })
    },
    [send]
  )

  return { dispatchSubmission, send, sendQueued, submit, submitLiteral }
}

export interface UseSubmissionOptions {
  appendMessage: (msg: Msg) => void
  composerActions: ComposerActions
  composerRefs: ComposerRefs
  composerState: ComposerState
  gw: GatewayClient
  setLastUserMsg: (value: string) => void
  slashRef: MutableRefObject<SlashHandler>
  submitRef: MutableRefObject<(value: string) => void>
  sys: (text: string) => void
}
