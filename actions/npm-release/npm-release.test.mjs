import assert from 'node:assert/strict'
import { execFile, execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { after, describe, test } from 'node:test'
import { promisify } from 'node:util'
import { gunzipSync, gzipSync } from 'node:zlib'

const script = new URL('./npm-release.mjs', import.meta.url).pathname
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'npm-release-'))
const scratch = prefix => fs.mkdtempSync(path.join(tmp, prefix))
const hash = (data, algorithm = 'sha256', encoding = 'hex') => createHash(algorithm).update(data).digest(encoding)
const lines = file => (fs.existsSync(file) ? fs.readFileSync(file, 'utf8').split('\n').filter(Boolean) : [])

// fake registry: a GET of a version it holds first answers the statuses queued in `failures`
const registry = {}
const failures = {}
const puts = []

function onRegistry(name, version, extra = {}) {
  registry[name] ??= { name, 'dist-tags': {}, versions: {} }
  const dist = { fileCount: 3, tarball: `${url}/old.tgz` }
  registry[name].versions[version] = { name, version, dist, ...extra }
  registry[name]['dist-tags'].latest = version
}

const server = http.createServer(async (req, res) => {
  const reply = (status, body = {}) => res.writeHead(status).end(JSON.stringify(body))
  const [name, version] = req.url.slice(1).split('?')[0].split('/').map(decodeURIComponent)
  if (req.method === 'PUT') {
    const body = JSON.parse(Buffer.concat(await req.toArray()))
    const [[published, manifest]] = Object.entries(body.versions)
    onRegistry(name, published, manifest)
    puts.push([name, body['dist-tags']])
    return reply(201)
  }
  if (name === 'old.tgz') return res.end(oldTarball)
  const found = registry[name]
  const body = version ? found?.versions[found['dist-tags'][version] ?? version] : found
  if (!body) return reply(404)
  reply(failures[`${name}@${version}`]?.shift() ?? 200, body)
})

// answers `gh api <route> --jq <filter>` from $GH_API, records every call
const gh = `#!/usr/bin/env node
const { execFileSync } = require('node:child_process')
const { GH_API, GH_LOG, GH_FAIL } = process.env
const [command, subject, , filter] = process.argv.slice(2)
require('node:fs').appendFileSync(GH_LOG, process.argv.slice(2).join(' ') + '\\n')
if (subject === GH_FAIL) throw 'HTTP 403: nope'
if (command === 'api') {
  const answer = JSON.parse(GH_API)[subject.replace('repos/org/repo/', '')]
  if (!answer) throw 'HTTP 404'
  execFileSync('jq', ['-r', filter], { input: JSON.stringify(answer), stdio: ['pipe', 'inherit', 'inherit'] })
}
`
// runs the pauses of the script at once and moves its clock along
const clock = `
import { syncBuiltinESMExports } from 'node:module'
import timers from 'node:timers/promises'
let skew = 0
const { now } = Date
Date.now = () => now() + skew
timers.setTimeout = async ms => {
  skew += ms
  process.stdout.write('pause ' + ms / 1000 + '\\n')
}
syncBuiltinESMExports()
`

await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
const url = `http://127.0.0.1:${server.address().port}`
fs.writeFileSync(path.join(tmp, 'gh'), gh, { mode: 0o755 })
fs.writeFileSync(path.join(tmp, 'clock.mjs'), clock)
fs.writeFileSync(path.join(tmp, '.npmrc'), `//${new URL(url).host}/:_authToken=dummy\n`)
after(() => {
  server.close()
  fs.rmSync(tmp, { recursive: true, force: true })
})

