export const PASTE_SNIPPET_RE = /\[\[[^\n]*?\]\]/g

/**
 * Matches exactly these chips' labels, longest first. Whoever holds the tokens looks for their labels, not for
 * the `[[ … ]]` shape: a label can hold `]]` (a file's name), and `[[` can be typed before one on the same line.
 */
export const chipLabelRe = (chips: readonly { label: string }[], lead = '') => {
  const labels = [...new Set(chips.map(chip => chip.label))].sort((a, b) => b.length - a.length)

  return new RegExp(labels.length ? `${lead}(?:${labels.map(label => label.replace(/[\\^$.*+?()[\]{}|]/g, '\\$&')).join('|')})` : '(?!)', 'g')
}
