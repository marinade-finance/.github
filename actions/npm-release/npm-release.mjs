import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { gunzipSync } from 'node:zlib'

const env = process.env
const registry = () => (env.NPM_RELEASE_REGISTRY || 'https://registry.npmjs.org').replace(/\/$/, '')
const NAME = /^(@[a-z0-9~-][a-z0-9._~-]*\/)?[a-z0-9~-][a-z0-9._~-]*$/
const VERSION = /^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$/

export const distTag = version => (version.includes('-') ? 'next' : 'latest')
export const tarballName = ({ name, version }) => `${name.replace('@', '').replace('/', '-')}-${version}.tgz`
export const publishArgs = (file, version) => [
  'publish',
  file,
  '--registry',
  registry(),
  // no --tag for stable versions: npm then refuses to move `latest` backwards
  ...(distTag(version) === 'next' ? ['--tag', 'next'] : []),
]

function output(name, value) {
  if (env.GITHUB_OUTPUT) fs.appendFileSync(env.GITHUB_OUTPUT, `${name}=${value}\n`)
}

function summary(text) {
  console.log(text)
  if (env.GITHUB_STEP_SUMMARY) fs.appendFileSync(env.GITHUB_STEP_SUMMARY, `${text}\n`)
}

async function packument(name) {
  const res = await fetch(`${registry()}/${name.replace('/', '%2F')}`, {
    headers: { accept: 'application/vnd.npm.install-v1+json' },
  })
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`registry answered ${res.status} for ${name}`)
  return res.json()
}

