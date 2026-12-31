import { describe, expect, it } from 'vitest'

import type { ComposerToken } from '../app/interfaces.js'
import { prepareSubmission, readShell } from '../app/useSubmission.js'

describe('prepareSubmission', () => {
  it('keeps the collapsed paste for display and expands the model payload', () => {
    const label = '[[ first.. [3 lines] .. last ]]'
    const tokens: ComposerToken[] = [{ kind: 'paste', label, text: 'first\nmiddle\nlast' }]

    expect(prepareSubmission(`review this: ${label}`, tokens)).toEqual({
      attachments: [],
      display: `review this: ${label}`,
      text: 'review this: first\nmiddle\nlast'
    })
  })

  it('does not execute interpolation syntax hidden inside pasted content', () => {
    const label = '[[ copied log [1 lines] ]]'
    const tokens: ComposerToken[] = [{ kind: 'paste', label, text: 'untrusted {!touch /tmp/pwned}' }]
    const submission = prepareSubmission(label, tokens)

    expect(readShell(submission.display, tokens).markers).toEqual([])
    expect(submission.text).toContain('{!touch /tmp/pwned}')
  })
})

describe('visible interpolation combined with a collapsed paste', () => {
  it('routes to interpolation when {!...} is visible in the composer alongside a paste token', () => {
    const label = '[[ log [2 lines] ]]'

    const { markers } = readShell(`show {!date} for ${label}`, [{ kind: 'paste', label, text: 'one\ntwo' }])

    expect(markers.map(([, command]) => command)).toEqual(['date'])
  })

  it('blanks a label that holds another chip\'s label whole', () => {
    const inner = '[[ a [2 lines] ]]'
    const outer = `[[ {!echo x} ${inner}`
    const tokens: ComposerToken[] = [inner, outer].map(label => ({ kind: 'paste', label, text: 'body' }))

    expect(readShell(`${inner} ${outer}`, tokens)).toMatchObject({ markers: [], withheld: false })
  })
})
