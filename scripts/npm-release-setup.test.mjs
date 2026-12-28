import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { after, test } from 'node:test'

const script = new URL('./npm-release-setup.sh', import.meta.url).pathname
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'npm-release-setup-'))
after(() => fs.rmSync(tmp, { recursive: true, force: true }))

// gh and npm in one file: records the call, keeps the GitHub state, filters answers with jq as `gh --jq` does
const stub = `#!${process.execPath}
const fs = require('fs')
const tool = require('path').basename(process.argv[1])
const args = process.argv.slice(2)
const state = JSON.parse(fs.readFileSync(process.env.STATE))
state.calls.push([tool, ...args].join(' '))
const save = () => fs.writeFileSync(process.env.STATE, JSON.stringify(state))
const fail = () => { save(); process.exit(1) }
const option = name => args.includes(name) ? args[args.indexOf(name) + 1] : undefined
const answer = json => process.stdout.write(option('--jq')
  ? require('child_process').execFileSync('jq', ['-r', option('--jq')], { input: JSON.stringify(json) })
  : JSON.stringify(json))
if (tool === 'npm') {
  if (args[0] === '--version') console.log('11.19.1')
  else if (args.join(' ').includes(state.failNpm)) fail()
} else {
  const method = option('-X') || (args.includes('-f') ? 'POST' : 'GET')
  const url = args.find(arg => /^(repos|orgs|users)\\//.test(arg)).split('?')[0]
  const policies = 'repos/Org/Repo/environments/npm/deployment-branch-policies'
  if (url.toLowerCase() === 'repos/org/repo') answer({ full_name: 'Org/Repo', default_branch: 'main' })
  else if (url === 'orgs/Org/teams/core') answer({ id: 7 })
  else if (method === 'PUT' && url === 'repos/Org/Repo/environments/npm') {
    state.put = JSON.parse(fs.readFileSync(0))
    const reviewers = state.dropReviewer ? [] : state.put.reviewers.map(r => ({ type: r.type, reviewer: { id: r.id } }))
    const rules = reviewers.length ? [{ type: 'required_reviewers', reviewers }] : []
    answer({
      can_admins_bypass: state.keepBypass || state.put.can_admins_bypass,
      protection_rules: [{ type: 'branch_policy' }, ...rules],
    })
  } else if (method === 'GET' && url === policies && !state.failList) {
    const size = args.includes('--paginate') ? state.policies.length : 2
    for (let i = 0; i === 0 || i < size; i += 2) answer({ branch_policies: state.policies.slice(i, i + 2) })
  } else if (method === 'POST' && url === policies) {
    state.policies.push({ id: 99, name: option('-f').slice('name='.length), type: args.at(-1).slice('type='.length) })
    answer({})
  } else if (method === 'DELETE' && url.startsWith(policies + '/')) {
    state.policies = state.policies.filter(p => p.id !== Number(url.split('/').at(-1)))
    console.log('empty answer that gh would page')
  } else fail()
}
save()
`

function run(initial = {}, args = ['org/repo', 'Org/core', '@org/a', '@org/b']) {
  const dir = fs.mkdtempSync(path.join(tmp, 'run-'))
  for (const name of ['gh', 'npm']) fs.writeFileSync(path.join(dir, name), stub, { mode: 0o755 })
  fs.writeFileSync(path.join(dir, 'sleep'), '#!/bin/sh\n', { mode: 0o755 })
  const file = path.join(dir, 'state.json')
  fs.writeFileSync(file, JSON.stringify({ calls: [], policies: [], ...initial }))
  const env = { PATH: `${dir}:/usr/local/bin:/usr/bin:/bin`, STATE: file }
  const result = spawnSync('bash', [script, ...args], { env, encoding: 'utf8' })
  const state = JSON.parse(fs.readFileSync(file))
  const npm = state.calls.filter(call => call.startsWith('npm ') && call !== 'npm --version')
  return { ...result, ...state, npm }
}

const npmCalls = name => [
  `npm access set mfa=publish ${name}`,
  `npm trust github ${name} --file release.yml --repo Org/Repo --env npm --allow-publish --yes`,
  `npm trust list ${name}`,
  `npm access list collaborators ${name}`,
]
const only = policies => policies.map(p => `${p.type} ${p.name}`)

