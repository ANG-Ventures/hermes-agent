// The Hermes prompt history file (`<HERMES_HOME>/.hermes_history`, the classic CLI's format), with
// HERMES_HOME read once at import. An entry the user typed has a `# typed [[start,end],…]` line right above it,
// naming the parts of its text that came from a paste. The other readers of the file skip every `#` line.
import { appendFileSync, existsSync, mkdirSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

const MAX = 1000
const dir = process.env.HERMES_HOME ?? join(homedir(), '.hermes')
const file = join(dir, '.hermes_history')

const TYPED = '# typed '

export interface HistoryEntry {
  text: string
  /** The `[start, end)` parts of `text` that were pasted; undefined when nothing says the user typed the rest. */
  pastes?: Array<[number, number]>
}

let cache: HistoryEntry[] | null = null

/** A mark that does not fit its text is no mark: the entry is then not known to be typed. */
const readPastes = (mark: string | undefined, text: string): HistoryEntry['pastes'] => {
  try {
    const pastes: unknown = JSON.parse(mark ?? 'null')
    let from = 0

    const fits = (span: unknown) => {
      const [start, end] = Array.isArray(span) && span.length === 2 ? span : []
      const ok = Number.isInteger(start) && Number.isInteger(end) && from <= start && start < end && end <= text.length
      from = end

      return ok
    }

    return Array.isArray(pastes) && pastes.every(fits) ? pastes : undefined
  } catch {
    return undefined
  }
}

export function load() {
  if (cache) {
    return cache
  }

  try {
    if (!existsSync(file)) {
      cache = []

      return cache
    }

    const entries: HistoryEntry[] = []
    let current: string[] = []
    let mark: string | undefined

    const flush = () => {
      if (current.length) {
        const text = current.join('\n')
        const pastes = readPastes(mark, text)
        entries.push(pastes ? { pastes, text } : { text })
        current = []
      }
    }

    for (const line of readFileSync(file, 'utf8').split('\n')) {
      if (line.startsWith('+')) {
        current.push(line.slice(1))
      } else {
        flush()
        mark = line.startsWith(TYPED) ? line.slice(TYPED.length) : undefined
      }
    }

    flush()

    cache = entries.slice(-MAX)
  } catch {
    cache = []
  }

  return cache
}

export function append(entry: HistoryEntry) {
  if (!entry.text.trim()) {
    return
  }

  const items = load()
  const last = items.at(-1)
  const mark = entry.pastes && JSON.stringify(entry.pastes)

  if (last?.text === entry.text && (last.pastes && JSON.stringify(last.pastes)) === mark) {
    return
  }

  items.push(entry)

  if (items.length > MAX) {
    items.splice(0, items.length - MAX)
  }

  try {
    if (!existsSync(dir)) {
      mkdirSync(dir, { recursive: true })
    }

    const ts = new Date().toISOString().replace('T', ' ').replace('Z', '')

    const encoded = entry.text
      .split('\n')
      .map(l => `+${l}`)
      .join('\n')

    appendFileSync(file, `\n# ${ts}\n${mark ? `${TYPED}${mark}\n` : ''}${encoded}\n`)
  } catch {
    void 0
  }
}
