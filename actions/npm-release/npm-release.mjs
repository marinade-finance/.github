import { execFileSync } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import { setTimeout as sleep } from 'node:timers/promises'

const env = process.env
const repoUrl = `https://github.com/${env.GITHUB_REPOSITORY}`
const setup = 'scripts/npm-release-setup.sh of marinade-finance/.github'
const registry = env.npm_config_registry || 'https://registry.npmjs.org'
const globalModules = execFileSync('npm', ['root', '--global'], { encoding: 'utf8' }).trim()
// npm's own libraries read versions and tarballs exactly as `npm publish` does
const npmRequire = createRequire(`${globalModules}/npm/`)
const semver = npmRequire('semver')
const pacote = npmRequire('pacote')
const tar = npmRequire('tar')
const npmDiff = npmRequire('libnpmdiff')

const output = packages => fs.appendFileSync(env.GITHUB_OUTPUT, `packages=${JSON.stringify(packages)}\n`)

function summary(text) {
  console.log(text)
  fs.appendFileSync(env.GITHUB_STEP_SUMMARY, `${text}\n`)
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
  // npm's CDN caches the package document for 5 minutes, this endpoint only for unscoped names
  const res = await fetch(`${registry}/${name.replace('/', '%2F')}/${versionOrTag}`)
  if (res.status === 404) return
  if (!res.ok) throw new Error(`the registry answered ${res.status} for ${name}, re-run the failed jobs later`)
  return res.json()
}

const id = p => `${p.name}@${p.version}`
const distTag = version => (semver.prerelease(version) ? 'next' : 'latest')
const tarballDir = path.join(env.RUNNER_TEMP, 'packages')
const tarballName = p => `${p.name.replace('@', '').replace('/', '-')}-${p.version}.tgz`
const tarball = p => path.join(tarballDir, tarballName(p))
const digest = (file, algorithm, encoding) => createHash(algorithm).update(fs.readFileSync(file)).digest(encoding)
const publishArgs = p => [
  'publish',
  tarball(p),
  '--registry',
  registry,
  // no --tag for stable versions: npm then refuses to move `latest` backwards
  ...(semver.prerelease(p.version) ? ['--tag', distTag(p.version)] : []),
]

function verifyDigest(p) {
  if (digest(tarball(p), 'sha256', 'hex') !== p.sha256) {
    throw new Error(`${tarballName(p)}: sha256 differs from the one of the check job, find out who replaced it`)
  }
}

async function unpack(p) {
  const dir = path.join(env.RUNNER_TEMP, id(p), 'package')
  await pacote.extract(tarball(p), dir)
  return dir
}

// package managers can find other files than npm in a crafted archive
function repack(p, dir, files) {
  const mtime = new Date('1985-10-26T08:15:00Z')
  const names = files.map(name => `package/${name}`)
  tar.c({ file: tarball(p), cwd: path.dirname(dir), gzip: true, portable: true, mtime, sync: true }, names)
}

function workspacePackages() {
  // without a workspace file --recursive would list every nested package.json, such as examples and fixtures
  const recursive = fs.existsSync('pnpm-workspace.yaml') ? ['--recursive'] : []
  // with engine-strict, pnpm refuses to list a repository that needs a newer Node than this job runs
  const args = ['--config.engine-strict=false', 'ls', ...recursive, '--depth', '-1', '--json']
  const listing = execFileSync('pnpm', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] })
  return JSON.parse(listing).map(entry => ({
    dir: path.relative(process.cwd(), entry.path) || '.',
    manifest: JSON.parse(fs.readFileSync(path.join(entry.path, 'package.json'), 'utf8')),
  }))
}

const dependenciesOf = manifest =>
  Object.keys({ ...manifest.dependencies, ...manifest.peerDependencies, ...manifest.optionalDependencies })

function inDependencyOrder(workspace) {
  const seen = new Set()
  const ordered = []
  const visit = entry => {
    if (seen.has(entry)) return
    seen.add(entry)
    const dependencies = dependenciesOf(entry.manifest)
    workspace.filter(({ manifest }) => dependencies.includes(manifest.name)).forEach(visit)
    ordered.push(entry)
  }
  workspace.forEach(visit)
  return ordered
}

