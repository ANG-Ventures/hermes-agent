import type { HistoryEntry } from '@hermes/shared/prompt-history'

import type { ComposerToken } from '../app/interfaces.js'
import { pasteTokenLabel } from '../lib/text.js'

import { expandTokens } from './attachments.js'
import { tokenChips } from './pasteExpand.js'

/**
 * A draft as input history keeps it: its full text, so every surface that reads the file can use it, and which
 * parts of a typed draft were pasted. An attachment cannot come back with the text, and without its chip the
 * text around it can read as another command, so such a draft is kept as text the user did not type.
 */
export function historyEntry(draft: string, tokens: ComposerToken[], typed: boolean): HistoryEntry {
  // Leading space stays: ` !x` went out as text, and `!x` would run.
  const display = draft.trimEnd()
  const chips = tokenChips(display, tokens)

  if (!typed || chips.some(({ token }) => token.kind !== 'paste')) {
    return { text: draft.slice(0, draft.length - draft.trimStart().length) + expandTokens(tokens)(draft) }
  }

  const pastes: Array<[number, number]> = []
  let text = ''
  let from = 0

  for (const { at, token } of chips) {
    text += display.slice(from, at)
    const start = text.length
    text += token.text ?? ''
    from = at + token.label.length

    if (text.length > start) {
      pastes.push([start, text.length])
    }
  }

  return { pastes, text: text + display.slice(from) }
}

/** The entry as the composer shows it, every paste a chip again; `chips` is undefined for text the user did not type. */
export function recalledEntry({ pastes, text }: HistoryEntry, taken: readonly ComposerToken[]) {
  if (!pastes) {
    return { chips: undefined, display: text }
  }

  const chips: ComposerToken[] = []
  let display = ''
  let from = 0

  for (const [start, end] of pastes) {
    const paste = text.slice(start, end)
    const used: { label: string }[] = [...taken, ...chips]
    let label = pasteTokenLabel(paste.split('\n').length, used)

    // The entry can hold a label as plain text: that one must not stand for the paste.
    while (text.includes(label)) {
      used.push({ label })
      label = pasteTokenLabel(paste.split('\n').length, used)
    }

    chips.push({ kind: 'paste', label, text: paste })
    display += text.slice(from, start) + label
    from = end
  }

  return { chips, display: display + text.slice(from) }
}
