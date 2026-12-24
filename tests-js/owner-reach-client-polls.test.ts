/**
 * Every request a client sends from a timer must be one `gateway.owner_reach` reads as automatic
 * (gateway/owner_reach_requests.py). One it misses counts as the owner being there, every few
 * seconds, so no unanswered question ever reaches him while a window is open.
 *
 * Reads the source of the desktop, web and TUI clients: from each timer it follows the functions
 * the callback names, inside the file and through its imports, to the gateway methods they send.
 * Class methods and stores reached only through a subscription are not followed. Reads sent on
 * connect are pinned by name in tests/gateway/test_owner_reach_clients.py.
 */
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'

import ts from 'typescript'
import { test } from 'vitest'

const ROOT = path.resolve(__dirname, '..')
const TREES = ['apps/desktop/src', 'apps/desktop/electron', 'apps/shared/src', 'web/src', 'ui-tui/src']
const NOT_SHIPPED = /\.(?:test|test-d|test-helpers|generated|d)\.|harness|\/fixtures\//
const MAX_DEPTH = 8

type Definitions = Map<string, ts.Node[]>
interface Source {
  file: ts.SourceFile
  imports: Map<string, { from: string; name: string }>
  definitions: Definitions
}

const read = (file: string) => fs.readFileSync(path.join(ROOT, file), 'utf8')

function gatewayMethods(): Set<string> {
  const contract = JSON.parse(read('apps/shared/src/gateway-contract.openrpc.json')) as Record<string, unknown>
  const lists = [contract.methods, contract['x-canonical-methods']] as { name: string }[][]

  return new Set(lists.flat().map(method => method.name))
}

function automaticMethods(): Set<string> {
  const source = read('gateway/owner_reach_requests.py')
  const always = /^AUTOMATIC = frozenset\(\{([\s\S]*?)\}\)/m.exec(source)?.[1]
  const sometimes = /^AUTOMATIC_WHEN[^=]*= \{([\s\S]*?)^\}/m.exec(source)?.[1]
  assert.ok(always && sometimes, 'the lists in gateway/owner_reach_requests.py moved')

  return new Set([
    ...[...always.matchAll(/"([^"]+)"/g)].map(match => match[1]),
    ...[...sometimes.matchAll(/^ {4}"([^"]+)":/gm)].map(match => match[1])
  ])
}

function resolveImport(from: string, specifier: string, files: ReadonlySet<string>): string | undefined {
  const base = specifier.startsWith('@/')
    ? `${from.split('/src/')[0]}/src/${specifier.slice(2)}`
    : specifier === '@hermes/shared'
      ? 'apps/shared/src/index'
      : specifier.startsWith('.')
        ? path.posix.join(path.posix.dirname(from), specifier)
        : undefined

  const stem = base?.replace(/\.[jt]sx?$/, '')

  return stem && ['.ts', '.tsx', '/index.ts', '/index.tsx'].map(end => stem + end).find(name => files.has(name))
}

const containsFunction = (node: ts.Node): boolean =>
  ts.isFunctionLike(node) || Boolean(ts.forEachChild(node, child => containsFunction(child) || undefined))

function load(name: string, files: ReadonlySet<string>): Source {
  const file = ts.createSourceFile(name, read(name), ts.ScriptTarget.Latest, true)
  const source: Source = { file, imports: new Map(), definitions: new Map() }

  const define = (id: string, node: ts.Node) =>
    source.definitions.set(id, [...(source.definitions.get(id) ?? []), node])

  const visit = (node: ts.Node) => {
    if ((ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) && node.moduleSpecifier) {
      const from = resolveImport(name, (node.moduleSpecifier as ts.StringLiteral).text, files)
      const names = ts.isImportDeclaration(node) ? node.importClause?.namedBindings : node.exportClause

      if (from && names && (ts.isNamedImports(names) || ts.isNamedExports(names))) {
        for (const item of names.elements) {
          source.imports.set(item.name.text, { from, name: (item.propertyName ?? item.name).text })
        }
      }
    } else if (ts.isFunctionDeclaration(node) && node.name) {
      define(node.name.text, node)
    } else if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer) {
      // `const x = await call(...)` holds an answer, not something a timer can run.
      if (!ts.isAwaitExpression(node.initializer) && containsFunction(node.initializer)) {define(node.name.text, node.initializer)}
    }

    ts.forEachChild(node, visit)
  }

  visit(file)

  return source
}

