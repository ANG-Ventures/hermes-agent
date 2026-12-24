import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { afterAll } from 'vitest'

// Runs before each test file's imports. @hermes/shared/prompt-history resolves HERMES_HOME once, at import, so a test that
// stubs the env in its own body still appended to the real ~/.hermes/.hermes_history (t_082408e1).
const home = mkdtempSync(join(tmpdir(), 'hermes-tui-test-home-'))

process.env.HERMES_HOME = home

afterAll(() => rmSync(home, { recursive: true, force: true }))
