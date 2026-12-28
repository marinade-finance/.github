import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import { setTimeout as sleep } from 'node:timers/promises'

const env = process.env
const registry = (env.NPM_RELEASE_REGISTRY || 'https://registry.npmjs.org').replace(/\/$/, '')
const globalModules = execFileSync('npm', ['root', '--global'], { encoding: 'utf8' }).trim()
// npm's own libraries read versions and tarballs exactly as `npm publish` does
const npmRequire = createRequire(`${globalModules}/npm/`)
const semver = npmRequire('semver')
const pacote = npmRequire('pacote')

function output(name, value) {
  if (env.GITHUB_OUTPUT) fs.appendFileSync(env.GITHUB_OUTPUT, `${name}=${value}\n`)
}

function summary(text) {
  console.log(text)
  if (env.GITHUB_STEP_SUMMARY) fs.appendFileSync(env.GITHUB_STEP_SUMMARY, `${text}\n`)
}

const run = (command, args, cwd) => execFileSync(command, args, { cwd, stdio: 'inherit' })
const gh = (...args) => execFileSync('gh', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] })

// jq runs inside gh: a commit comes with its whole diff, which can exceed execFileSync's buffer
function lookup(route, jq) {
  try {
    return gh('api', `repos/${env.GITHUB_REPOSITORY}/${route}`, '--jq', jq).trim()
  } catch (error) {
    if (!/HTTP (404|422)/.test(error.stderr)) throw error
  }
}

async function onNpm(name, versionOrTag) {
  // npm's CDN does not cache this endpoint, but it keeps the full package document for 5 minutes
  const res = await fetch(`${registry}/${name.replace('/', '%2F')}/${versionOrTag}`)
  if (res.status === 404) return
  if (!res.ok) throw new Error(`the registry answered ${res.status} for ${name}, re-run the failed jobs later`)
  return res.json()
}

const distTag = version => (semver.prerelease(version) ? 'next' : 'latest')
const tarballs = () => path.join(env.RUNNER_TEMP, 'packages')
const tarballName = p => `${p.name.replace('@', '').replace('/', '-')}-${p.version}.tgz`
const tarball = p => path.join(tarballs(), tarballName(p))
const digest = (file, algorithm, encoding) => createHash(algorithm).update(fs.readFileSync(file)).digest(encoding)
const publishArgs = p => [
  'publish',
  tarball(p),
  '--registry',
  registry,
  // no --tag for stable versions: npm then refuses to move `latest` backwards
  ...(distTag(p.version) === 'next' ? ['--tag', 'next'] : []),
]

function verified(p) {
  const file = tarball(p)
  if (digest(file, 'sha256', 'hex') !== p.sha256) {
    throw new Error(`${path.basename(file)}: sha256 differs from the one of the check job, re-run all jobs`)
  }
  return file
}

async function unpack(p) {
  const dir = fs.mkdtempSync(path.join(env.RUNNER_TEMP, 'unpacked-'))
  await pacote.extract(tarball(p), dir)
  return dir
}

function inDependencyOrder(packages) {
  const byName = new Map(packages.map(p => [p.name, p]))
  const seen = new Set()
  const ordered = []
  const visit = ({ dependencies, ...p }) => {
    if (seen.has(p.name)) return
    seen.add(p.name)
    for (const dep of dependencies) if (byName.has(dep)) visit(byName.get(dep))
    ordered.push(p)
  }
  packages.forEach(visit)
  return ordered
}