function manifestProblems(manifest, latest, privateNames) {
  const problems = []
  if (semver.valid(manifest.version) !== manifest.version) {
    problems.push('npm would store it under another version, write it as plain semver')
  }
  if (!latest) {
    problems.push(
      'never published, and a trusted publisher needs an existing package; mark it `private`, or publish a ' +
        `placeholder 0.0.0 by hand, wait until \`npm view\` shows it, run ${setup} and re-run this job`,
    )
  }
  const { repository } = manifest
  const url = typeof repository === 'string' ? repository : repository?.url
  if (url?.replace(/^git\+/, '').replace(/(\.git)?\/?$/, '') !== repoUrl) {
    problems.push(
      `repository.url is ${url ? `\`${url}\`` : 'missing'}; npm requires an exact match, use \`git+${repoUrl}.git\``,
    )
  }
  if (manifest.scripts?.prepublishOnly) {
    problems.push(
      '`pnpm pack` does not run `prepublishOnly`, move it to `prepack`, ' +
        'or to build-command if it reads environment variables',
    )
  }
  for (const dep of dependenciesOf(manifest).filter(dep => privateNames.has(dep))) {
    problems.push(`users could not install the private \`${dep}\`, publish it or drop the dependency`)
  }
  return problems
}

// anyone with write access can move a tag or create a release, nobody can rewrite the history of the branch
function diffLink(previous) {
  const version = `"version"\\s*:\\s*"${previous}"`
  const args = ['log', '--first-parent', '--format=%H', '--pickaxe-regex', `-S${version}`, '--', '*package.json']
  const since = execFileSync('git', args, { encoding: 'utf8' }).trim().split('\n').at(-1)
  if (since) return `${repoUrl}/compare/${since}...${env.GITHUB_SHA}`
}

async function plan() {
  const workspace = inDependencyOrder(workspacePackages())
  const privateNames = new Set(workspace.filter(p => p.manifest.private).map(p => p.manifest.name))
  const packages = []
  const problems = []
  for (const { dir, manifest } of workspace) {
    const { name, version } = manifest
    if (manifest.private || !name || !version || (await onNpm(name, version))) continue
    const latest = await onNpm(name, 'latest')
    problems.push(...manifestProblems(manifest, latest, privateNames).map(problem => `${id(manifest)}: ${problem}`))
    const previous = latest?.version
    const previousFiles = latest?.dist.fileCount
    packages.push({ name, version, dir, previous, previousFiles, compare: diffLink(previous) })
  }
  if (problems.length) throw new Error(`cannot release, fix these:\n- ${problems.join('\n- ')}`)
  output(packages)
  summary(
    packages.length
      ? `To release: ${packages.map(p => `\`${id(p)}\``).join(', ')}`
      : 'Nothing to release: every public package version is on npm.',
  )
}

function build(packages) {
  if (env.BUILD_COMMAND) {
    run('bash', ['-euo', 'pipefail', '-c', env.BUILD_COMMAND])
  } else {
    const filters = packages.flatMap(p => ['--filter', `${p.name}...`])
    run('pnpm', ['--include-workspace-root', ...filters, '--if-present', 'run', 'build'])
  }
  for (const p of packages) run('pnpm', ['pack', '--pack-destination', tarballDir], p.dir)
}

async function logChanges(p) {
  const diff = await npmDiff([`${p.name}@${p.previous}`, tarball(p)], { registry })
  // GitHub's log view hides text at `[group]` and `[icon]`, and the rest of a long line looks like a new one
  const text = diff
    .replace(/[^\n -~]/g, '\ufffd')
    .replaceAll('[', '[ ')
    .replace(/.{100}(?=.)/g, '$&\n... ')
  const smallestFirst = text.split(/\n(?=diff --git )/).sort((a, b) => a.length - b.length)
  const legend = '`...` continues a line, `[ ` stands for `[`, \ufffd for anything but printable ASCII'
  console.log(`Changes in ${id(p)} (${legend}):\n${smallestFirst.join('\n')}`)
}

async function check(packages) {
  const checked = []
  const rows = []
  for (const p of packages) {
    const file = tarball(p)
    const refuse = problem => {
      throw new Error(`${id(p)}: ${problem}`)
    }
    const dir = await unpack(p)
    const isFile = name => fs.statSync(path.join(dir, name), { throwIfNoEntry: false })?.isFile()
    const files = fs.readdirSync(dir, { recursive: true }).filter(isFile)
    const odd = files.find(name => /[^\w@./-]/.test(name))
    if (odd)
      refuse(`rename \`${odd}\`, use only A-Z, a-z, 0-9 and _@./-: package managers can read other names differently`)
    repack(p, dir, files)
    const manifest = await pacote.manifest(file, { fullMetadata: true, fullReadJson: true })
    if (manifest.name !== p.name || manifest.version !== p.version) {
      refuse(`the tarball holds ${id(manifest)}, fix the package.json that the build leaves`)
    }
    const overrides = Object.entries(manifest.publishConfig ?? {})
      .filter(([key, value]) => key !== 'access' || value !== 'public')
      .map(([key]) => `publishConfig.${key}`)
    if ('tag' in manifest) overrides.push('tag')
    if (overrides.length) refuse(`remove ${overrides.join(', ')} from package.json, it overrides how npm publishes`)
    if (fs.existsSync(path.join(dir, '.git'))) refuse('the tarball holds `.git`, drop it from `files` in package.json')
    const missing = [manifest.types, ...Object.values(manifest.bin ?? {})].filter(name => name && !isFile(name))
    if (manifest.main && !isFile(manifest.main) && !isFile(`${manifest.main}.js`)) missing.push(manifest.main)
    if (missing.length) {
      refuse(`the tarball lacks ${missing.join(', ')}; fix package.json (main, types, bin, files) or the build`)
    }
    execFileSync('npm', [...publishArgs(p), '--dry-run', '--loglevel=error'])
    await logChanges(p)
    const sha256 = digest(file, 'sha256', 'hex')
    checked.push({ ...p, sha256 })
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
      '| package | latest → new | dist-tag | tarball | sha256 | source changes |',
      '|---|---|---|---|---|---|',
      ...rows,
      '',
      'Approving the `npm` environment publishes exactly these tarballs.',
      'The log of this job shows what changed in their files.',
      'If the branch has a newer commit by then, nothing is published and the newer run takes over.',
      'A run from any branch but the default one ends here.',
    ].join('\n'),
  )
  output(checked)
}

