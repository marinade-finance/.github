import assert from 'node:assert/strict'
import { execFile, execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { after, before, describe, test } from 'node:test'
import { promisify } from 'node:util'
import { gzipSync } from 'node:zlib'

const script = new URL('./npm-release.mjs', import.meta.url).pathname
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'npm-release-'))
const scratch = prefix => fs.mkdtempSync(path.join(tmp, prefix))
const hash = (data, algorithm = 'sha256', encoding = 'hex') => createHash(algorithm).update(data).digest(encoding)
const lines = file => (fs.existsSync(file) ? fs.readFileSync(file, 'utf8').split('\n').filter(Boolean) : [])

// fake registry: `broken` then `hidden` polls of a published version answer 500 and 404, `rejected` refuse the PUT
const registry = {}
const hidden = {}
const broken = {}
const rejected = new Set()
const puts = []
let url

function onRegistry(name, version, extra = {}) {
  registry[name] ??= { name, 'dist-tags': {}, versions: {} }
  registry[name].versions[version] = { name, version, dist: { fileCount: 3 }, ...extra }
  registry[name]['dist-tags'].latest = version
}

const server = http.createServer(async (req, res) => {
  const reply = (status, body = {}) => res.writeHead(status).end(JSON.stringify(body))
  const [name, version] = req.url.slice(1).split('?')[0].split('/').map(decodeURIComponent)
  if (req.method === 'PUT') {
    if (rejected.has(name)) return reply(403, { error: 'you may not publish' })
    const body = JSON.parse(Buffer.concat(await req.toArray()))
    const [[published, manifest]] = Object.entries(body.versions)
    onRegistry(name, published, manifest)
    puts.push({ name, version: published, tags: body['dist-tags'] })
    return reply(201)
  }
  const found = registry[name]
  if (!version) return found ? reply(200, found) : reply(404)
  const id = `${name}@${version}`
  if (name === 'down') return reply(500)
  const manifest = found?.versions[found['dist-tags'][version] ?? version]
  if (manifest && broken[id]-- > 0) return reply(500)
  if (!manifest || hidden[id]-- > 0) return reply(404)
  reply(200, manifest)
})

// answers `gh api` from $GH_STATE, records every call
const gh = `#!/usr/bin/env node
const fs = require('node:fs')
const { execFileSync } = require('node:child_process')
const args = process.argv.slice(2)
fs.appendFileSync(process.env.GH_STATE + '.log', args.join(' ') + '\\n')
const state = JSON.parse(fs.readFileSync(process.env.GH_STATE))
if (args[0] === 'api') {
  const route = args[1].replace('repos/org/repo/', '')
  let body = state.api[route]
  if (!body) (console.error('gh: Not Found (HTTP 404)'), process.exit(1))
  // GitHub sends a commit with its whole diff
  if (route.startsWith('commits/')) body = { ...body, files: 'x'.repeat(2 ** 20) }
  const jq = args.indexOf('--jq')
  const json = JSON.stringify(body)
  process.stdout.write(jq < 0 ? json : execFileSync('jq', ['-r', args[jq + 1]], { input: json }))
} else if (state.fail === args[1]) (console.error('HTTP 403: nope'), process.exit(1))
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

before(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  url = `http://127.0.0.1:${server.address().port}`
  fs.writeFileSync(path.join(tmp, 'gh'), gh, { mode: 0o755 })
  fs.writeFileSync(path.join(tmp, 'clock.mjs'), clock)
  fs.writeFileSync(path.join(tmp, 'npmrc'), `//${new URL(url).host}/:_authToken=dummy\n`)
})
after(() => {
  server.close()
  fs.rmSync(tmp, { recursive: true, force: true })
})