async function plan() {
  // without a workspace file --recursive would list every nested package.json, such as examples and fixtures
  const recursive = fs.existsSync('pnpm-workspace.yaml') ? ['--recursive'] : []
  // with engine-strict, pnpm refuses to list a repository that needs a newer Node than this job runs
  const args = ['--config.engine-strict=false', 'ls', ...recursive, '--depth', '-1', '--json']
  const listing = execFileSync('pnpm', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] })
  const workspace = JSON.parse(listing).map(entry => ({
    dir: path.relative(process.cwd(), entry.path) || '.',
    manifest: JSON.parse(fs.readFileSync(path.join(entry.path, 'package.json'), 'utf8')),
  }))
  const hidden = new Set(workspace.filter(p => p.manifest.private).map(p => p.manifest.name))
  const packages = []
  const problems = []
  for (const { dir, manifest } of workspace) {
    const { name, version } = manifest
    if (manifest.private || !name || !version || (await onNpm(name, version))) continue
    const fail = problem => problems.push(`${name}@${version}: ${problem}`)
    if (semver.valid(version) !== version) fail('npm would store it under another version, write it as plain semver')
    const latest = await onNpm(name, 'latest')
    if (!latest) {
      fail(
        'never published, and a trusted publisher needs an existing package; mark it `private`, or publish a ' +
          'placeholder version 0.0.0 by hand, run scripts/npm-release-setup.sh and re-run this job',
      )
    }
    const { repository } = manifest
    const url = typeof repository === 'string' ? repository : repository?.url
    const expected = `https://github.com/${env.GITHUB_REPOSITORY}`
    if (url?.replace(/^git\+/, '').replace(/(\.git)?\/?$/, '') !== expected) {
      fail(
        `repository.url is ${url ? `\`${url}\`` : 'missing'}; ` +
          `npm requires an exact match, use \`git+${expected}.git\``,
      )
    }
    if (manifest.scripts?.prepublishOnly) {
      fail('`pnpm pack` does not run `prepublishOnly`, move it to `prepack` or the build-command input')
    }
    const all = { ...manifest.dependencies, ...manifest.peerDependencies, ...manifest.optionalDependencies }
    const dependencies = Object.keys(all)
    for (const dep of dependencies.filter(dep => hidden.has(dep))) {
      fail(`users could not install the private \`${dep}\`, publish it or drop the dependency`)
    }
    const previous = latest?.version
    // the tag can belong to another package of the repository, and the diff would then hide changes
    const holdsIt = previous && `any(.assets[]; .name == "${tarballName({ name, version: previous })}")`
    const released = previous && lookup(`releases/tags/v${previous}`, holdsIt) === 'true'
    const range = `v${previous}...${env.GITHUB_SHA}`
    const compare = released ? `${env.GITHUB_SERVER_URL}/${env.GITHUB_REPOSITORY}/compare/${range}` : undefined
    packages.push({ name, version, dir, previous, previousFiles: latest?.dist.fileCount, compare, dependencies })
  }
  if (problems.length) throw new Error(`cannot release, fix these:\n- ${problems.join('\n- ')}`)
  output('packages', JSON.stringify(inDependencyOrder(packages)))
  summary(
    packages.length
      ? `To release: ${packages.map(p => `\`${p.name}@${p.version}\``).join(', ')}`
      : 'Nothing to release: every public package version is on npm.',
  )
}

function build(packages) {
  if (env.BUILD_COMMAND) {
    run('bash', ['-euo', 'pipefail', '-c', env.BUILD_COMMAND])
  } else {
    const filters = packages.flatMap(p => ['--filter', `${p.name}...`])
    // without --include-workspace-root pnpm can skip the root package
    run('pnpm', ['--include-workspace-root', ...filters, '--if-present', 'run', 'build'])
  }
  for (const p of packages) run('pnpm', ['pack', '--pack-destination', tarballs()], p.dir)
}

async function check(packages) {
  const checked = []
  const rows = []
  for (const p of packages) {
    const file = tarball(p)
    const manifest = await pacote.manifest(file, { fullMetadata: true, fullReadJson: true })
    const refuse = problem => {
      throw new Error(`${p.name}@${p.version}: ${problem}`)
    }
    if (manifest.name !== p.name || manifest.version !== p.version) {
      refuse(`the tarball holds ${manifest.name}@${manifest.version}, fix the package.json that the build leaves`)
    }
    const overrides = Object.entries(manifest.publishConfig ?? {})
      .filter(([key, value]) => key !== 'access' || value !== 'public')
      .map(([key]) => `publishConfig.${key}`)
    if ('tag' in manifest) overrides.push('tag')
    if (overrides.length) refuse(`remove ${overrides.join(', ')} from package.json, it overrides how npm publishes`)
    const dir = await unpack(p)
    const isFile = name => fs.statSync(path.join(dir, name), { throwIfNoEntry: false })?.isFile()
    const missing = [manifest.types, ...Object.values(manifest.bin ?? {})].filter(name => name && !isFile(name))
    if (manifest.main && !isFile(manifest.main) && !isFile(`${manifest.main}.js`)) missing.push(manifest.main)
    if (missing.length) refuse(`the tarball lacks ${missing.join(', ')}; fix the build or \`files\` in package.json`)
    run('npm', [...publishArgs(p), '--dry-run'])
    const sha256 = digest(file, 'sha256', 'hex')
    checked.push({ ...p, sha256 })
    const files = fs.readdirSync(dir, { recursive: true, withFileTypes: true }).filter(entry => entry.isFile())
    const size = `${p.previousFiles ?? '?'} → ${files.length} files, ${(fs.statSync(file).size / 1024).toFixed(1)} kB`
    const changes = p.compare ? `[diff](${p.compare})` : '—'
    rows.push(
      `| \`${p.name}\` | ${p.previous} → **${p.version}** | \`${distTag(p.version)}\` | ${size} | \`${sha256}\` | ${changes} |`,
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
      'Approving the `npm` environment publishes exactly these tarballs.',
      'If the branch has a newer commit by then, nothing is published and the newer run takes over.',
      'A run from any branch but the default one ends here.',
    ].join('\n'),
  )
  output('packages', JSON.stringify(checked))
}

