import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { after, test } from 'node:test'

const script = new URL('./npm-release-setup.sh', import.meta.url).pathname
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'npm-release-setup-'))
after(() => fs.rmSync(tmp, { recursive: true, force: true }))

// gh and npm in one file: logs the call, a request body on the next line, and answers for GitHub from $GITHUB
const stub = `#!${process.execPath}
const fs = require('fs')
const args = process.argv.slice(2)
const call = [require('path').basename(process.argv[1]), ...args].join(' ')
fs.appendFileSync(process.env.LOG, call + '\\n' + (args.includes('--input') ? fs.readFileSync(0) : ''))
if (call.includes(process.env.FAIL)) process.exit(1)
if (call.startsWith('npm ')) return args.includes('--help') && console.log('--allow-publish')
const option = (name, otherwise) => args.includes(name) ? args[args.indexOf(name) + 1] : otherwise
const route = args.find(arg => /^(repos|orgs)\\//.test(arg))
const pages = [JSON.parse(process.env.GITHUB)[option('-X', 'GET') + ' ' + route] ?? 'an answer to discard'].flat()
for (const page of args.includes('--paginate') ? pages : pages.slice(0, 1))
  process.stdout.write(require('child_process').execFileSync('jq', ['-r', option('--jq', '.')], { input: JSON.stringify(page) }))
`
for (const name of ['gh', 'npm']) fs.writeFileSync(path.join(tmp, name), stub, { mode: 0o755 })
fs.writeFileSync(path.join(tmp, 'sleep'), '#!/bin/sh\n', { mode: 0o755 })

const environment = 'repos/Org/Repo/environments/npm'
const policies = `${environment}/deployment-branch-policies`
const saved = (can_admins_bypass, reviewers) => ({
  can_admins_bypass,
  protection_rules: [{ type: 'branch_policy' }, { type: 'required_reviewers', reviewers }],
})
const core = { type: 'Team', reviewer: { id: 7 } }
const rules = 'GET repos/Org/Repo/rules/branches/main'
const team = { minimum_approvals: 1, file_patterns: ['*'] }
const review = (changes = {}) => ({
  type: 'pull_request',
  parameters: {
    dismiss_stale_reviews_on_push: true,
    require_last_push_approval: true,
    required_reviewers: [team],
    ...changes,
  },
})
const github = {
  'GET repos/org/repo': { full_name: 'Org/Repo', default_branch: 'main' },
  'GET orgs/Org/teams/core': { id: 7 },
  [rules]: [[{ type: 'deletion' }, review()]],
  [`PUT ${environment}`]: saved(false, [core]),
  [`GET ${policies}`]: { branch_policies: [] },
}