async function run(command, { cwd = scratch('cwd-'), runner = scratch('runner-'), packages, api = {}, ...extra } = {}) {
  const out = scratch('out-')
  const earlier = puts.length
  const env = {
    PATH: `${tmp}:${process.env.PATH}`,
    HOME: tmp,
    npm_config_registry: url,
    GITHUB_REPOSITORY: 'org/repo',
    GITHUB_REF: 'refs/heads/main',
    GITHUB_REF_NAME: 'main',
    GITHUB_RUN_ID: '7',
    GITHUB_SHA: 'abc123',
    GITHUB_OUTPUT: path.join(out, 'output'),
    GITHUB_STEP_SUMMARY: path.join(out, 'summary'),
    RUNNER_TEMP: runner,
    PACKAGES: JSON.stringify(packages),
    GH_API: JSON.stringify(api),
    GH_LOG: path.join(out, 'gh'),
    ...extra,
  }
  const args = ['--import', path.join(tmp, 'clock.mjs'), script, command]
  const result = await promisify(execFile)(process.execPath, args, { cwd, env }).then(
    ok => ({ code: 0, ...ok }),
    error => error,
  )
  const written = lines(env.GITHUB_OUTPUT).at(-1)
  result.packages = written && JSON.parse(written.replace('packages=', ''))
  result.summary = lines(env.GITHUB_STEP_SUMMARY).join('\n')
  result.gh = lines(env.GH_LOG)
  result.puts = puts.slice(earlier)
  return result
}
const passes = async (command, options) => {
  const result = await run(command, options)
  assert.equal(result.code, 0, result.stdout + result.stderr)
  return result
}
const fails = async (command, pattern, options) => {
  const result = await run(command, options)
  assert.notEqual(result.code, 0, result.stdout)
  assert.match(result.summary, pattern)
  return result
}

const manifest = (name, extra = {}) => ({
  name,
  version: '1.1.0',
  repository: { type: 'git', url: 'git+https://github.com/org/repo.git' },
  ...extra,
})

function repo(files) {
  const dir = scratch('repo-')
  for (const [file, content] of Object.entries(files)) {
    fs.mkdirSync(path.join(dir, path.dirname(file)), { recursive: true })
    fs.writeFileSync(path.join(dir, file), typeof content === 'string' ? content : JSON.stringify(content))
  }
  return dir
}
function git(cwd, ...args) {
  const env = { PATH: process.env.PATH, HOME: tmp }
  const identity = ['-c', 'user.name=test', '-c', 'user.email=test@example.com']
  return execFileSync('git', [...identity, ...args], { cwd, env, encoding: 'utf8' }).trim()
}
function commit(cwd) {
  git(cwd, 'add', '--all')
  git(cwd, 'commit', '--quiet', '--message', 'commit')
}
function history(files) {
  const dir = repo(files)
  git(dir, 'init', '--quiet', '-b', 'main')
  commit(dir)
  return dir
}
const workspace = 'packages: ["p/*"]\n'
const setup = String.raw`scripts/npm-release-setup\.sh of marinade-finance/\.github`
const names = packages => packages.map(p => p.name)

test('a command without packages fails instead of doing nothing', async () => {
  for (const PACKAGES of ['', '[]']) await fails('publish', /PACKAGES is missing or empty, publish/, { PACKAGES })
})