/** A method name that is sent: an argument of a call, or a `method:` field; never one that is compared. */
function isSent(node: ts.StringLiteralLike): boolean {
  let parent: ts.Node = node.parent

  while (ts.isConditionalExpression(parent) || ts.isParenthesizedExpression(parent) || ts.isAsExpression(parent)) {
    parent = parent.parent
  }

  return ts.isCallExpression(parent) || (ts.isPropertyAssignment(parent) && parent.name.getText() === 'method')
}

const isName = (node: ts.Identifier): boolean =>
  !(ts.isPropertyAccessExpression(node.parent) && node.parent.name === node) &&
  !(ts.isPropertyAssignment(node.parent) && node.parent.name === node) &&
  !ts.isTypeNode(node.parent)

const calledName = (call: ts.CallExpression): string =>
  ts.isIdentifier(call.expression)
    ? call.expression.text
    : ts.isPropertyAccessExpression(call.expression) ? call.expression.name.text : ''

const mentions = (node: ts.Node, name: string): boolean =>
  (ts.isIdentifier(node) && node.text === name) ||
  Boolean(ts.forEachChild(node, child => mentions(child, name) || undefined))

/** What runs on a timer: an interval's callback, a polled query, a function that re-arms itself. */
function timers(source: Source): ts.Node[] {
  const found: ts.Node[] = []

  const visit = (node: ts.Node) => {
    if (ts.isCallExpression(node) && ['setInterval', 'visiblePoll'].includes(calledName(node))) {
      found.push(...node.arguments)
    } else if (ts.isPropertyAssignment(node) && node.name.getText() === 'refetchInterval') {
      found.push(node.parent)
    }

    ts.forEachChild(node, visit)
  }

  visit(source.file)

  for (const [name, bodies] of source.definitions) {
    const rearms = (node: ts.Node): boolean =>
      (ts.isCallExpression(node) && calledName(node) === 'setTimeout' && mentions(node, name)) ||
      Boolean(ts.forEachChild(node, child => rearms(child) || undefined))

    found.push(...bodies.filter(rearms))
  }

  return found
}

function polledMethods(sources: ReadonlyMap<string, Source>, methods: ReadonlySet<string>): Map<string, string> {
  const polled = new Map<string, string>()

  const follow = (file: string, node: ts.Node, trail: string, depth: number, seen: Set<ts.Node>) => {
    const visit = (child: ts.Node) => {
      if (ts.isStringLiteralLike(child) && methods.has(child.text) && isSent(child)) {
        if (!polled.has(child.text)) {polled.set(child.text, trail)}
      } else if (ts.isIdentifier(child) && isName(child) && depth < MAX_DEPTH) {
        let at = file
        let name = child.text

        while (!sources.get(at)!.definitions.has(name) && sources.get(at)!.imports.has(name)) {
          ;({ from: at, name } = sources.get(at)!.imports.get(name)!)
        }

        for (const body of sources.get(at)!.definitions.get(name) ?? []) {
          if (!seen.has(body)) {
            seen.add(body)
            follow(at, body, `${trail} > ${name}`, depth + 1, seen)
          }
        }
      }

      ts.forEachChild(child, visit)
    }

    visit(node)
  }

  for (const [file, source] of sources) {
    for (const timer of timers(source)) {
      const line = source.file.getLineAndCharacterOfPosition(timer.getStart()).line + 1
      follow(file, timer, `${file}:${line}`, 0, new Set())
    }
  }

  return polled
}

test('a request a client sends from a timer never counts as the owner', { timeout: 120_000 }, () => {
  const listed = execFileSync('git', ['ls-files', ...TREES], { cwd: ROOT, encoding: 'utf8', maxBuffer: 1 << 26 })
  const files = new Set(listed.split('\n').filter(name => /\.tsx?$/.test(name) && !NOT_SHIPPED.test(name)))
  const sources = new Map([...files].map(name => [name, load(name, files)]))
  const polled = polledMethods(sources, gatewayMethods())

  // The scan still sees one poll of each client; without this an empty scan would pass.
  for (const known of ['subagent.roster', 'system.battery', 'pet.cells']) {
    assert.ok(polled.has(known), `the scan no longer finds the ${known} poll`)
  }

  const automatic = automaticMethods()
  const missed = [...polled].filter(([method]) => !automatic.has(method))

  assert.deepEqual(
    missed.map(([method, trail]) => `${method}: ${trail}`),
    [],
    'add each to gateway/owner_reach_requests.py'
  )
})