function run({ args = ['org/repo', 'core', '@org/a', '@org/b'], answers = {}, fail = 'nothing' } = {}) {
  const LOG = path.join(fs.mkdtempSync(path.join(tmp, 'run-')), 'calls')
  fs.writeFileSync(LOG, '')
  const env = { PATH: `${tmp}:/usr/local/bin:/usr/bin:/bin`, LOG, FAIL: fail }
  env.GITHUB = JSON.stringify({ ...github, ...answers })
  const result = spawnSync('bash', [script, ...args], { env, encoding: 'utf8' })
  const calls = fs.readFileSync(LOG, 'utf8').split('\n').filter(Boolean)
  const matching = pattern => calls.filter(call => pattern.test(call))
  return {
    ...result,
    calls,
    npm: matching(/^npm .* @org/),
    changes: matching(/-X (POST|DELETE)/),
    body: matching(/^{/)[0],
  }
}

const npmCalls = name => [
  `npm access set mfa=publish ${name}`,
  `npm trust github ${name} --file release.yml --repo Org/Repo --env npm --allow-publish --yes`,
  `npm trust list ${name}`,
  `npm access list collaborators ${name}`,
]

test('a clean run sets up the environment and every package', () => {
  const r = run()
  assert.equal(r.status, 0, r.stderr)
  assert.deepEqual(JSON.parse(r.body), {
    can_admins_bypass: false,
    prevent_self_review: false,
    reviewers: [{ type: 'Team', id: 7 }],
    deployment_branch_policy: { protected_branches: false, custom_branch_policies: true },
  })
  assert.deepEqual(r.changes, [`gh api -X POST ${policies} -f name=main -f type=branch`])
  assert.deepEqual(r.npm, [...npmCalls('@org/a'), ...npmCalls('@org/b')])
  assert.match(r.stdout, /expires a publisher that has not published within 2 days/)
  for (const name of ['@org/a', '@org/b']) {
    const revoke = `Revoke every publisher but Org/Repo, release.yml, environment npm: npm trust revoke ${name} --id <id>`
    assert.ok(r.stdout.includes(revoke), r.stdout)
  }
})

test('an npm without permission flags stops before any other call', () => {
  const r = run({ fail: 'trust github --help' })
  assert.equal(r.status, 1)
  assert.match(r.stderr, /Need npm >= 11\.15\.0/)
  assert.deepEqual(r.calls, ['npm trust github --help'])
})

test('a branch with a weaker review rule stops before any change', () => {
  const answer = branchRules => ({ answers: { [rules]: [branchRules] } })
  const rulesets = [
    [review({ dismiss_stale_reviews_on_push: false })],
    [review({ require_last_push_approval: false })],
    [review({ required_reviewers: [] })],
    [review({ required_reviewers: [{ ...team, minimum_approvals: 0 }] })],
    [review({ required_reviewers: [{ ...team, file_patterns: ['.github/**'] }] })],
    [{ type: 'deletion' }],
  ]
  for (const options of [...rulesets.map(answer), { fail: 'rules/branches' }]) {
    const r = run(options)
    assert.equal(r.status, 1)
    assert.match(
      r.stderr,
      /main of Org\/Repo needs a team's approval for all files.*dismisses stale approvals: set all/,
    )
    assert.match(r.calls.at(-1), /rules\/branches\/main/)
  }
})

function stopsBeforeNpm(options, advice) {
  const r = run(options)
  assert.equal(r.status, 1)
  assert.match(r.stderr, advice)
  assert.deepEqual(r.npm, [])
}

test('a team dropped by GitHub stops before npm and prints the grant command', () => {
  const answers = { [`PUT ${environment}`]: saved(false, []) }
  stopsBeforeNpm({ answers }, /gh api -X PUT orgs\/Org\/teams\/core\/repos\/Org\/Repo -f permission=pull/)
})

test('administrator bypass left on stops before npm', () => {
  const answers = { [`PUT ${environment}`]: saved(true, [core]) }
  stopsBeforeNpm({ answers }, /Admins can bypass .*turn that off and run again: \S+\/settings\/environments/)
})

test('a failing policy list stops before npm', () => {
  stopsBeforeNpm({ fail: policies }, /Cannot list the branch policies/)
})

test('foreign policies on every page are deleted and the right one is kept', () => {
  const page = (...rules) => ({ branch_policies: rules.map(([id, type, name]) => ({ id, type, name })) })
  const first = page([1, 'branch', 'dev'], [2, 'tag', 'main'], [3, 'branch', 'release/*'])
  const second = page([4, 'tag', 'v*'], [5, 'branch', 'main'], [6, 'branch', 'mai'])
  const r = run({ answers: { [`GET ${policies}`]: [first, second] } })
  assert.equal(r.status, 0, r.stderr)
  assert.deepEqual(
    r.changes,
    [1, 2, 3, 4, 6].map(id => `gh api -X DELETE ${policies}/${id}`),
  )
  assert.doesNotMatch(r.stdout, /an answer to discard/)
})

test('a failing npm command does not stop the rest and is named at the end', () => {
  const r = run({ fail: 'trust github @org/a' })
  assert.equal(r.status, 1)
  assert.deepEqual(r.npm, [...npmCalls('@org/a'), ...npmCalls('@org/b')])
  const summary = r.stderr.split('These commands failed:')[1]
  assert.match(summary, /npm trust github @org\/a /)
  assert.doesNotMatch(summary, /@org\/b/)
  assert.match(r.stderr, /keep it only if a release went through it/)
  assert.match(r.stderr, /expired it without showing it/)
})

test('a misplaced --dry-run is a usage error before any call', () => {
  const r = run({ args: ['org/repo', 'core', '--dry-run', '@org/a'] })
  assert.equal(r.status, 2)
  assert.match(r.stderr, /^usage:/)
  assert.deepEqual(r.calls, [])
})

test('--dry-run looks up on GitHub and changes nothing', () => {
  const r = run({ args: ['--dry-run', 'org/repo', 'core', '@org/a'] })
  assert.equal(r.status, 0, r.stderr)
  const lookups = r.calls.map(call => call.split(' ').slice(0, 3).join(' '))
  assert.deepEqual(lookups, [
    'gh api repos/org/repo',
    'gh api repos/Org/Repo/rules/branches/main',
    'gh api orgs/Org/teams/core',
  ])
  assert.match(r.stdout, /npm trust github @org\/a .*--repo Org\/Repo/)
})