test('a clean run sets up the environment and every package', () => {
  const r = run()
  assert.equal(r.status, 0, r.stderr)
  assert.deepEqual(r.put, {
    can_admins_bypass: false,
    prevent_self_review: false,
    reviewers: [{ type: 'Team', id: 7 }],
    deployment_branch_policy: { protected_branches: false, custom_branch_policies: true },
  })
  assert.deepEqual(only(r.policies), ['branch main'])
  assert.ok(!r.calls.some(call => call.includes('DELETE')))
  assert.deepEqual(r.npm, [...npmCalls('@org/a'), ...npmCalls('@org/b')])
  assert.match(r.stdout, /expires a publisher that has not published within 2 days/)
  for (const name of ['@org/a', '@org/b']) {
    const revoke =
      'Revoke every publisher but Org/Repo, release.yml, environment npm: ' + `npm trust revoke ${name} --id <id>`
    assert.ok(r.stdout.includes(revoke), r.stdout)
  }
})

test('a team without organization stops before any call', () => {
  const r = run({}, ['org/repo', 'core', '@org/a'])
  assert.equal(r.status, 1)
  assert.match(r.stderr, /org\/team/)
  assert.deepEqual(r.calls, [])
})

test('a team dropped by GitHub stops before npm and prints the grant command', () => {
  const r = run({ dropReviewer: true })
  assert.equal(r.status, 1)
  assert.deepEqual(r.npm, [])
  assert.match(r.stderr, /gh api -X PUT orgs\/Org\/teams\/core\/repos\/Org\/Repo -f permission=pull/)
})

test('administrator bypass left on stops before npm', () => {
  const r = run({ keepBypass: true })
  assert.equal(r.status, 1)
  assert.deepEqual(r.npm, [])
  assert.match(r.stderr, /can_admins_bypass=true/)
  assert.doesNotMatch(r.stderr, /permission=pull/)
})

test('a failing policy list stops before npm', () => {
  const r = run({ failList: true })
  assert.equal(r.status, 1)
  assert.deepEqual(r.npm, [])
})

test('foreign policies on every page are deleted and the right one is kept', () => {
  const names = ['branch dev', 'tag main', 'branch release/*', 'tag v*', 'branch main', 'branch mai']
  const r = run({ policies: names.map((n, id) => ({ id, type: n.split(' ')[0], name: n.split(' ')[1] })) })
  assert.equal(r.status, 0, r.stderr)
  assert.deepEqual(r.policies, [{ id: 4, type: 'branch', name: 'main' }])
  assert.doesNotMatch(r.stdout, /gh would page/)
})

test('a failing npm command does not stop the rest and is named at the end', () => {
  const r = run({ failNpm: 'trust github @org/a' })
  assert.equal(r.status, 1)
  assert.deepEqual(r.npm, [...npmCalls('@org/a'), ...npmCalls('@org/b')])
  const summary = r.stderr.split('These commands failed:')[1]
  assert.match(summary, /npm trust github @org\/a /)
  assert.doesNotMatch(summary, /@org\/b/)
  assert.match(r.stderr, /keep it only if a release went through it/)
  assert.match(r.stderr, /expired it without showing it/)
})

test('a misplaced --dry-run is a usage error before any call', () => {
  const r = run({}, ['org/repo', 'Org/core', '--dry-run', '@org/a'])
  assert.equal(r.status, 2)
  assert.match(r.stderr, /^usage:/)
  assert.deepEqual(r.calls, [])
})

test('--dry-run looks up on GitHub and changes nothing', () => {
  const r = run({}, ['--dry-run', 'org/repo', 'Org/core', '@org/a'])
  assert.equal(r.status, 0, r.stderr)
  const lookups = r.calls.map(call => call.split(' ').slice(0, 3).join(' '))
  assert.deepEqual(lookups, ['gh api repos/org/repo', 'gh api orgs/Org/teams/core'])
  assert.match(r.stdout, /npm trust github @org\/a .*--repo Org\/Repo/)
})