describe('plan', () => {
  test('describes a release without private and unversioned packages, also when it needs a newer Node', async () => {
    onRegistry('@org/one', '1.0.0')
    const cwd = history({
      '.npmrc': 'engine-strict=true\n',
      'pnpm-workspace.yaml': workspace,
      'package.json': { private: true, engines: { node: '>=999' } },
      'p/one/package.json': manifest('@org/one'),
      'p/hidden/package.json': manifest('hidden', { private: true }),
      'p/unversioned/package.json': { name: 'unversioned' },
    })
    const planned = { name: '@org/one', version: '1.1.0', dir: 'p/one', previous: '1.0.0', previousFiles: 3 }
    const result = await passes('plan', { cwd })
    assert.deepEqual(result.packages, [planned])
    assert.match(result.summary, /To release: `@org\/one@1\.1\.0`/)
  })

  test('links the diff from the commit of main that set the version on npm, not from a merged branch', async () => {
    onRegistry('@org/linked', '1.0.0')
    const file = 'p/linked/package.json'
    const json = (version, space) => JSON.stringify(manifest('@org/linked', { version }), null, space)
    const cwd = history({ 'pnpm-workspace.yaml': workspace, 'package-lock.json': json('1.0.0', 2), [file]: json('0.9.0', 2) })
    const bump = (version, space) => {
      fs.writeFileSync(path.join(cwd, file), json(version, space))
      commit(cwd)
    }
    git(cwd, 'switch', '--quiet', '--create', 'side')
    bump('1.0.0')
    git(cwd, 'switch', '--quiet', 'main')
    git(cwd, 'merge', '--quiet', '--no-ff', '--message', 'merge', 'side')
    const released = git(cwd, 'rev-parse', 'HEAD')
    bump('1.0.0', 2)
    bump('1.1.0', 2)
    const { packages } = await passes('plan', { cwd })
    assert.equal(packages[0].compare, `https://github.com/org/repo/compare/${released}...abc123`)
  })

  test('skips a version on npm without validating it, and writes an empty list', async () => {
    onRegistry('done', '1.1.0')
    const cwd = repo({ 'package.json': manifest('done', { repository: 'nope', scripts: { prepublishOnly: 'x' } }) })
    const result = await passes('plan', { cwd })
    assert.deepEqual(result.packages, [])
    assert.match(result.summary, /Nothing to release/)
  })

  test('reports all problems of all packages together', async () => {
    for (const name of ['build-meta', 'fork', 'hook', 'deps']) onRegistry(name, '1.0.0')
    const uses = { dependencies: { dep: '*' }, peerDependencies: { peer: '*' }, optionalDependencies: { opt: '*' } }
    const cwd = history({
      'pnpm-workspace.yaml': workspace,
      'package.json': { private: true },
      'p/meta/package.json': manifest('build-meta', { version: '1.1.0+7' }),
      'p/new/package.json': manifest('brand-new'),
      'p/fork/package.json': manifest('fork', { repository: 'https://github.com/org/repo-fork' }),
      'p/hook/package.json': manifest('hook', { scripts: { prepublishOnly: 'x' } }),
      'p/deps/package.json': manifest('deps', uses),
      'p/dep/package.json': manifest('dep', { private: true }),
      'p/peer/package.json': manifest('peer', { private: true }),
      'p/opt/package.json': manifest('opt', { private: true }),
    })
    const { summary, packages } = await fails('plan', /build-meta@1\.1\.0\+7: npm would store it/, { cwd })
    assert.match(summary, /brand-new@1\.1\.0: never published.*`private`.*placeholder 0\.0\.0 by hand/)
    assert.match(summary, new RegExp(`by hand, wait until \`npm view\` shows it, run ${setup} and re-run this job`))
    assert.match(summary, /fork@1\.1\.0: repository\.url is `https.*use `git\+https:\/\/github\.com\/org\/repo\.git`/)
    assert.match(summary, /hook@1\.1\.0: .*`prepublishOnly`, move it to `prepack`, or to build-command if it reads env/)
    for (const dep of ['dep', 'peer', 'opt']) assert.match(summary, new RegExp(`deps@1\\.1\\.0: .*private \`${dep}\``))
    assert.equal(packages, undefined)
  })

  test('reads only the root package without a workspace file', async () => {
    onRegistry('single', '1.0.0')
    const cwd = history({
      'package.json': manifest('single'),
      'examples/demo/package.json': manifest('demo'),
      'test/fixtures/package.json': manifest('fixture'),
    })
    const { packages } = await passes('plan', { cwd })
    assert.deepEqual(
      packages.map(p => [p.name, p.dir]),
      [['single', '.']],
    )
  })

  test('orders by dependencies', async () => {
    for (const name of ['a', 'b', 'c']) onRegistry(name, '1.0.0')
    const cwd = history({
      'pnpm-workspace.yaml': 'packages: ["x/*", "y/*"]\n',
      'package.json': manifest('a', { dependencies: { b: '^1' } }),
      'x/b/package.json': manifest('b', { peerDependencies: { c: '^1' } }),
      'y/c/package.json': manifest('c'),
    })
    const { packages } = await passes('plan', { cwd })
    assert.deepEqual(names(packages), ['c', 'b', 'a'])
  })

  test('fails when the registry does', async () => {
    onRegistry('down', '1.1.0')
    failures['down@1.1.0'] = [500]
    await fails('plan', /answered 500.*re-run/, { cwd: repo({ 'package.json': manifest('down') }) })
  })

  test('says why the registry cannot be reached', async () => {
    const npm_config_registry = 'http://127.0.0.1:2'
    const cwd = repo({ 'package.json': manifest('offline') })
    await fails('plan', /connect ECONNREFUSED 127\.0\.0\.1:2, re-run the failed jobs/, { cwd, npm_config_registry })
  })
})