function workspacePatterns(root) {
  const file = path.join(root, 'pnpm-workspace.yaml')
  if (!fs.existsSync(file)) return []
  const lines = fs.readFileSync(file, 'utf8').split('\n')
  const start = lines.findIndex(line => /^packages\s*:/.test(line))
  if (start < 0) return []
  const scalar = s => s.replace(/\s+#.*$/, '').trim().replace(/^(['"])(.*)\1$/, '$2')
  const inline = scalar(lines[start].replace(/^packages\s*:/, ''))
  let items = []
  if (inline) {
    items = inline.replace(/^\[|\]$/g, '').split(',')
  } else {
    for (const line of lines.slice(start + 1)) {
      const item = line.match(/^\s*-\s+(.*)$/)
      if (item) items.push(item[1])
      else if (/^[^\s#]/.test(line)) break
    }
    if (!items.length) throw new Error('cannot read `packages` of pnpm-workspace.yaml')
  }
  return items.map(s => scalar(s).replace(/^(!?)\.\//, '$1').replace(/\/$/, '')).filter(Boolean)
}

function workspacePackages(root) {
  const patterns = workspacePatterns(root)
  const include = patterns.filter(p => !p.startsWith('!'))
  const exclude = patterns.filter(p => p.startsWith('!')).map(p => p.slice(1))
  const matches = (dir, list) => list.some(p => path.matchesGlob(dir, p))
  return execFileSync('git', ['ls-files', '-z', '--', 'package.json', '*/package.json'], { cwd: root, encoding: 'utf8' })
    .split('\0')
    .filter(Boolean)
    .map(file => path.posix.dirname(file))
    .filter(dir => dir === '.' || (matches(dir, include) && !matches(dir, exclude)))
    .map(dir => ({ dir, manifest: JSON.parse(fs.readFileSync(path.join(root, dir, 'package.json'), 'utf8')) }))
}

function repositoryError(manifest, repo) {
  const url = typeof manifest.repository === 'string' ? manifest.repository : manifest.repository?.url
  const escaped = repo.replace(/[.]/g, '\\.')
  if (new RegExp(`^(git\\+)?https://github\\.com/${escaped}(\\.git)?/?$`).test(url ?? '')) return null
  return `repository.url is ${url ? `\`${url}\`` : 'missing'}; npm requires an exact match, use \`git+https://github.com/${repo}.git\``
}

function inDependencyOrder(packages) {
  const byName = new Map(packages.map(p => [p.name, p]))
  const seen = new Set()
  const ordered = []
  const visit = p => {
    if (seen.has(p.name)) return
    seen.add(p.name)
    for (const dep of p.dependencies) if (byName.has(dep)) visit(byName.get(dep))
    ordered.push(p)
  }
  packages.forEach(visit)
  return ordered.map(({ dependencies, ...p }) => p)
}

function isLower(version, other) {
  const core = v => v.split(/[-+]/)[0].split('.').map(Number)
  const theirs = core(other)
  const differs = core(version).map((part, i) => part - theirs[i]).find(d => d !== 0)
  return differs < 0
}

async function tagExists(tag) {
  const res = await fetch(`${env.GITHUB_API_URL}/repos/${env.GITHUB_REPOSITORY}/git/ref/tags/${tag}`, {
    headers: env.GITHUB_TOKEN ? { authorization: `Bearer ${env.GITHUB_TOKEN}` } : {},
  })
  if (res.status === 404) return false
  if (!res.ok) throw new Error(`GitHub API answered ${res.status} for tag ${tag}`)
  return true
}

export async function plan(root) {
  const packages = []
  const errors = []
  const workspace = workspacePackages(root)
  for (const { dir, manifest } of workspace) {
    const { name, version } = manifest
    if (manifest.private || !name || !version) continue
    if (!NAME.test(name) || !VERSION.test(version)) {
      errors.push(`${dir}: invalid name or version (${JSON.stringify(name)} ${JSON.stringify(version)})`)
      continue
    }
    const published = await packument(name)
    if (published?.versions?.[version]) continue
    const fail = message => errors.push(`${name}@${version}: ${message}`)
    if (!Object.keys(published?.versions ?? {}).length) {
      fail('never published on npm and a trusted publisher needs an existing package; mark it `private` or publish it once by hand')
    }
    const repository = repositoryError(manifest, env.GITHUB_REPOSITORY)
    if (repository) fail(repository)
    if (manifest.scripts?.prepublishOnly) {
      fail('`prepublishOnly` does not run for `pnpm pack`; move it to `prepack` or the build-command input')
    }
    const previous = published?.['dist-tags']?.latest
    if (previous && distTag(version) === 'latest' && isLower(version, previous)) {
      fail(`lower than ${previous}, the current \`latest\` on npm, which a stable release must not move backwards`)
    }
    packages.push({
      name,
      version,
      dir,
      previous,
      compare:
        previous && (await tagExists(`v${previous}`))
          ? `${env.GITHUB_SERVER_URL}/${env.GITHUB_REPOSITORY}/compare/v${previous}...${env.GITHUB_SHA}`
          : undefined,
      dependencies: Object.keys({
        ...manifest.dependencies,
        ...manifest.peerDependencies,
        ...manifest.optionalDependencies,
      }),
    })
  }
  const rootManifest = workspace.find(p => p.dir === '.')?.manifest
  if (packages.length && !env.PNPM_VERSION && !rootManifest?.packageManager?.startsWith('pnpm@')) {
    errors.push('set the pnpm-version input or `packageManager` in the root package.json')
  }
  if (errors.length) throw new Error(`cannot release:\n- ${errors.join('\n- ')}`)

  // `pnpm -r` matches nothing when a pnpm-workspace.yaml lists no packages
  const buildCommand =
    env.BUILD_COMMAND ||
    (workspace.some(p => p.dir !== '.') ? 'pnpm -r --if-present run build' : 'pnpm run --if-present build')
  return { packages: inDependencyOrder(packages), buildCommand }
}

export function pack(root, packages, outDir) {
  fs.mkdirSync(outDir, { recursive: true })
  for (const p of packages) {
    execFileSync('pnpm', ['pack', '--pack-destination', path.resolve(outDir)], {
      cwd: path.join(root, p.dir),
      stdio: 'inherit',
    })
    if (!fs.existsSync(path.join(outDir, tarballName(p)))) throw new Error(`pnpm pack did not write ${tarballName(p)}`)
  }
}

// Strict on purpose: anything npm's tar reader could read differently from this one is refused.
export function readTarball(buffer) {
  const data = gunzipSync(buffer)
  const files = new Map()
  const seen = new Set()
  const text = bytes => bytes.toString('utf8').replace(/\0.*$/s, '')
  const bad = why => {
    throw new Error(`refusing tarball: ${why}`)
  }
  let longName
  for (let at = 0; at + 512 <= data.length; ) {
    const header = data.subarray(at, at + 512)
    if (header.every(byte => byte === 0)) {
      if (!data.subarray(at).every(byte => byte === 0)) bad('data after the end marker')
      break
    }
    const sum = header.reduce((total, byte, i) => total + (i >= 148 && i < 156 ? 32 : byte), 0)
    if (parseInt(text(header.subarray(148, 156)), 8) !== sum) bad('header checksum')
    const sizeField = text(header.subarray(124, 136)).trim()
    if (!/^[0-7]+$/.test(sizeField)) bad('entry size')
    const size = parseInt(sizeField, 8)
    const body = data.subarray(at + 512, at + 512 + size)
    if (body.length !== size) bad('truncated')
    at += 512 + Math.ceil(size / 512) * 512
    const type = String.fromCharCode(header[156])
    if (type === 'x') {
      const records = body.toString('utf8')
      if (/^\d+ size=/m.test(records)) bad('pax size')
      longName = records.match(/^\d+ path=(.*)$/m)?.[1] ?? longName
      continue
    }
    if (type === 'L') {
      longName = text(body)
      continue
    }
    if (!['0', '\0', '5'].includes(type)) bad(`entry type ${type}`)
    const prefix = text(header.subarray(345, 500))
    let name = longName ?? (prefix ? `${prefix}/` : '') + text(header.subarray(0, 100))
    longName = undefined
    if (type === '5') name = name.replace(/\/$/, '')
    const [top, ...rest] = name.split('/')
    if (top !== 'package' || name.includes('\\') || rest.some(s => ['', '.', '..'].includes(s))) bad(`path ${name}`)
    if (seen.has(name.toLowerCase())) bad(`duplicate ${name}`)
    seen.add(name.toLowerCase())
    if (type !== '5') files.set(rest.join('/'), body)
  }
  return files
}

export function inspect(dir, p) {
  const file = path.join(dir, tarballName(p))
  const buffer = fs.readFileSync(file)
  const sha256 = createHash('sha256').update(buffer).digest('hex')
  if (p.sha256 && sha256 !== p.sha256) throw new Error(`${tarballName(p)}: sha256 ${sha256}, expected ${p.sha256}`)
  const files = readTarball(buffer)
  const manifest = JSON.parse(files.get('package.json') ?? 'null')
  if (manifest?.name !== p.name || manifest.version !== p.version) {
    throw new Error(`${tarballName(p)} holds ${manifest?.name}@${manifest?.version}, expected ${p.name}@${p.version}`)
  }
  const overrides = Object.keys(manifest.publishConfig ?? {}).filter(key => key === 'tag' || key.endsWith('registry'))
  if (overrides.length) throw new Error(`${p.name}: remove publishConfig.${overrides.join(', publishConfig.')}`)
  return { file, sha256, files, size: buffer.length }
}

export function check(dir, packages) {
  const checked = []
  const rows = []
  for (const p of packages) {
    const { sha256, files, size } = inspect(dir, p)
    checked.push({ ...p, sha256 })
    rows.push(
      `| \`${p.name}\` | ${p.previous ?? '—'} → **${p.version}** | \`${distTag(p.version)}\` | ${files.size} files, ${(size / 1024).toFixed(1)} kB | \`${sha256}\` | ${p.compare ? `[diff](${p.compare})` : '—'} |`,
    )
  }
  summary(
    [
      `### To publish from commit \`${env.GITHUB_SHA}\``,
      '',
      '| package | latest → new | dist-tag | tarball | sha256 | changes |',
      '|---|---|---|---|---|---|',
      ...rows,
      '',
      env.DRY_RUN === 'true'
        ? '**Dry run:** not the default branch, nothing gets published.'
        : 'Approving the `npm` environment publishes exactly these tarballs.',
    ].join('\n'),
  )
  return checked
}

export async function publish(dir, packages) {
  // every tarball is checked before the first one is published
  const tarballs = packages.map(p => ({ ...p, ...inspect(dir, p) }))
  for (const p of tarballs) {
    if ((await packument(p.name))?.versions?.[p.version]) {
      summary(`\`${p.name}@${p.version}\` is already on npm, skipped`)
      continue
    }
    execFileSync('npm', publishArgs(path.resolve(p.file), p.version), { stdio: 'inherit' })
    summary(`Published \`${p.name}@${p.version}\` (\`${distTag(p.version)}\`)`)
  }
}

function gh(...args) {
  return execFileSync('gh', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] })
}

function ghFinds(...args) {
  try {
    gh(...args)
    return true
  } catch (error) {
    if (/HTTP 404|release not found/.test(error.stderr)) return false
    throw error
  }
}

export function release(dir, packages, pattern, assetDir) {
  for (const version of new Set(packages.map(p => p.version))) {
    const tag = `v${version}`
    if (ghFinds('api', `repos/${env.GITHUB_REPOSITORY}/git/ref/tags/${tag}`) || ghFinds('release', 'view', tag)) {
      console.log(`::warning::${tag} already exists, no GitHub release created`)
      continue
    }
    const out = path.join(assetDir, tag)
    fs.mkdirSync(out, { recursive: true })
    const assets = []
    for (const p of packages.filter(p => p.version === version)) {
      const { file, files } = inspect(dir, p)
      assets.push(file)
      if (!pattern) continue
      const found = [...files].filter(([name]) => path.matchesGlob(name, pattern))
      if (!found.length) console.log(`::warning::release-assets matches nothing in ${p.name}`)
      for (const [name, body] of found) {
        let target = path.join(out, path.basename(name))
        if (fs.existsSync(target)) target = path.join(out, `${path.basename(file, '.tgz')}-${path.basename(name)}`)
        fs.writeFileSync(target, body)
        assets.push(target)
      }
    }
    const prerelease = distTag(version) === 'next' ? ['--prerelease'] : []
    gh('release', 'create', tag, ...assets, '--target', env.GITHUB_SHA, '--title', tag, '--generate-notes', ...prerelease)
    summary(`Created GitHub release \`${tag}\``)
  }
}

async function main(command) {
  const root = process.cwd()
  const packages = JSON.parse(env.PACKAGES || '[]')
  if (command === 'plan') {
    const result = await plan(root)
    output('packages', JSON.stringify(result.packages))
    output('count', result.packages.length)
    output('build-command', result.buildCommand)
    summary(
      result.packages.length
        ? `To release: ${result.packages.map(p => `\`${p.name}@${p.version}\``).join(', ')}`
        : 'Nothing to release: every public package version is on npm.',
    )
  } else if (command === 'pack') {
    pack(root, packages, env.PACKAGES_DIR)
  } else if (command === 'check') {
    output('packages', JSON.stringify(check(env.PACKAGES_DIR, packages)))
  } else if (command === 'publish') {
    await publish(env.PACKAGES_DIR, packages)
  } else if (command === 'release') {
    release(env.PACKAGES_DIR, packages, env.RELEASE_ASSETS, fs.mkdtempSync(path.join(env.RUNNER_TEMP, 'assets-')))
  } else {
    throw new Error(`unknown command: ${command}`)
  }
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) {
  main(process.argv[2]).catch(error => {
    console.error(error.stderr ? `${error.message}\n${error.stderr}` : error.message)
    process.exitCode = 1
  })
}