// npm shows a new version only after a malware scan, usually within minutes
async function served(p) {
  const deadline = Date.now() + 30 * 60_000
  while (Date.now() < deadline) {
    const found = await onNpm(p.name, p.version).catch(() => undefined)
    if (found) return found
    await sleep(15_000)
  }
  throw new Error(
    `npm accepted ${id(p)} but does not serve it yet; re-run the failed jobs once \`npm view ${id(p)}\` shows it; ` +
      'if it never does, bump the version',
  )
}

function npmPublish(p) {
  try {
    run('npm', publishArgs(p))
  } catch {
    throw new Error(
      `npm refused ${id(p)}, see the job log. ENEEDAUTH: its trusted publisher is missing or expired, ` +
        `run ${setup} for it. E409 "previously staged version": npm has this version already, ` +
        `wait until \`npm view ${id(p)}\` shows it. Then re-run the failed jobs`,
    )
  }
}

async function publish(packages) {
  packages.forEach(verifyDigest)
  // GitHub silently recreates a deleted environment without its reviewers
  const approved = 'any(.[]; .state == "approved" and any(.environments[]; .name == "npm"))'
  if (lookup(`actions/runs/${env.GITHUB_RUN_ID}/approvals`, approved) !== 'true') {
    throw new Error(
      'nobody approved this run at the `npm` environment; ' +
        `set its reviewers with ${setup}, then re-run the failed jobs`,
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
    if (missing.includes(p)) npmPublish(p)
    const { dist } = await served(p)
    if (dist.integrity !== `sha512-${digest(tarball(p), 'sha512', 'base64')}`) {
      throw new Error(
        `npm holds another build of ${id(p)}; dispatch the workflow to release the rest, ` +
          'or bump the version to release this build',
      )
    }
    summary(`\`${id(p)}\` is on npm`)
    done.push(p)
    output(done)
  }
}

async function releaseFiles(packages) {
  const files = packages.map(tarball)
  if (!env.RELEASE_ASSETS) return files
  for (const p of packages) {
    const dir = await unpack(p)
    const assets = fs
      .globSync(env.RELEASE_ASSETS, { cwd: dir })
      .map(name => path.join(dir, name))
      .filter(file => fs.statSync(file).isFile())
    if (!assets.length) summary(`\`release-assets\` matches nothing in \`${p.name}\``)
    files.push(...assets)
  }
  return files
}

async function release(packages) {
  packages.forEach(verifyDigest)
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
          'if the tag is wrong, move it and re-run the failed job, otherwise leave it',
      )
      continue
    }
    const target = commit ? ['--verify-tag'] : ['--target', env.GITHUB_SHA]
    const prerelease = semver.prerelease(version) ? ['--prerelease'] : []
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
  if (problems.length) throw new Error(problems.join('\n\n'))
}

// the diff prints names and contents from the tarballs, and the runner would execute a command hidden in them
console.error(`::stop-commands::${randomUUID()}`)
try {
  const commands = { plan, build, check, publish, release }
  const command = process.argv[2]
  const packages = JSON.parse(env.PACKAGES || '[]')
  if (command !== 'plan' && !packages.length)
    throw new Error(`PACKAGES is missing or empty, ${command} has nothing to do`)
  await commands[command](packages)
} catch ({ message, cause }) {
  summary(cause ? `${message}: ${cause.message || cause.code}, re-run the failed jobs later` : message)
  process.exitCode = 1
}