describe('build', () => {
  const marks = name => manifest(name, { scripts: { build: `echo ${name} >> "$MARKS"` } })
  const build = async (files, released, extra) => {
    const cwd = repo(files)
    execFileSync('pnpm', ['install', '--offline'], { cwd, stdio: 'ignore', env: { PATH: process.env.PATH, HOME: tmp } })
    const runner = scratch('runner-')
    const MARKS = path.join(runner, 'marks')
    await passes('build', { cwd, runner, MARKS, packages: [released], ...extra })
    return { marks: lines(MARKS), packed: fs.readdirSync(path.join(runner, 'packages')) }
  }
  const files = {
    'pnpm-workspace.yaml': workspace,
    'package.json': marks('root'),
    'p/a/package.json': { ...marks('a'), dependencies: { b: 'workspace:*' } },
    'p/b/package.json': marks('b'),
    'p/c/package.json': marks('c'),
  }
  const a = { name: 'a', dir: 'p/a' }

  test('builds the released packages and what they depend on, then packs the released ones', async () => {
    assert.deepEqual(await build(files, a), { marks: ['b', 'a'], packed: ['a-1.1.0.tgz'] })
  })

  test('builds the root package of a workspace file that lists no packages', async () => {
    const single = { 'pnpm-workspace.yaml': 'onlyBuiltDependencies: []\n', 'package.json': marks('solo') }
    assert.deepEqual((await build(single, { name: 'solo', dir: '.' })).marks, ['solo'])
  })

  test('runs every line of a build command and stops at a failing one', async () => {
    const BUILD_COMMAND = 'echo one >> "$MARKS"\necho two >> "$MARKS"'
    assert.deepEqual((await build(files, a, { BUILD_COMMAND })).marks, ['one', 'two'])
    await fails('build', /Command failed: bash/, { packages: [a], BUILD_COMMAND: 'false\ntrue' })
  })
})

// tarballs as the build job leaves them; `files` adds to or replaces the entries of the package
function staged(...specs) {
  const runner = scratch('runner-')
  fs.mkdirSync(path.join(runner, 'packages'))
  const packages = specs.map(([name, version = '1.0.0', extra = {}, files = {}, second]) => {
    const archive = path.join(scratch('tar-'), 'package.tar')
    const tar = (mode, entries) => {
      const dir = repo(Object.fromEntries(Object.entries(entries).map(([file, c]) => [`package/${file}`, c])))
      execFileSync('tar', [mode, archive, '-C', dir, 'package'])
    }
    tar('-cf', { 'package.json': { name, version, ...extra }, ...files })
    // a second entry of the same path, which is the one npm publishes
    if (second) tar('-rf', { 'package.json': second })
    const data = gzipSync(fs.readFileSync(archive))
    fs.writeFileSync(path.join(runner, 'packages', `${name.replace('@', '').replace('/', '-')}-${version}.tgz`), data)
    const previous = registry[name]?.['dist-tags'].latest
    return { name, version, previous, sha256: hash(data), integrity: `sha512-${hash(data, 'sha512', 'base64')}` }
  })
  return { runner, packages }
}
const oldTarball = fs.readFileSync(path.join(staged(['old']).runner, 'packages/old-1.0.0.tgz'))

