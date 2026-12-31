import { existsSync, readFileSync } from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { join } from 'node:path'

import { append } from '@hermes/shared/prompt-history'
import { expect, it } from 'vitest'

it('a test that submits input writes a temporary history file, never the real one', () => {
  const home = process.env.HERMES_HOME ?? join(homedir(), '.hermes')

  // checked before the append, so a run without vitest.setup.ts fails here and writes nothing
  expect(home.startsWith(join(tmpdir(), 'hermes-tui-test-home-'))).toBe(true)
  append({ text: '/image /valid.png' })
  expect(existsSync(join(home, '.hermes_history'))).toBe(true)
  expect(readFileSync(join(home, '.hermes_history'), 'utf8')).toContain('+/image /valid.png')
})