async function run(command, { cwd = scratch('cwd-'), runner = scratch('runner-'), api = {}, fail, ...extra } = {}) {
  const out = scratch('out-')
  const files = { GITHUB_OUTPUT: path.join(out, 'output'), GITHUB_STEP_SUMMARY: path.join(out, 'summary') }
  const state = path.join(out, 'gh.json')
  fs.writeFileSync(state, JSON.stringify({ api, fail }))
  const env = {
    PATH: `${tmp}:${process.env.PATH}`,
    HOME: tmp,
    SHLVL: '1', // bash takes a piped stdin of a top-level shell for rsh and reads bashrc
    npm_config_userconfig: path.join(tmp, 'npmrc'),
    npm_config_registry: url,
    NPM_RELEASE_REGISTRY: url,
    GITHUB_SERVER_URL: 'https://github.com',
    GITHUB_REPOSITORY: 'org/repo',
    GITHUB_REF: 'refs/heads/main',
    GITHUB_REF_NAME: 'main',
    GITHUB_RUN_ID: '7',
    GITHUB_SHA: 'abc123',
    RUNNER_TEMP: runner,
    GH_STATE: state,
    ...files,
    ...extra,
  }
  const args = ['--import', path.join(tmp, 'clock.mjs'), script, command]
  const result = await promisify(execFile)(process.execPath, args, { cwd, env }).then(
    ok => ({ code: 0, ...ok }),
    error => error,
  )
  const written = lines(files.GITHUB_OUTPUT).at(-1)
  result.packages = written && JSON.parse(written.replace('packages=', ''))
  result.summary = lines(files.GITHUB_STEP_SUMMARY).join('\n')
  result.gh = lines(`${state}.log`)
  return result
}
const passes = async (command, options) => {
  const result = await run(command, options)
  assert.equal(result.code, 0, result.stderr)
  return result
}
const fails = async (command, pattern, options) => {
  const result = await run(command, options)
  assert.notEqual(result.code, 0, result.stdout)
  assert.match(result.stderr, pattern)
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
const workspace = 'packages: ["p/*"]\n'

test('every command but plan refuses to run without packages', async () => {
  for (const command of ['build', 'check', 'publish', 'release']) {
    for (const PACKAGES of ['', '[]']) {
      const result = await fails(command, new RegExp(`PACKAGES is missing or empty, ${command}`), { PACKAGES })
      assert.deepEqual(result.gh, [])
    }
  }
})

describe('plan', () => {
  test('describes a release without private and unnamed packages, also when it needs a newer Node', async () => {
    onRegistry('@org/one', '1.0.0')
    const cwd = repo({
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

  test('links the diff only when the GitHub release of the previous version holds this package', async () => {
    onRegistry('@org/linked', '1.0.0')
    const cwd = repo({ 'package.json': manifest('@org/linked') })
    const link = async (...assets) => {
      const api = { 'releases/tags/v1.0.0': { assets: assets.map(name => ({ name })) } }
      return (await passes('plan', { cwd, api: assets.length ? api : {} })).packages[0].compare
    }
    const compare = 'https://github.com/org/repo/compare/v1.0.0...abc123'
    assert.equal(await link('other-1.0.0.tgz', 'org-linked-1.0.0.tgz'), compare)
    assert.equal(await link('org-other-1.0.0.tgz'), undefined)
    assert.equal(await link(), undefined)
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
    const uses = Object.fromEntries(
      ['dependencies', 'peerDependencies', 'optionalDependencies'].map((k, i) => [k, { [`private${i}`]: '*' }]),
    )
    const hidden = [0, 1, 2].map(i => [`p/private${i}/package.json`, manifest(`private${i}`, { private: true })])
    const cwd = repo({
      'pnpm-workspace.yaml': workspace,
      'package.json': { private: true },
      'p/meta/package.json': manifest('build-meta', { version: '1.1.0+7' }),
      'p/new/package.json': manifest('brand-new'),
      'p/fork/package.json': manifest('fork', { repository: 'https://github.com/org/repo-fork' }),
      'p/hook/package.json': manifest('hook', { scripts: { prepublishOnly: 'x' } }),
      'p/deps/package.json': manifest('deps', uses),
      ...Object.fromEntries(hidden),
    })
    const { stderr, packages } = await fails('plan', /build-meta@1\.1\.0\+7: npm would store it/, { cwd })
    assert.match(stderr, /brand-new@1\.1\.0: never published.*`private`.*placeholder version 0\.0\.0 by hand/)
    assert.match(stderr, /0\.0\.0 by hand, run scripts\/npm-release-setup\.sh and re-run this job/)
    assert.match(stderr, /fork@1\.1\.0: repository\.url is `https.*use `git\+https:\/\/github\.com\/org\/repo\.git`/)
    assert.match(stderr, /hook@1\.1\.0: .*`prepublishOnly`/)
    for (const i of [0, 1, 2]) assert.match(stderr, new RegExp(`deps@1\\.1\\.0: .*private \`private${i}\``))
    assert.equal(packages, undefined)
  })

  test('reads only the root package without a workspace file', async () => {
    onRegistry('single', '1.0.0')
    const cwd = repo({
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
    const cwd = repo({
      'pnpm-workspace.yaml': 'packages: ["x/*", "y/*"]\n',
      'package.json': manifest('a', { dependencies: { b: '^1' } }),
      'x/b/package.json': manifest('b', { peerDependencies: { c: '^1' } }),
      'y/c/package.json': manifest('c'),
    })
    const { packages } = await passes('plan', { cwd })
    assert.deepEqual(
      packages.map(p => [p.name, p.dir, p.dependencies]),
      [
        ['c', 'y/c', undefined],
        ['b', 'x/b', undefined],
        ['a', '.', undefined],
      ],
    )
  })

  test('fails when the registry does', async () => {
    await fails('plan', /answered 500.*re-run/, { cwd: repo({ 'package.json': manifest('down') }) })
  })
})

describe('build', () => {
  const marks = name => manifest(name, { scripts: { build: `echo ${name} >> "$MARKS"` } })
  const build = async (files, names, extra) => {
    const cwd = repo(files)
    execFileSync('pnpm', ['install', '--offline'], { cwd, stdio: 'ignore', env: { PATH: process.env.PATH, HOME: tmp } })
    const runner = scratch('runner-')
    const MARKS = path.join(runner, 'marks')
    const dirs = { a: 'p/a', b: 'p/b', c: 'p/c' }
    const packages = names.map(name => ({ name, version: '1.1.0', dir: dirs[name] ?? '.' }))
    const result = await passes('build', { cwd, runner, MARKS, PACKAGES: JSON.stringify(packages), ...extra })
    return { marks: lines(MARKS), packed: fs.readdirSync(path.join(runner, 'packages')), result }
  }
  const files = {
    'pnpm-workspace.yaml': workspace,
    'package.json': marks('root'),
    'p/a/package.json': { ...marks('a'), dependencies: { b: 'workspace:*' } },
    'p/b/package.json': marks('b'),
    'p/c/package.json': marks('c'),
  }

  test('builds the released packages and what they depend on, then packs the released ones', async () => {
    const { marks, packed } = await build(files, ['a'])
    assert.deepEqual(marks, ['b', 'a'])
    assert.deepEqual(packed, ['a-1.1.0.tgz'])
  })

  test('builds the root package of a workspace file that lists no packages', async () => {
    const single = { 'pnpm-workspace.yaml': 'onlyBuiltDependencies: []\n', 'package.json': marks('solo') }
    assert.deepEqual((await build(single, ['solo'])).marks, ['solo'])
  })

  test('runs every line of a build command and stops at a failing one', async () => {
    const BUILD_COMMAND = 'echo one >> "$MARKS"\necho two >> "$MARKS"'
    assert.deepEqual((await build(files, ['a'], { BUILD_COMMAND })).marks, ['one', 'two'])
    const PACKAGES = JSON.stringify([{ name: 'a', dir: '.' }])
    await fails('build', /Command failed: bash/, { PACKAGES, BUILD_COMMAND: 'false\ntrue' })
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
    return { name, version, sha256: hash(data), integrity: `sha512-${hash(data, 'sha512', 'base64')}` }
  })
  return { runner, packages, PACKAGES: JSON.stringify(packages) }
}

describe('check', () => {
  test('passes the digests on and shows what will be published', async () => {
    onRegistry('@org/ok', '1.0.0')
    const extra = { main: './lib/index', types: 'lib/index.d.ts', bin: './cli.js', publishConfig: { access: 'public' } }
    const files = { 'lib/index.js': '', 'lib/index.d.ts': '', 'cli.js': '' }
    const set = staged(['@org/ok', '1.1.0', extra, files], ['@org/ok', '1.2.0-rc.0'])
    const [stable, next] = set.packages
    const planned = [
      { ...stable, previous: '1.0.0', previousFiles: 3, compare: 'https://x/diff' },
      { ...next, previous: '1.0.0' },
    ]
    const PACKAGES = JSON.stringify(planned.map(({ sha256, ...p }) => p))
    const result = await passes('check', { ...set, PACKAGES })
    assert.deepEqual(
      result.packages.map(p => p.sha256),
      [stable.sha256, next.sha256],
    )
    assert.match(result.summary, /### To publish from commit `abc123`/)
    assert.match(
      result.summary,
      new RegExp(
        `1\\.0\\.0 → \\*\\*1\\.1\\.0\\*\\* \\| \`latest\` \\| 3 → 4 files, [\\d.]+ kB \\| \`${stable.sha256}\` \\| \\[diff\\]\\(https://x/diff\\)`,
      ),
    )
    assert.match(result.summary, /1\.2\.0-rc\.0\*\* \| `next`/)
    assert.match(result.summary, /newer commit[\s\S]*default one ends here/)
    assert.equal(puts.length, 0)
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
      /lacks dist\/index\.d\.ts, dist\/a\.js, dist\/index\.js;/,
      staged(['unbuilt', '1.0.0', extra, { 'b.js': '' }]),
    )
  })

  test('refuses a version that npm publish would refuse', async () => {
    onRegistry('back', '2.0.0')
    await fails('check', /previously published version 2\.0\.0 is higher/, staged(['back', '1.9.0']))
    await passes('check', staged(['back', '1.9.0-rc.0']))
  })
})

const pauses = result => result.stdout.match(/^pause \d+$/gm).map(line => Number(line.slice(6)))
const approved = { 'actions/runs/7/approvals': [{ state: 'approved', environments: [{ name: 'npm' }] }] }
const head = { ...approved, 'commits/refs/heads/main': { sha: 'abc123' } }

describe('publish', () => {
  test('publishes in order, waits for npm to serve each version, stable without --tag', async () => {
    onRegistry('there', '1.0.0')
    const set = staged(['fresh'], ['there'], ['pre', '2.0.0-rc.0'])
    registry.there.versions['1.0.0'].dist.integrity = set.packages[1].integrity
    hidden['fresh@1.0.0'] = 6
    const before = puts.length
    const result = await passes('publish', { ...set, api: head })
    assert.deepEqual(
      puts.slice(before).map(p => [p.name, p.tags]),
      [
        ['fresh', { latest: '1.0.0' }],
        ['pre', { next: '2.0.0-rc.0' }],
      ],
    )
    assert.deepEqual(pauses(result), [1, 2, 4, 8, 15, 15])
    assert.deepEqual(
      result.packages.map(p => p.name),
      ['fresh', 'there', 'pre'],
    )
  })

  test('counts a registry error while polling as not yet, gives up after 30 minutes', async () => {
    const set = staged(['slow'])
    hidden['slow@1.0.0'] = 1e6
    const advice = /once `npm view slow@1\.0\.0` shows it; if it never does, bump the version/
    const result = await fails('publish', advice, { ...set, api: head })
    const waited = pauses(result).reduce((sum, pause) => sum + pause)
    assert.ok(waited >= 1800 && waited < 1830, `${waited}`)
    broken['flaky@1.0.0'] = 2
    const polled = await passes('publish', { ...staged(['flaky']), api: head })
    assert.equal(pauses(polled).length, 2)
  })

  test('refuses another build of the version on npm', async () => {
    onRegistry('foreign', '1.0.0', { dist: { integrity: 'sha512-other' } })
    const result = await fails('publish', /another build of foreign@1\.0\.0, bump the version/, {
      ...staged(['foreign']),
      api: head,
    })
    assert.equal(result.packages, undefined)
  })

  test('publishes nothing when a digest differs or is missing', async () => {
    const before = puts.length
    const set = staged(['first'], ['second'])
    delete set.packages[1].sha256
    const PACKAGES = JSON.stringify(set.packages)
    const result = await fails('publish', /second-1\.0\.0\.tgz: sha256 differs/, { ...set, PACKAGES, api: head })
    assert.deepEqual(result.gh, [])
    assert.equal(puts.length, before)
  })

  test('publishes nothing without an approval at the npm environment', async () => {
    const before = puts.length
    const reviews = [
      [],
      [{ state: 'rejected', environments: [{ name: 'npm' }] }],
      [{ state: 'approved', environments: [{ name: 'prod' }] }],
    ]
    for (const approvals of reviews) {
      await fails('publish', /nobody approved/, {
        ...staged(['unapproved']),
        api: { ...head, 'actions/runs/7/approvals': approvals },
      })
    }
    assert.equal(puts.length, before)
  })

  test('refuses an old commit with anything left to publish, else lets it finish', async () => {
    const api = { ...approved, 'commits/refs/heads/main': { sha: 'newer' } }
    const set = staged(['half'], ['late'])
    const [half, late] = set.packages
    onRegistry('half', '1.0.0', { dist: { integrity: half.integrity } })
    const before = puts.length
    await fails('publish', /main has a newer commit; approve/, { ...set, api })
    onRegistry('late', '1.0.0', { dist: { integrity: late.integrity } })
    await passes('publish', { ...set, api })
    assert.equal(puts.length, before)
  })

  test('keeps the list of finished packages when a later one fails', async () => {
    rejected.add('denied')
    const result = await fails('publish', /Command failed: npm publish/, { ...staged(['good'], ['denied']), api: head })
    assert.deepEqual(
      result.packages.map(p => p.name),
      ['good'],
    )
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
    const foreign = /v1\.0\.0 is already a tag of def, so this build of abc123 got no GitHub release; if the tag/
    const other = await fails('release', foreign, { ...set, api })
    assert.match(creates(other).join(), /^release create v2\.0\.0 \S+b-2\.0\.0\.tgz /)
  })

  test('attaches the matching files of each package', async () => {
    const set = staged(['a', '1.0.0', {}, { 'dist/x.min.js': '' }], ['none'])
    const result = await passes('release', { ...set, RELEASE_ASSETS: 'dist/**' })
    assert.match(creates(result).join(), /a-1\.0\.0\.tgz \S+none-1\.0\.0\.tgz \S+\/dist\/x\.min\.js --title/)
    assert.match(result.stdout, /::warning::release-assets matches nothing in none/)
  })

  test('explains a release that GitHub refuses', async () => {
    await fails('release', /HTTP 403: nope[\s\S]*git push origin abc123:refs\/tags\/v1\.0\.0` and re-run/, {
      ...staged(['a']),
      fail: 'create',
    })
  })

  test('refuses a tarball with another digest', async () => {
    const set = staged(['a'])
    const result = await fails('release', /sha256 differs/, {
      ...set,
      PACKAGES: JSON.stringify([{ ...set.packages[0], sha256: 'x' }]),
    })
    assert.deepEqual(creates(result), [])
  })
})