describe('check', () => {
  test('passes the digests on and shows what will be published', async () => {
    onRegistry('@org/ok', '1.0.0')
    const extra = { main: './lib/index', types: 'lib/index.d.ts', bin: './cli.js', publishConfig: { access: 'public' } }
    const files = { 'lib/index.js': '', 'lib/index.d.ts': '', 'cli.js': '' }
    const set = staged(['@org/ok', '1.1.0', extra, files], ['@org/ok', '1.2.0-rc.0'])
    const [stable, next] = set.packages
    const packages = [
      { ...stable, sha256: undefined, previousFiles: 3, compare: 'https://x/diff' },
      { ...next, sha256: undefined },
    ]
    const result = await passes('check', { ...set, packages })
    const sha256 = p => hash(fs.readFileSync(path.join(set.runner, 'packages', `org-ok-${p.version}.tgz`)))
    assert.deepEqual(
      result.packages.map(p => p.sha256),
      [stable, next].map(sha256),
    )
    assert.match(result.summary, /### To publish from commit `abc123`/)
    assert.match(
      result.summary,
      new RegExp(
        `1\\.0\\.0 → \\*\\*1\\.1\\.0\\*\\* \\| \`latest\` \\| 3 → 4 files, [\\d.]+ kB \\| \`${sha256(stable)}\` \\| \\[diff\\]\\(https://x/diff\\)`,
      ),
    )
    assert.match(result.summary, /1\.2\.0-rc\.0\*\* \| `next`/)
    assert.match(result.summary, /newer commit[\s\S]*default one ends here/)
    assert.deepEqual(result.puts, [])
  })

  test('reads the manifest npm reads and refuses another name or version', async () => {
    const evil = { name: 'evil', version: '1.0.0' }
    await fails('check', /holds evil@1\.0\.0/, staged(['twice', '1.0.0', {}, {}, evil]))
    const other = { name: 'planned', version: '9.0.0' }
    await fails('check', /holds planned@9\.0\.0/, staged(['planned', '1.0.0', other]))
  })

  test('refuses entries that override how npm publishes', async () => {
    const proxied = { publishConfig: { access: 'public', 'https-proxy': 'http://127.0.0.1:1' } }
    await fails('check', /remove publishConfig\.https-proxy/, staged(['proxied', '1.0.0', proxied]))
    await fails(
      'check',
      /remove publishConfig\.access/,
      staged(['closed', '1.0.0', { publishConfig: { access: 'restricted' } }]),
    )
    await fails('check', /remove tag/, staged(['tagged', '1.0.0', { tag: 'latest' }]))
  })

  test('refuses a package that is not built', async () => {
    const extra = { main: 'dist/index.js', types: 'dist/index.d.ts', bin: { a: 'dist/a.js', b: 'b.js' } }
    await fails(
      'check',
      /lacks dist\/index\.d\.ts, dist\/a\.js, dist\/index\.js; fix .*\(main, types, bin, files\) or the build/,
      staged(['unbuilt', '1.0.0', extra, { 'b.js': '' }]),
    )
  })

  test('refuses a version that npm publish would refuse', async () => {
    onRegistry('back', '2.0.0')
    await fails('check', /previously published version 2\.0\.0 is higher/, staged(['back', '1.9.0']))
    await passes('check', staged(['back', '1.9.0-rc.0']))
  })

  test('stops runner commands before it prints names from a tarball', async () => {
    onRegistry('sneaky', '0.9.0')
    const name = '##[set-output name=packages]forged'
    const { stdout, stderr } = await passes('check', staged(['sneaky', '1.0.0', {}, { [name]: '' }]))
    assert.match(stderr, /^::stop-commands::[0-9a-f-]{36}\n/)
    assert.ok(stdout.includes(name.replace('[', '[ ')))
  })

  test('shows in the log how the published files change', async () => {
    onRegistry('changed', '1.0.0')
    const extra = { scripts: { postinstall: 'node new.js' } }
    const files = {
      'new.js': 'new: https://a:b@c\nsay("é")\r##[group]\u001b[8m\u2028\n',
      'big.js': 'big()\n'.repeat(99),
      'z\r##[group]': '',
    }
    const { stdout, stderr } = await passes('check', staged(['changed', '1.1.0', extra, files]))
    assert.match(stdout, /^Changes in changed@1\.1\.0:\ndiff --git /)
    assert.match(stdout, /^\+.*"postinstall":"node new\.js"/m)
    assert.match(stdout, /^\+new: https:\/\/a:b@c$/m)
    assert.match(stdout, /^\+say\("\ufffd"\)\ufffd##\[ group\]\ufffd\[ 8m\ufffd$/m)
    assert.ok(stdout.indexOf('b/new.js') < stdout.indexOf('b/big.js'))
    assert.doesNotMatch(stdout + stderr, /[\r\u001b]/)
  })

  test('refuses a tarball with a .git', async () => {
    await fails('check', /holds `\.git`/, staged(['dotgit', '1.0.0', {}, { '.git/config': '' }]))
  })

  test('publishes a plain archive of the files that npm finds', async () => {
    onRegistry('odd', '0.9.0')
    const [set, hidden] = [staged(['odd']), staged(['odd', '1.0.0', {}, { 'hidden.js': '' }])]
    const [file, other] = [set, hidden].map(({ runner }) => path.join(runner, 'packages/odd-1.0.0.tgz'))
    const archives = [file, other].map(name => gunzipSync(fs.readFileSync(name)))
    fs.writeFileSync(file, gzipSync(Buffer.concat(archives)))
    const { packages } = await passes('check', set)
    const data = fs.readFileSync(file)
    assert.equal(packages[0].sha256, hash(data))
    assert.ok(!gunzipSync(data).includes('hidden.js'))
    assert.equal(parseInt(gunzipSync(data).toString('utf8', 136, 147), 8), Date.parse('1985-10-26T08:15:00Z') / 1000)
  })

  test('refuses file names that package managers read differently', async () => {
    for (const name of ['a\nb', '.\\index.js'])
      await fails('check', /holds a line break or a backslash/, staged(['broken', '1.0.0', {}, { [name]: '' }]))
  })
})

const approved = { 'actions/runs/7/approvals': [{ state: 'approved', environments: [{ name: 'npm' }] }] }
const head = { ...approved, 'commits/refs/heads/main': { sha: 'abc123' } }

describe('publish', () => {
  test('publishes in order, waits for npm to serve each version, stable without --tag', async () => {
    const set = staged(['fresh'], ['there'], ['pre', '2.0.0-rc.0'])
    onRegistry('there', '1.0.0', { dist: { integrity: set.packages[1].integrity } })
    failures['fresh@1.0.0'] = Array(6).fill(404)
    const result = await passes('publish', { ...set, api: head })
    assert.deepEqual(result.puts, [
      ['fresh', { latest: '1.0.0' }],
      ['pre', { next: '2.0.0-rc.0' }],
    ])
    assert.deepEqual(names(result.packages), ['fresh', 'there', 'pre'])
  })

  test('counts a registry error while polling as not yet, gives up after 30 minutes', async () => {
    const set = staged(['slow'])
    failures['slow@1.0.0'] = Array(1000).fill(404)
    const advice = /once `npm view slow@1\.0\.0` shows it; if it never does, bump the version/
    const { stdout } = await fails('publish', advice, { ...set, api: head })
    assert.equal(stdout.match(/^pause 15$/gm).length, (30 * 60) / 15)
    failures['flaky@1.0.0'] = [500, 500]
    await passes('publish', { ...staged(['flaky']), api: head })
  })

  test('refuses another build of the version on npm', async () => {
    onRegistry('foreign', '1.0.0', { dist: { integrity: 'sha512-other' } })
    const advice = /another build of foreign@1\.0\.0; dispatch the workflow to release the rest, or bump the version/
    const result = await fails('publish', advice, { ...staged(['foreign']), api: head })
    assert.equal(result.packages, undefined)
  })

  test('publishes nothing when a digest is missing', async () => {
    const set = staged(['first'], ['second'])
    delete set.packages[1].sha256
    const result = await fails('publish', /second-1\.0\.0\.tgz: sha256 differs/, { ...set, api: head })
    assert.deepEqual(result.gh, [])
    assert.deepEqual(result.puts, [])
  })

  test('publishes nothing without an approval at the npm environment', async () => {
    const reviews = [
      [],
      [{ state: 'rejected', environments: [{ name: 'npm' }] }],
      [{ state: 'approved', environments: [{ name: 'prod' }] }],
    ]
    for (const approvals of reviews) {
      const advice = new RegExp(`nobody approved.*set its reviewers with ${setup}, then re-run`)
      const api = { ...head, 'actions/runs/7/approvals': approvals }
      const result = await fails('publish', advice, { ...staged(['unapproved']), api })
      assert.deepEqual(result.puts, [])
    }
  })

  test('refuses an old commit with anything left to publish, else lets it finish', async () => {
    const api = { ...approved, 'commits/refs/heads/main': { sha: 'newer' } }
    const set = staged(['half'], ['late'])
    const [half, late] = set.packages
    onRegistry('half', '1.0.0', { dist: { integrity: half.integrity } })
    const refused = await fails('publish', /main has a newer commit; approve/, { ...set, api })
    assert.deepEqual(refused.puts, [])
    onRegistry('late', '1.0.0', { dist: { integrity: late.integrity } })
    await passes('publish', { ...set, api })
  })

  test('keeps the list of finished packages when a later one fails', async () => {
    onRegistry('denied', '1.0.0')
    failures['denied@1.0.0'] = [404]
    const advice = new RegExp(
      String.raw`npm refused denied@1\.0\.0, see the job log\. ENEEDAUTH: .*run ${setup} for it\. ` +
        'E409 "previously staged version": .*wait until `npm view denied@1.0.0` shows it. Then re-run the failed',
    )
    const result = await fails('publish', advice, { ...staged(['good'], ['denied']), api: head })
    assert.deepEqual(names(result.packages), ['good'])
  })
})

describe('release', () => {
  const creates = result => result.gh.filter(call => /^release (create|upload)/.test(call))

  test('creates one release per version, a prerelease for prereleases', async () => {
    const result = await passes('release', staged(['a'], ['b'], ['c', '2.0.0-rc.0']))
    const [first, second, ...others] = creates(result)
    assert.match(
      first,
      /^release create v1\.0\.0 \S+a-1\.0\.0\.tgz \S+b-1\.0\.0\.tgz --title v1\.0\.0 --generate-notes --target abc123$/,
    )
    assert.match(second, /^release create v2\.0\.0-rc\.0 .* --target abc123 --prerelease$/)
    assert.deepEqual(others, [])
  })

  test('adds files to a published release', async () => {
    const result = await passes('release', { ...staged(['a']), api: { 'releases/tags/v1.0.0': { id: 1 } } })
    assert.match(creates(result).join(), /^release upload v1\.0\.0 \S+a-1\.0\.0\.tgz --clobber$/)
  })

  test('uses an existing tag of this commit, and goes on past a tag of another one', async () => {
    const same = await passes('release', { ...staged(['a']), api: { 'commits/refs/tags/v1.0.0': { sha: 'abc123' } } })
    assert.match(creates(same).join(), /--generate-notes --verify-tag$/)
    const set = staged(['a'], ['b', '2.0.0'])
    const api = { 'commits/refs/tags/v1.0.0': { sha: 'def' } }
    const foreign = /v1\.0\.0 is already a tag of def, so this build of abc123 got no .*move it .*otherwise leave it/
    const other = await fails('release', foreign, { ...set, api })
    assert.match(creates(other).join(), /^release create v2\.0\.0 \S+b-2\.0\.0\.tgz /)
  })

  test('attaches the matching files of each package', async () => {
    const set = staged(['a', '1.0.0', {}, { 'dist/x.min.js': '' }], ['none'])
    const result = await passes('release', { ...set, RELEASE_ASSETS: 'dist/**' })
    assert.match(creates(result).join(), /a-1\.0\.0\.tgz \S+none-1\.0\.0\.tgz \S+\/dist\/x\.min\.js --title/)
    assert.match(result.summary, /`release-assets` matches nothing in `none`/)
  })

  test('explains a release that GitHub refuses', async () => {
    const advice = /HTTP 403: nope[\s\S]*git push origin abc123:refs\/tags\/v1\.0\.0` and re-run/
    await fails('release', advice, { ...staged(['a']), GH_FAIL: 'create' })
  })

  test('refuses a tarball with another digest', async () => {
    const set = staged(['a'], ['b', '2.0.0'])
    set.packages[1].sha256 = 'x'
    const result = await fails('release', /b-2\.0\.0\.tgz: sha256 differs/, set)
    assert.deepEqual(creates(result), [])
  })
})