// npm shows a new version only after a malware scan, usually within minutes
async function served(p) {
  const deadline = Date.now() + 30 * 60_000
  for (let pause = 1; Date.now() < deadline; pause = Math.min(pause * 2, 15)) {
    const found = await onNpm(p.name, p.version).catch(() => undefined)
    if (found) return found
    await sleep(pause * 1000)
  }
  const id = `${p.name}@${p.version}`
  throw new Error(
    `npm accepted ${id} but does not serve it yet; re-run the failed jobs once \`npm view ${id}\` shows it; ` +
      'if it never does, bump the version',
  )
}

async function publish(packages) {
  // every tarball is verified before the first one is published
  packages.forEach(verified)
  // GitHub silently recreates a deleted environment without its reviewers
  const byNpm = 'any(.[]; .state == "approved" and any(.environments[]; .name == "npm"))'
  if (lookup(`actions/runs/${env.GITHUB_RUN_ID}/approvals`, byNpm) !== 'true') {
    throw new Error(
      'nobody approved this run at the `npm` environment; ' +
        'set its reviewers with scripts/npm-release-setup.sh, then re-run the failed jobs',
    )
  }
  const onRegistry = await Promise.all(packages.map(p => onNpm(p.name, p.version)))
  const missing = packages.filter((p, i) => !onRegistry[i])
  if (missing.length && lookup(`commits/${env.GITHUB_REF}`, '.sha') !== env.GITHUB_SHA) {
    throw new Error(
      `${env.GITHUB_REF_NAME} has a newer commit; ` +
        'approve the run of that commit, or dispatch the workflow on the branch if there is none',
    )
  }
  const done = []
  for (const p of packages) {
    if (missing.includes(p)) run('npm', publishArgs(p))
    const { dist } = await served(p)
    if (dist.integrity !== `sha512-${digest(tarball(p), 'sha512', 'base64')}`) {
      throw new Error(`npm holds another build of ${p.name}@${p.version}, bump the version`)
    }
    summary(`\`${p.name}@${p.version}\` is on npm`)
    done.push(p)
    output('packages', JSON.stringify(done))
  }
}

async function releaseFiles(packages) {
  const files = packages.map(verified)
  if (!env.RELEASE_ASSETS) return files
  for (const p of packages) {
    const dir = await unpack(p)
    const assets = fs
      .globSync(env.RELEASE_ASSETS, { cwd: dir })
      .map(name => path.join(dir, name))
      .filter(file => fs.statSync(file).isFile())
    if (!assets.length) console.log(`::warning::release-assets matches nothing in ${p.name}`)
    files.push(...assets)
  }
  return files
}

async function release(packages) {
  const problems = []
  for (const version of new Set(packages.map(p => p.version))) {
    const tag = `v${version}`
    const files = await releaseFiles(packages.filter(p => p.version === version))
    if (lookup(`releases/tags/${tag}`, '.id')) {
      gh('release', 'upload', tag, ...files, '--clobber')
      summary(`Added files to GitHub release \`${tag}\``)
      continue
    }
    const commit = lookup(`commits/refs/tags/${tag}`, '.sha')
    if (commit && commit !== env.GITHUB_SHA) {
      problems.push(
        `${tag} is already a tag of ${commit}, so this build of ${env.GITHUB_SHA} got no GitHub release; ` +
          'if the tag is wrong, move it and re-run the failed job',
      )
      continue
    }
    const target = commit ? ['--verify-tag'] : ['--target', env.GITHUB_SHA]
    const prerelease = distTag(version) === 'next' ? ['--prerelease'] : []
    try {
      gh('release', 'create', tag, ...files, '--title', tag, '--generate-notes', ...target, ...prerelease)
      summary(`Created GitHub release \`${tag}\``)
    } catch (error) {
      problems.push(
        `${error.stderr}\nGitHub refuses to create a tag when a workflow file changed on the branch since that commit; ` +
          `then push it yourself with \`git push origin ${env.GITHUB_SHA}:refs/tags/${tag}\` and re-run the failed job`,
      )
    }
  }
  if (problems.length) throw new Error(problems.join('\n'))
}

try {
  const commands = { plan, build, check, publish, release }
  const command = process.argv[2]
  const packages = JSON.parse(env.PACKAGES || '[]')
  // an empty list would turn a broken hand-over between jobs into a green one
  if (command !== 'plan' && !packages.length)
    throw new Error(`PACKAGES is missing or empty, ${command} has nothing to do`)
  await commands[command](packages)
} catch (error) {
  console.error(error.message)
  process.exitCode = 1
}
