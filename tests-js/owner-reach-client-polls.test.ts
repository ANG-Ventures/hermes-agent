/**
 * Every request a client sends from a timer, on the session socket or as an HTTP POST, PUT, PATCH or
 * DELETE, must be one `gateway.owner_reach` reads as automatic (gateway/owner_reach_requests.py). One
 * it misses counts as the owner being there, every few seconds, so no unanswered question ever
 * reaches him while a window is open.
 *
 * Reads the source of the desktop, web and TUI clients: from each timer it follows the functions
 * the callback names, inside the file and through its imports, to the gateway methods they send and
 * the server's own routes they call. A function kept in an object (`{ prList: () => ... }`) counts for
 * HTTP only when code on the way there uses that name.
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

/** One path of the server: whether it answers a GET, and whether it answers anything else. */
interface Route {
  path: string
  pattern: RegExp
  reads: boolean
  changes: boolean
}

function serverRoutes(): Route[] {
  const listed = execFileSync('git', ['ls-files', 'hermes_cli/web_routers', 'hermes_cli/dashboard_auth/routes.py', 'hermes_cli/memory_oauth.py'], {
    cwd: ROOT,
    encoding: 'utf8'
  })

  const verbs = new Map<string, Set<string>>()

  for (const file of listed.split('\n').filter(name => name.endsWith('.py'))) {
    const source = read(file)
    const prefix = /APIRouter\(prefix="([^"]+)"/.exec(source)?.[1] ?? ''

    for (const [, verb, route] of source.matchAll(/^@\w+\.(get|post|put|patch|delete)\(\s*["']([^"']+)["']/gm)) {
      verbs.set(prefix + route, (verbs.get(prefix + route) ?? new Set()).add(verb))
    }
  }

  return [...verbs].map(([route, found]) => ({
    path: route,
    pattern: new RegExp(`^${route.replace(/[.+]/g, '\\$&').replace(/\{[^}]+\}/g, '[^/]+')}$`),
    reads: found.has('get'),
    changes: [...found].some(verb => verb !== 'get')
  }))
}

