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

import { check, distTag, inspect, publishArgs, readTarball, tarballName } from './npm-release.mjs'

const script = new URL('./npm-release.mjs', import.meta.url).pathname
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'npm-release-'))
const published = {}
const tags = new Set()
let url

const server = http.createServer((req, res) => {
  const tag = req.url.match(/^\/repos\/org\/repo\/git\/ref\/tags\/(.*)$/)
  if (tag) return res.writeHead(tags.has(tag[1]) ? 200 : 404).end('{}')
  const name = decodeURIComponent(req.url.slice(1))
  if (name === 'broken') return res.writeHead(500).end()
  const versions = published[name]
  if (!versions) return res.writeHead(404).end('{}')
  res.end(JSON.stringify({ 'dist-tags': { latest: versions.at(-1) }, versions: Object.fromEntries(versions.map(v => [v, {}])) }))
})

before(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  url = `http://127.0.0.1:${server.address().port}`
})
after(() => {
  server.close()
  fs.rmSync(tmp, { recursive: true, force: true })
})

const manifest = (name, extra = {}) => ({
  name,
  version: '1.1.0',
  repository: { type: 'git', url: 'git+https://github.com/org/repo.git' },
  ...extra,
})

function repo(files) {
  const dir = fs.mkdtempSync(path.join(tmp, 'repo-'))
  for (const [file, content] of Object.entries(files)) {
    fs.mkdirSync(path.join(dir, path.dirname(file)), { recursive: true })
    fs.writeFileSync(path.join(dir, file), typeof content === 'string' ? content : JSON.stringify(content))
  }
  execFileSync('git', ['init', '-q'], { cwd: dir })
  execFileSync('git', ['add', '.'], { cwd: dir })
  return dir
}

async function run(command, cwd, extra = {}) {
  const outputs = path.join(fs.mkdtempSync(path.join(tmp, 'out-')), 'output')
  fs.writeFileSync(outputs, '')
  const env = {
    PATH: process.env.PATH,
    HOME: process.env.HOME,
    NPM_RELEASE_REGISTRY: url,
    GITHUB_API_URL: url,
    GITHUB_SERVER_URL: 'https://github.com',
    GITHUB_REPOSITORY: 'org/repo',
    GITHUB_SHA: 'abc123',
    GITHUB_OUTPUT: outputs,
    PNPM_VERSION: '10',
    ...extra,
  }
  const result = await promisify(execFile)(process.execPath, [script, command], { cwd, env }).then(
    r => ({ code: 0, ...r }),
    error => error,
  )
  result.outputs = Object.fromEntries(
    fs.readFileSync(outputs, 'utf8').split('\n').filter(Boolean).map(line => [line.split('=', 1)[0], line.slice(line.indexOf('=') + 1)]),
  )
  return result
}

const planned = async (files, extra) => {
  const result = await run('plan', repo(files), extra)
  assert.equal(result.code, 0, result.stderr)
  return { packages: JSON.parse(result.outputs.packages), outputs: result.outputs }
}
const refused = async (files, pattern, extra) => {
  const result = await run('plan', repo(files), extra)
  assert.notEqual(result.code, 0)
  assert.match(result.stderr, pattern)
  return result
}