function automaticPath(): RegExp {
  const body = /^_AUTOMATIC_PATH = re\.compile\(([\s\S]*?)\)$/m.exec(read('gateway/owner_reach_requests.py'))?.[1]
  assert.ok(body, '_AUTOMATIC_PATH in gateway/owner_reach_requests.py moved')

  return new RegExp(`^(?:${[...body.matchAll(/r"([^"]*)"/g)].map(match => match[1]).join('')})$`)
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

/** The text of a string or template, each `${...}` read as one path segment. */
function textOf(node: ts.Node): string | undefined {
  if (ts.isStringLiteralLike(node)) {return node.text}

  return ts.isTemplateExpression(node)
    ? node.head.text + node.templateSpans.map(span => `x${span.literal.text}`).join('')
    : undefined
}

const pathIn = (text: string): string | undefined => /\/api\/[^?#\s]*/.exec(text)?.[0]

/** The request around a path names a method other than GET. */
function namesChangingVerb(node: ts.Node): boolean {
  let around: ts.Node = node

  while (!ts.isCallExpression(around) && !ts.isFunctionLike(around) && around.parent) {around = around.parent}

  return /\bmethod:[^,}]*['"](?:POST|PUT|PATCH|DELETE)['"]/.test(around.getText())
}

/** `post('review/x')` where `post = route => call(`/api/git/${route}`)`: the whole path. */
function pathThroughHelper(node: ts.Node, source: Source): string | undefined {
  const call = node.parent

  if (!ts.isStringLiteralLike(node) || !ts.isCallExpression(call) || call.arguments[0] !== node) {return undefined}

  let found: string | undefined

  const visit = (child: ts.Node) => {
    if (ts.isTemplateExpression(child) && child.head.text.startsWith('/api/')) {found ??= child.head.text + node.text}
    ts.forEachChild(child, visit)
  }

  source.definitions.get(calledName(call))?.forEach(visit)

  return found
}

function changingRoute(node: ts.Node, source: Source, routes: readonly Route[]): string | undefined {
  const text = textOf(node)
  const sent = text === undefined ? undefined : pathIn(text) ?? pathThroughHelper(node, source)
  if (!sent) {return undefined}

  const route = routes.find(({ path }) => path === sent) ?? routes.find(({ pattern }) => pattern.test(sent))

  return route?.changes && (!route.reads || namesChangingVerb(node)) ? route.path : undefined
}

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

interface Polled {
  methods: Map<string, string>
  routes: Map<string, string>
}

function polledRequests(sources: ReadonlyMap<string, Source>, methods: ReadonlySet<string>, routes: readonly Route[]): Polled {
  const polled = new Map<string, string>()
  const polledRoutes = new Map<string, string>()

  const usedNames = (node: ts.Node, names: Set<string>): Set<string> => {
    if (ts.isPropertyAccessExpression(node)) {names.add(node.name.text)}
    ts.forEachChild(node, child => void usedNames(child, names))

    return names
  }

  const followRoutes = (file: string, node: ts.Node, trail: string, depth: number, seen: Set<string>, above: ReadonlySet<string>) => {
    const used = usedNames(node, new Set(above))

    const visit = (child: ts.Node) => {
      const named = (ts.isPropertyAssignment(child) && ts.isFunctionLike(child.initializer)) || ts.isMethodDeclaration(child)

      if (named && ts.isObjectLiteralExpression(child.parent) && node !== child.parent.parent && !used.has(child.name!.getText())) {return}

      const route = changingRoute(child, sources.get(file)!, routes)

      if (route && !polledRoutes.has(route)) {polledRoutes.set(route, trail)}

      if (ts.isIdentifier(child) && isName(child) && depth < MAX_DEPTH) {
        const { at, name, bodies } = definitionsOf(file, child.text)

        for (const body of bodies) {
          const key = `${at}:${body.pos}:${[...used].sort().join()}`

          if (!seen.has(key)) {
            seen.add(key)
            followRoutes(at, body, `${trail} > ${name}`, depth + 1, seen, used)
          }
        }
      }

      ts.forEachChild(child, visit)
    }

    visit(node)
  }

  const definitionsOf = (file: string, text: string) => {
    let at = file
    let name = text

    while (!sources.get(at)!.definitions.has(name) && sources.get(at)!.imports.has(name)) {
      ;({ from: at, name } = sources.get(at)!.imports.get(name)!)
    }

    return { at, name, bodies: sources.get(at)!.definitions.get(name) ?? [] }
  }

  const follow = (file: string, node: ts.Node, trail: string, depth: number, seen: Set<ts.Node>) => {
    const visit = (child: ts.Node) => {
      if (ts.isStringLiteralLike(child) && methods.has(child.text) && isSent(child)) {
        if (!polled.has(child.text)) {polled.set(child.text, trail)}
      } else if (ts.isIdentifier(child) && isName(child) && depth < MAX_DEPTH) {
        const { at, name, bodies } = definitionsOf(file, child.text)

        for (const body of bodies) {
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
      followRoutes(file, timer, `${file}:${line}`, 0, new Set(), new Set())
    }
  }

  return { methods: polled, routes: polledRoutes }
}

test('a request a client sends from a timer never counts as the owner', { timeout: 120_000 }, () => {
  const listed = execFileSync('git', ['ls-files', ...TREES], { cwd: ROOT, encoding: 'utf8', maxBuffer: 1 << 26 })
  const files = new Set(listed.split('\n').filter(name => /\.tsx?$/.test(name) && !NOT_SHIPPED.test(name)))
  const sources = new Map([...files].map(name => [name, load(name, files)]))
  const { methods: polled, routes } = polledRequests(sources, gatewayMethods(), serverRoutes())

  // The scan still sees one poll of each client; without this an empty scan would pass.
  for (const known of ['subagent.roster', 'system.battery', 'pet.cells']) {
    assert.ok(polled.has(known), `the scan no longer finds the ${known} poll`)
  }

  assert.ok(routes.has('/api/git/review/pr-list'), 'the scan no longer finds the pull request poll')

  const automatic = automaticMethods()
  const missed = [...polled].filter(([method]) => !automatic.has(method))

  const byItself = automaticPath()
  const missedRoutes = [...routes].filter(([route]) => !byItself.test(route.replace(/\{[^}]+\}/g, 'x')))

  assert.deepEqual(
    [...missed, ...missedRoutes].map(([request, trail]) => `${request}: ${trail}`),
    [],
    'add each to gateway/owner_reach_requests.py'
  )
})