describe('plan', () => {
  test('releases a single package whose version is not on npm', async () => {
    published.single = ['1.0.0']
    tags.add('v1.0.0')
    const { packages, outputs } = await planned({ 'package.json': manifest('single') })
    assert.deepEqual(packages, [
      { name: 'single', version: '1.1.0', dir: '.', previous: '1.0.0', compare: 'https://github.com/org/repo/compare/v1.0.0...abc123' },
    ])
    assert.equal(outputs['build-command'], 'pnpm run --if-present build')
    tags.clear()
  })

  test('nothing to release is a success, and published versions are not validated', async () => {
    published.done = ['1.1.0']
    const { packages, outputs } = await planned({ 'package.json': manifest('done', { repository: 'nope', scripts: { prepublishOnly: 'x' } }) })
    assert.deepEqual(packages, [])
    assert.equal(outputs.count, '0')
  })

  test('takes workspace members, skips private and unnamed ones, orders by dependencies', async () => {
    published.a = published.b = published.c = ['1.0.0']
    const { packages, outputs } = await planned({
      'package.json': { private: false },
      'pnpm-workspace.yaml': "packages:\n  - 'packages/*' # comment\n  - tools/\n  - '!packages/skipped'\n\noverrides:\n  - x\n",
      'packages/a/package.json': manifest('a', { dependencies: { b: 'workspace:*' } }),
      'packages/b/package.json': manifest('b', { peerDependencies: { c: 'workspace:*' } }),
      'tools/package.json': manifest('c'),
      'packages/hidden/package.json': manifest('hidden', { private: true }),
      'packages/skipped/package.json': manifest('skipped'),
      'elsewhere/package.json': manifest('elsewhere'),
    })
    assert.deepEqual(packages.map(p => p.name), ['c', 'b', 'a'])
    assert.equal(packages[0].compare, undefined)
    assert.equal(outputs['build-command'], 'pnpm -r --if-present run build')
  })

  test('keeps a given build command', async () => {
    const { outputs } = await planned({ 'package.json': manifest('single') }, { BUILD_COMMAND: 'make' })
    assert.equal(outputs['build-command'], 'make')
  })

  test('lists all errors together', async () => {
    published.scp = published.hook = ['1.0.0']
    const result = await refused(
      {
        'package.json': { private: true },
        'pnpm-workspace.yaml': 'packages: ["p/*"]\n',
        'p/new/package.json': manifest('brand-new'),
        'p/scp/package.json': manifest('scp', { repository: { url: 'git@github.com:org/repo.git' } }),
        'p/hook/package.json': manifest('hook', { scripts: { prepublishOnly: 'x' } }),
      },
      /brand-new@1\.1\.0: never published/,
    )
    assert.match(result.stderr, /scp@1\.1\.0: repository\.url is `git@github\.com:org\/repo\.git`.*git\+https:\/\/github\.com\/org\/repo\.git/)
    assert.match(result.stderr, /hook@1\.1\.0: `prepublishOnly`/)
  })

  test('refuses a stable version below latest, comparing numerically', async () => {
    published.ten = ['1.10.0']
    published.nine = ['1.9.0']
    await refused({ 'package.json': manifest('ten', { version: '1.9.1' }) }, /ten@1\.9\.1: lower than 1\.10\.0/)
    await planned({ 'package.json': manifest('nine', { version: '1.10.0' }) })
    await planned({ 'package.json': manifest('ten', { version: '1.9.1-rc.0' }) })
  })

  test('refuses a repository.url of another repo', async () => {
    published.other = ['1.0.0']
    await refused({ 'package.json': manifest('other', { repository: 'https://github.com/org/repo-fork' }) }, /repository\.url/)
  })

  test('needs a pnpm version from somewhere', async () => {
    published.pm = ['1.0.0']
    await refused({ 'package.json': manifest('pm') }, /pnpm-version/, { PNPM_VERSION: '' })
    await planned({ 'package.json': manifest('pm', { packageManager: 'pnpm@10.0.0' }) }, { PNPM_VERSION: '' })
  })

  test('fails on registry errors and invalid versions', async () => {
    await refused({ 'package.json': manifest('broken') }, /registry answered 500/)
    await refused({ 'package.json': manifest('single', { version: '1.0' }) }, /invalid name or version/)
  })
})

function tar(entries) {
  const blocks = entries.flatMap(([name, content, type = '0']) => {
    const header = Buffer.alloc(512)
    header.write(name)
    header.write(Buffer.byteLength(content).toString(8).padStart(11, '0'), 124)
    header.write(type, 156)
    header.fill(' ', 148, 156)
    header.write(header.reduce((a, b) => a + b, 0).toString(8).padStart(6, '0') + '\0', 148)
    const body = Buffer.alloc(Math.ceil(Buffer.byteLength(content) / 512) * 512)
    body.write(content)
    return [header, body]
  })
  return gzipSync(Buffer.concat([...blocks, Buffer.alloc(1024)]))
}

function tarball(p, entries, content) {
  const dir = fs.mkdtempSync(path.join(tmp, 'tgz-'))
  const data = tar(entries ?? [['package/package.json', JSON.stringify(content ?? p)]])
  fs.writeFileSync(path.join(dir, tarballName(p)), data)
  return { dir, sha256: createHash('sha256').update(data).digest('hex') }
}

describe('tarball', () => {
  const p = { name: '@scope/pkg', version: '1.2.3' }

  test('accepts the planned package', () => {
    const { dir, sha256 } = tarball(p)
    assert.equal(inspect(dir, { ...p, sha256 }).sha256, sha256)
    assert.equal(check(dir, [p])[0].sha256, sha256)
  })

  test('refuses a different digest, name, version or publishConfig override', () => {
    assert.throws(() => inspect(tarball(p).dir, { ...p, sha256: '0'.repeat(64) }), /sha256/)
    assert.throws(() => inspect(tarball(p, null, { ...p, name: 'evil' }).dir, p), /holds evil@1\.2\.3/)
    assert.throws(() => inspect(tarball(p, null, { ...p, version: '9.9.9' }).dir, p), /holds @scope\/pkg@9\.9\.9/)
    assert.throws(() => inspect(tarball(p, null, { ...p, publishConfig: { tag: 'latest' } }).dir, p), /publishConfig\.tag/)
  })

  test('refuses entries npm could read differently', () => {
    const json = ['package/package.json', '{}']
    for (const extra of [['other/package.json', '{}'], ['package/./package.json', '{}'], json, ['package/PACKAGE.json', '{}'], ['package/l', '', '2']]) {
      assert.throws(() => readTarball(tar([json, extra])), /refusing tarball/)
    }
  })

  test('reads what pnpm packs', () => {
    const long = `dist/${'x'.repeat(120)}.js`
    const dir = repo({ 'package.json': manifest('@scope/long'), [long]: 'y' })
    const out = path.join(dir, 'out')
    execFileSync('pnpm', ['pack', '--pack-destination', out], { cwd: dir, stdio: 'ignore' })
    assert.equal(inspect(out, manifest('@scope/long')).files.get(long).toString(), 'y')
  })
})

describe('dist-tag', () => {
  test('prereleases go to next, stable versions pass no --tag', () => {
    assert.equal(distTag('1.0.0-rc.1'), 'next')
    assert.deepEqual(publishArgs('f.tgz', '1.0.0-rc.1').slice(-2), ['--tag', 'next'])
    assert.equal(publishArgs('f.tgz', '1.0.0').includes('--tag'), false)
  })
})

function fakeBin(name, body) {
  const dir = fs.mkdtempSync(path.join(tmp, 'bin-'))
  const log = path.join(dir, 'log')
  fs.writeFileSync(log, '')
  fs.writeFileSync(path.join(dir, name), `#!/bin/sh\necho "$@" >> ${log}\n${body}\n`, { mode: 0o755 })
  return { PATH: `${dir}:${process.env.PATH}`, calls: () => fs.readFileSync(log, 'utf8').trim().split('\n').filter(Boolean) }
}

describe('publish and release', () => {
  const stage = versions => {
    const dir = fs.mkdtempSync(path.join(tmp, 'set-'))
    const packages = versions.map(([name, version]) => {
      const one = tarball({ name, version })
      fs.copyFileSync(path.join(one.dir, tarballName({ name, version })), path.join(dir, tarballName({ name, version })))
      return { name, version, sha256: one.sha256 }
    })
    return { dir, env: { PACKAGES: JSON.stringify(packages), PACKAGES_DIR: dir } }
  }

  test('publishes in the planned order and skips versions already on npm', async () => {
    published['on-npm'] = ['2.0.0']
    const { env } = stage([['first', '1.0.0'], ['on-npm', '2.0.0'], ['second', '1.0.0-rc.0']])
    const npm = fakeBin('npm', '')
    const result = await run('publish', tmp, { ...env, PATH: npm.PATH })
    assert.equal(result.code, 0, result.stderr)
    const calls = npm.calls()
    assert.equal(calls.length, 2)
    assert.match(calls[0], /^publish .*\/first-1\.0\.0\.tgz --registry \S+$/)
    assert.match(calls[1], /second-1\.0\.0-rc\.0\.tgz .*--tag next$/)
  })

  test('publishes nothing when one tarball does not match', async () => {
    const { env, dir } = stage([['first', '1.0.0'], ['second', '1.0.0']])
    fs.appendFileSync(path.join(dir, 'second-1.0.0.tgz'), 'x')
    const npm = fakeBin('npm', '')
    const result = await run('publish', tmp, { ...env, PATH: npm.PATH })
    assert.notEqual(result.code, 0)
    assert.deepEqual(npm.calls(), [])
  })

  test('creates one release per version and skips existing tags', async () => {
    const { env } = stage([['a', '1.0.0'], ['b', '1.0.0'], ['c', '2.0.0-rc.0'], ['d', '3.0.0']])
    const gh = fakeBin(
      'gh',
      'case "$*" in *tags/v3.0.0) exit 0;; api*|"release view"*) echo "HTTP 404" >&2; exit 1;; esac',
    )
    const result = await run('release', tmp, { ...env, PATH: gh.PATH, RUNNER_TEMP: tmp, RELEASE_ASSETS: '*.json' })
    assert.equal(result.code, 0, result.stderr)
    assert.match(result.stdout, /::warning::v3\.0\.0 already exists/)
    const created = gh.calls().filter(c => c.startsWith('release create'))
    assert.equal(created.length, 2)
    assert.match(created[0], /create v1\.0\.0 \S+a-1\.0\.0\.tgz \S+\/package\.json \S+b-1\.0\.0\.tgz \S+\/b-1\.0\.0-package\.json --target abc123/)
    assert.doesNotMatch(created[0], /--prerelease/)
    assert.match(created[1], /create v2\.0\.0-rc\.0 .*--prerelease/)
  })
})
