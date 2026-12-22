# GitHub org wide setup

Shared GitHub Actions workflows and configuration for Marinade repositories.

## Static analysis

A reusable workflow that runs static analysis on Rust and Anchor codebases. It auto-detects what to run based on repo contents:

| Tool | Purpose | Runs when |
| --- | --- | --- |
| **clippy** | Rust linter (idioms, perf, common bugs, anti-patterns) | `<rust-workspace>/Cargo.toml` present (workspace root manifest) and resolving to ≥1 package |
| **cargo-deny** | Supply chain: RustSec CVE advisories, license allowlist, banned/yanked crates, duplicates | `<rust-workspace>/Cargo.toml` present (workspace root manifest) and resolving to ≥1 package |
| **Sec3 X-Ray** | Solana dataflow analyzer: signer/owner checks, PDA seed reuse, arbitrary CPI, account substitution, lamport math overflow | `<anchor-workspace>/Anchor.toml` present and the workspace resolving to ≥1 package |
| **solana-lints** | otter-sec Dylint-based Anchor pattern lints (insecure init, bump seed canonicalization, audit-derived antipatterns) | `<anchor-workspace>/Anchor.toml` present and the workspace resolving to ≥1 package |

Reproducible builds are **not** part of this workflow — see [Verifiable build](#verifiable-build-verifiable-buildyml) below for why, and how to enable them per repo.

Anchor detection is `Anchor.toml`-only — Cargo dependencies on `anchor-lang` / `anchor-client` are not used as a signal, since off-chain services that pull in Anchor crates for deserialization are not Anchor programs.

A missing `Cargo.toml`, or one resolving to zero packages — a virtual manifest whose `members` glob matches nothing, as in a TypeScript repo that keeps one so Anchor can run — counts as no Rust, even next to an `Anchor.toml`, because every cargo job aborts on it. Detection fails open: if `cargo metadata` cannot read the manifest at all, the jobs run and report the real problem themselves.

### Usage (default)

In a consuming repo, add `.github/workflows/static-analysis.yml`:

```yaml
name: Static Analysis
on:
  pull_request:
  push:
    branches: [main]
jobs:
  static-analysis:
    uses: marinade-finance/.github/.github/workflows/static-analysis.yml@main
```

That's it. The workflow handles detection and skips jobs that don't apply.

### Usage (with overrides)

```yaml
name: Static Analysis
on:
  pull_request:
  push:
    branches: [main]
jobs:
  static-analysis:
    uses: marinade-finance/.github/.github/workflows/static-analysis.yml@main
    with:
      clippy-deny-warnings: false        # non-blocking during initial cleanup
      rust-workspace: ./rust             # off-chain Rust crate
      anchor-workspace: ./on-chain       # Anchor.toml + programs/ live here
      run-solana: 'false'                # force-disable even if Anchor.toml exists
```

### Inputs

All inputs are optional.

| Input | Default | Purpose |
| --- | --- | --- |
| `run-rust` | `auto` | Force on/off: `'true'` / `'false'` / `'auto'` |
| `run-solana` | `auto` | Force on/off: `'true'` / `'false'` / `'auto'` |
| `rust-workspace` | `.` | Path to Rust workspace root (must contain `Cargo.toml` for clippy/cargo-deny to run) |
| `anchor-workspace` | `""` (= `rust-workspace`) | Path to Anchor workspace root (must contain `Anchor.toml`). Set when Anchor lives outside the Rust workspace |
| `anchor-programs-path` | `""` (= `programs`, resolved relative to `anchor-workspace`) | Path Sec3 X-Ray scans and whose workspace packages solana-lints lints (the whole workspace when none are found there), resolved relative to `anchor-workspace`. Override only if your programs live somewhere other than `programs/` under the Anchor workspace |
| `rust-toolchain` | `stable` | Toolchain for clippy |
| `solana-lints-toolchain` | `nightly-2025-09-18` | Nightly for the dylint lints; must match the lints repo's own `rust-toolchain`. Forced via `RUSTUP_TOOLCHAIN` so a workspace pin can't override it |
| `clippy-deny-warnings` | `true` | Set `false` during initial cleanup |
| `xray-version` | `v0.0.6` | Sec3 X-Ray release tag to install |
| `xray-sha256` | `""` (skip) | SHA256 of the X-Ray linux-amd64 tarball. When set, the downloaded archive is verified against this checksum before extraction. Strongly recommended for supply-chain safety; leave empty to skip verification (a warning is logged) |
| `xray-required` | `false` | Fail the `sec3-xray` job when the X-Ray scan step fails. When `false`, failures show as annotations and the job stays green; install failures still fail it |
| `anchor-cli-version` | `0.31.1` | `anchor-cli` version installed for the sec3-xray job (X-Ray shells out to `anchor` for IDL extraction) |
| `solana-lints-repo` | `https://github.com/otter-sec/anchor-lints.git` | Git URL of the dylint lints to build, passed straight to `git clone`. otter-sec is actively maintained, Anchor-focused, and a single Cargo workspace; the legacy `crytic`/`trailofbits` `solana-lints` is dormant and stuck on `nightly-2025-01-09` (rustc 1.86), too old for workspaces whose deps need rustc 1.88+ |
| `solana-lints-ref` | (pinned SHA) | Git ref of `solana-lints-repo` to build lints from; must be compatible with `solana-lints-toolchain`, so bump the two together |
| `cargo-dylint-version` | `6.3.1` | `cargo-dylint` / `dylint-link` version installed for the solana-lints job. Its driver must accept the lints' dylint ABI (`DYLINT_VERSION` 0.1.0, shared by dylint 5.x and 6.x). 6.3.0+ is required because Clippy renamed its default branch to `main` and older drivers fail to build |
| `deny-config` | `…/main/deny.toml` | URL of the cargo-deny config to fetch. Override to pin policy to a tag/SHA |

### Shared config

`cargo-deny` uses the [`deny.toml`](./deny.toml) at the root of this repo, fetched at workflow runtime via the `deny-config` URL input. By default it points at `main`, so a policy change here takes effect immediately for every consumer — useful for security advisory updates, but it does mean the workflow's pinned ref alone (e.g. `@v1`) does not fully pin behavior. To pin policy too, override `deny-config`:

```yaml
with:
  deny-config: https://raw.githubusercontent.com/marinade-finance/.github/v1/deny.toml
```

To propose a change to the shared policy (license allowlist, advisory ignore list, etc.), open a PR against this repo.

### Private Cargo git dependencies

Git dependencies on private org repos (`ssh://git@github.com/marinade-finance/...`, `git@github.com:...` or `https://github.com/...`) are fetched with a short-lived token from a GitHub App. Without the two secrets below, the workflow behaves as before and only public dependencies resolve.

1. Create a GitHub App owned by the org with **Repository permissions → Contents: Read-only** and nothing else, no webhook. Generate a private key.
2. Install it on the org, limited to the repos that are used as git dependencies (e.g. `unstake`).
3. Add org **Actions** secrets `CARGO_GIT_APP_CLIENT_ID` and `CARGO_GIT_APP_PRIVATE_KEY` with repository access **Private repositories**, so every private repo can use them and public repos never see them. If the token cannot be created, the jobs warn and continue as if the secrets were absent.
4. For Dependabot:
   - Add the same two secrets as org **Dependabot** secrets: workflows triggered by Dependabot PRs only see Dependabot secrets.
   - Under org **Settings → Code security → Global settings → Grant Dependabot access to private repositories**, add the dependency repos, so Dependabot's own update runs can resolve them.

The required workflow passes secrets through with `secrets: inherit`; a repo calling `static-analysis.yml` directly needs the same. In `clippy` the token is revoked after `cargo fetch`, before any dependency build script runs, and clippy then runs with `CARGO_NET_OFFLINE=true`.

### Local-dev mirror

To catch issues before pushing, add a `Makefile` target in your repo. `make` defaults to `/bin/sh` on most systems, so the deny.toml is downloaded to a temp file rather than passed via process substitution:

```makefile
DENY_CONFIG_URL := https://raw.githubusercontent.com/marinade-finance/.github/main/deny.toml

.PHONY: check
check:
	cargo clippy --all-targets --all-features -- -D warnings
	@DENY_TMP=$$(mktemp) && \
	  curl -fsSL $(DENY_CONFIG_URL) -o $$DENY_TMP && \
	  cargo deny --config $$DENY_TMP check; \
	  rc=$$?; rm -f $$DENY_TMP; exit $$rc
```

### Versioning

While the workflow is unstable it lives at `@main`. Once stable, a `v1` tag will be cut and consumers should migrate from `@main` to `@v1` so unrelated changes to `main` cannot break every consumer at once.

Note that pinning the workflow ref alone does **not** pin `deny.toml` — see [Shared config](#shared-config) above for how to pin the cargo-deny policy as well.

### Dependabot

This repo's [`dependabot.yml`](./.github/dependabot.yml) updates pinned action SHAs monthly. Consuming repos should exclude `dtolnay/rust-toolchain` from Dependabot updates (it has only a `master` branch, no version tags), e.g.:

```yaml
ignore:
  - dependency-name: 'dtolnay/rust-toolchain'
```

### Branch protection

After rolling out, add the relevant jobs as required status checks in each consumer repo:

- All Rust repos: `clippy`, `cargo-deny`
- Anchor repos: also `solana-lints`, and `sec3-xray` when `xray-required` is `true` (repo variable `STATIC_ANALYSIS_XRAY_REQUIRED` for the org-required workflow); otherwise it stays green

Skipped jobs render as gray "skipped" rather than failures, so a TS-only repo with this workflow still goes green.

## Verifiable build (`verifiable-build.yml`)

A **separate** reusable workflow that produces the reproducible BPF build: a sha256 bytecode hash table in the run summary, plus a `verifiable-build-<sha>` artifact containing `target/deploy/*.so` (90 days by default). The build runs inside the Solana Foundation's `solanafoundation/solana-verifiable-build` Docker image, driven by Ellipsis Labs's `solana-verify build`, so the output is bit-for-bit reproducible.

It is deliberately **not** part of `static-analysis.yml`. Static analysis is attached through an org ruleset, and rulesets only trigger a required workflow on `pull_request` / `merge_group` — so a build gated on release tags or `workflow_dispatch` could never fire that way. Each program repo therefore commits its own caller at `.github/workflows/verifiable-build.yml`:

```yaml
name: Verifiable Build
on:
  workflow_dispatch:
  push:
    tags:
      - 'v*'
permissions:
  contents: read
concurrency:
  group: verifiable-build-${{ github.ref }}
  cancel-in-progress: false
jobs:
  verifiable-build:
    uses: marinade-finance/.github/.github/workflows/verifiable-build.yml@main
    with:
      library-name: 'my_program'
```

`concurrency` must be declared in the caller: a called workflow evaluates it in the caller's context, so a shared group name deadlocks it against the calling run.

| Input | Default | Purpose |
| --- | --- | --- |
| `library-name` | — | Crate to build. Required for any workspace whose members are not all SBF-buildable, or `solana-verify` builds the workspace root and fails on the first CLI or client crate |
| `base-image` | derived from `Cargo.lock` | Build image. Set it when the derived one cannot build the repo |
| `solana-verify-version` | `0.4.15` | A bump can change the bytecode hash |
| `cargo-args` | — | Appended after `--`. Needed by programs that bake build-time env into the binary |
| `verify-onchain` | `true` | Compare the built hash against deployed bytecode; fails on mismatch |
| `programs-section` | `mainnet` | Which `[programs.<cluster>]` table to read IDs from |
| `program-ids` | — | Override the IDs instead of reading `Anchor.toml` |
| `rpc-url` | `https://api.mainnet-beta.solana.com` | RPC endpoint for fetching deployed bytecode |
| `fail-on-mismatch` | `true` | Set false to report without failing |
| `anchor-workspace` | `.` | Anchor workspace root |
| `artifact-retention-days` | `90` | Retention for the uploaded `.so` |

### Per-repo values

Measured against each repo's real `Cargo.lock` and mainnet deployment.

| Repo | `library-name` | `base-image` | `solana-verify-version` | Tag trigger | On-chain verification |
| --- | --- | --- | --- | --- | --- |
| `validator-bonds` | `validator_bonds` | derived `2.3.0` | default | `contract-v*` | default (`[programs.mainnet]`) |
| `marinade-config` | `marinade_config` | **`4.0.3`** — 2.x/3.x images ship Rust 1.84, too old for its edition-2024 crates | **`0.4.11`** — produced the recorded hash | `v*` | default (`[programs.mainnet]`) |
| `distributor` | `merkle_distributor` | derived `2.3.0` | default | `v*` | default (`[programs.mainnet]`) |
| `native-staking` | `marinade_native_proxy` | derived `2.1.11` | default | `mainnet-*` | **`verify-onchain: false`** — Anchor.toml declares only `[programs.localnet]` |
| `solana-randomness-registry` | `randomness_registry` | derived `2.2.1` | **`0.4.4`** — pinned by the workflow it replaced | `v*` | **`verify-onchain: false`** — Anchor.toml declares only `[programs.localnet]` |
| `atomic-swap-contract` | `atomic_swap` | derived `2.3.0` | default | `v*` | **`programs-section: devnet`** — Anchor.toml declares no `[programs.mainnet]` |
| `liquid-staking-program` | `marinade_finance` | **none published** for its `1.15.2` lockfile | — | not adopting | — |
| `directed-stake` | `directed_stake` | **none published** for its `1.15.2` lockfile | — | not adopting | — |

`verify-onchain` defaults to true and fails rather than passing green when it can resolve no program IDs, so a repo whose `Anchor.toml` has no `[programs.mainnet]` must set one of the values above before the workflow can run. The error names which `[programs.*]` tables the repo does declare and which of the three remedies applies.

`solana-verify` picks its image from the `solana-program` version in `Cargo.lock`, not `Anchor.toml`'s `solana_version`; those disagree in four of these repos, so the workflow resolves it, logs it, and passes `--base-image` explicitly.

## Verify deployments (manual)

A separate manually-triggered reusable workflow (`verify-deployments.yml`) builds the program(s) verifiably and compares the resulting hash against every cluster declared in `Anchor.toml`'s `[programs.<cluster>]` sections. Results are rendered as a per-cluster status matrix in the run summary: ✅ match, ❌ mismatch, ❌ could not read deployed bytecode, ❌ no RPC URL for the cluster, ❌ no built artifact of that name, ⏭ skipped (localnet).

Add a thin wrapper in any Anchor consumer repo:

```yaml
name: Verify deployments
on:
  workflow_dispatch:
jobs:
  verify:
    uses: marinade-finance/.github/.github/workflows/verify-deployments.yml@main
    with:
      library-name: my_program   # the crate's [lib] name, not the package name; required unless every workspace member is SBF-buildable
```

Then trigger it from the **Actions** tab. RPC URLs default to the public Solana endpoints (`https://api.mainnet-beta.solana.com` and the devnet/testnet equivalents) rather than CLI monikers, so resolution never depends on a Solana CLI config on the runner; override per-cluster via the `mainnet-rpc-url` / `devnet-rpc-url` / `testnet-rpc-url` inputs if you need a private RPC. `[programs.localnet]` entries are skipped (no deployment to compare against) — but a repo declaring *only* `[programs.localnet]` has nothing to verify at all, and `require-programs-section` defaults to true, so this job hard-fails there. Those repos want `require-programs-section: false`; see the On-chain verification column above.

`fail-on-mismatch` defaults to true, but only the clusters in `blocking-clusters` (default `mainnet mainnet-beta`) can fail the job. One local build cannot match two clusters holding different deployments, so a repo declaring the same program under both mainnet and devnet would otherwise be permanently red. Non-blocking clusters are still reported in the summary. Set `blocking-clusters: "*"` to gate on all of them, or `fail-on-mismatch: false` to observe drift without blocking anywhere.

## Program buffer proposals (`program-buffer.yml`)

A manually dispatched reusable workflow that prepares a program upgrade for an SPL Governance vote, or for a Serum multisig (see [Multisig upgrade authority](#multisig-upgrade-authority)). Nobody needs the build to come from CI: voters rebuild the commit themselves and compare hashes. The workflow does the chores around that and holds one funded hot key for the length of a run.

1. **build**, **idl** and **plan** (no secrets): `build` checks out `ref` (any commit, tag or branch), builds it with `solana-verify` and reads the deployed hash and upgrade authority. In parallel, `idl` generates the IDL and compares it with the committed and on-chain ones; the two compile for different targets and share nothing. `plan` joins them and prints the SOL the run needs. It also refuses what the write job's proposal would: an `executor` that is the multisig or its signer, `verified-build` with an upgrade authority that is not a system account, `close-anchor-idl` with a multisig, or a Program Metadata IDL address that holds a buffer, left by an unfinished program-metadata write (the error gives the `program-metadata close` command). A **dry run** stops here. Use one to check a past commit against the deployment.
2. **write** waits for approval of the `program-buffer-write` environment. The approver confirms the proposer is funded. The job writes the program buffer and an IDL buffer ([Program Metadata](https://github.com/solana-program/program-metadata) canonical `idl`) and reads them back against the build. A failed `solana program write-buffer` is retried twice with the same buffer, which resumes it: the CLI rewrites only the chunks that differ and pays no rent again. This covers RPC hiccups such as a load-balanced node answering `getFeeForMessage` with null for a fresh blockhash, which the CLI reports as "Invalid blockhash" before sending anything. The buffers still belong to the proposer. The summary (and the `program-buffer-review` artifact) shows the verification steps and the proposal they will get.
3. Then you decide. Each step has its own environment, so the approval dialog and the run's log name it:
   - **handoff** (approve `program-buffer-handoff`): extends the program data when needed, hands both buffers to the upgrade authority in one transaction, renders the final proposal and sweeps the proposer's balance to `refund-to`. Before sending, it simulates that transaction's `SetAuthority` together with the `Upgrade` signed by the upgrade authority, so a build the loader refuses (an sBPF version the cluster does not enable, a program data account too small) fails here, with the buffers still the proposer's, rather than at execution after the vote. The simulation is skipped when the proposal itself extends the program data (`ExtendProgramChecked`): a program cannot be upgraded in the slot it was extended in. The handoff also re-reads the Program Metadata IDL and refuses (start a new run) when it no longer has the size the proposal was planned for. Re-running a handoff whose transaction landed sends nothing and only repeats the checks, so the proposal artifact can still be produced. Those checks include that the proposal still fits the chain: the program data extension, the Program Metadata IDL and the Anchor IDL account's size as planned; when they no longer hold, the buffers belong to the authority already and the aborts close them.
   - **refund** (reject `program-buffer-handoff`, then approve `program-buffer-refund`): closes both buffers and sweeps everything to `refund-to`. Only the fees already paid are spent.

The jobs after build download its artifacts and run none of the repository's code. A failed or cancelled job closes the buffers the proposer still holds and sweeps it. Until the handoff job marks itself started, nothing has moved: a rejected approval or a key that does not load leaves it unmarked, and refund runs.

The run summary and the `program-buffer-proposal` artifact (after the handoff) hold:

- the built, buffer and deployed hashes;
- the source changes since the deployed release: the commits and the diffstat from `deployed-ref` (an input: a commit, tag or branch) to `ref`, with a compare link of the two commits. When `deployed-ref` is not an ancestor of `ref` (a rollback, or another branch), it also lists the commits the upgrade removes. Without `deployed-ref`, the commit of the program's verified-build record is used when it names this repository. Nothing checks that this commit built the deployed hash;
- verification steps for macOS (zsh) and Ubuntu/Debian, with every value written out, and what the chain must read after execution: the program hash equal to the build, the program buffer gone, and the on-chain IDL's hash equal to the published one;
- the proposal as a [spl-governance-cli](https://github.com/marinade-finance/spl-governance-cli) 2.x manifest (`proposal create-batch proposal.yaml`), with each instruction also listed as Realms custom-instruction base64;
- `abort.yaml`, a proposal that closes the buffers and returns their rent if the vote fails.

The proposal's transactions are, in order:

1. Program data extensions, only when the build outgrows the program data and the cluster has `ExtendProgramChecked` (see below).
2. BPF loader `Upgrade`, with the buffer lamports going to `refund-to`.
   With the `verified-build: true` input (public repositories only: the verifier clones the repository), the next transaction writes the explorer's verified-build record ([otter-verify](https://github.com/otter-sec/otter-verify)), signed and paid for by the upgrade authority, a native treasury. After execution, `solana-verify remote submit-job --program-id <PROGRAM> --uploader <TREASURY>` queues the verification. The run reads whether the record exists when it builds, so of two proposals pending for one program, the later one's record transaction fails (initialize on an existing record); its upgrade transaction is separate and unaffected.
3. IDL allocate and extends.
4. IDL write from the buffer, initialize (or set-data on an existing IDL), and close the IDL buffer to `refund-to`.

The governance runs each proposal transaction as one instruction, and its inner instructions may grow an account by at most 10,240 bytes in total. Every growth is therefore split into transactions of at most that size. Execute the transactions in the listed order: one whose prerequisites are not in place yet (an allocation before the program upgrade that pays for it, a write before its allocation) fails, and initialize always runs in the same transaction as its write.

### A build that outgrows its program data

The program data must hold the new code before `Upgrade`. The plan grows it, and charges only the rent the account does not already hold. Programs deployed before the rent reduction often hold enough already. The rent stays with the program and is not refundable. How the extension happens depends on one feature gate, which the tool reads from the cluster:

- **`ExtendProgramChecked` inactive** (mainnet as of November 2026; the gate `2oMRZEDW…` is not scheduled). Only the permissionless `ExtendProgram` exists, and the runtime refuses it inside an inner instruction, so no governance proposal can extend a program. The handoff job's proposer extends the program data before the vote, by at least 10,240 bytes (mainnet's minimum). Before each send it checks that the upgrade authority is still the reviewed one, and sends nothing otherwise. The rent goes into the program data and is not refundable. This is irreversible but harmless: the deployed code stays as it is. The check is not a guarantee at execution: `ExtendProgram` is permissionless, so it cannot bind the authority, and should the authority move between the check and the extension landing, the rent is spent on a program the run no longer proposes for. The review summary says so before the handoff is approved.
- **`ExtendProgramChecked` active.** Only the upgrade authority can extend. The proposal carries one 10,240-byte `ExtendProgramChecked` per transaction before the upgrade, because a program extends once per block. The proposer prefunds the rent at the handoff, and it stays in the program data even if the vote fails.

### Setup per program repository

1. On a trusted machine, run `solana-keygen new -o proposer.json`. Use one key per repository: a failed run closes every buffer its key holds.
2. Create the environments `program-buffer-write`, `program-buffer-handoff` and `program-buffer-refund` (the cleanup workflow uses the last), each with:
   - required reviewers, with *Prevent self-review* on;
   - deployment branches limited to the default branch;
   - secret `PROGRAM_BUFFER_KEYPAIR` set to the content of `proposer.json`;
   - secret `PROGRAM_BUFFER_RPC_URL` set to a mainnet RPC that lands transactions (the public endpoint drops buffer writes).

   The environments' branch rule decides where the workflow file comes from, not what is built, so any `ref` can still be proposed. The write job also refuses to run outside the default branch.
3. Add the callers and put the key's public key in their `proposer:` (distributor's [`program-buffer.yml`](https://github.com/marinade-finance/distributor/blob/main/.github/workflows/program-buffer.yml) is the example). Both callers pass `secrets: inherit` (without it `write` gets no key) and share one `concurrency` group. `secrets: inherit` hands the called workflow every secret the caller can see, so pin it by commit SHA: it handles a funded key.

```yaml
jobs:
  program-buffer:
    uses: marinade-finance/.github/.github/workflows/program-buffer.yml@<sha>
    secrets: inherit # the only way the called jobs see the environment's secrets
    with:
      ref: ${{ inputs.ref }}
      dry-run: ${{ inputs.dry-run }}
      refund-to: ${{ inputs.refund-to }}
      program-id: meRdrpyDCAbQxunjZSLmJ78GxQcn4fJUvqU93GoHZr1
      governance: 7iUtTuZAh2Len8LiC1u68gUMPMsKh9kce9bcbdGwtBZY
      proposer: <public key of PROGRAM_BUFFER_KEYPAIR>
      library-name: merkle_distributor
      idl: anchor
```

The jobs that hold the key run the Solana CLI from `cli-image`, `solana-verifiable-build` 4.0.3 by digest unless a caller overrides it. An override must also be a digest reference (`name@sha256:<64 hex>`). With a tag, the run fails in its first job, before any job gets the key.

`program-buffer-close.yml` is the manual cleanup for buffers the proposer still holds when the run can no longer refund them (runner lost, run cancelled, approval expired after 30 days): it closes the proposer's buffers and sweeps its balance. It is also how a funded proposer is emptied when `write` is rejected or its approval expires: the write job never starts, so `refund` does not run. With `program-id` it also closes that program's Anchor IDL buffers (`idl-account = anchor`). After the handoff the buffers belong to the authorities, and only their aborts close them:

- `abort.yaml`: the program buffer of a governance-held program, and the Program Metadata IDL buffer;
- the `abort` entries of `multisig.json`: the program buffer of a multisig-held program;
- `idl-abort.yaml`: the Anchor IDL buffers, and only before any transaction of the IDL proposal executed (see [Multisig upgrade authority](#multisig-upgrade-authority)).

### Multisig upgrade authority

For a program whose upgrade authority is the signer of a [Serum multisig](https://github.com/coral-xyz/multisig) (liquid-staking-program), the caller sets these inputs instead of `governance`:

| Input | Purpose |
| --- | --- |
| `multisig` | The multisig account. The run reads its owners, threshold, nonce and ownerSetSeqno, and requires the program's upgrade authority to be its signer, `create_program_address([multisig, [nonce]], <multisig program>)` |
| `executor` | Required unless dry-run. A key appended as a read-only signer to every instruction of `multisig.json`, the abort's too. The inner programs leave the extra account unread (the loader's `Upgrade`, `ExtendProgramChecked` without a payer and `Close` of a buffer read only their leading accounts; otter-verify is an Anchor program), but the multisig program passes the stored signer flags on, so once the owners approve, nothing executes without this key's signature |
| `idl-governance` | The governance whose native treasury is the authority of the program's Anchor IDL account (defaults to `governance`). Required with `idl-account = anchor` |

Instead of `proposal.yaml`, the run writes `multisig.json`: the multisig, its program, signer, threshold, ownerSetSeqno and executor, then `transactions` in execution order (`extend-N` with `ExtendProgramChecked`, `upgrade`, `verified-build`) and `abort` (`close-buffer`). Each entry is one instruction with its accounts and flags, as a multisig transaction stores it, the executor last. An owner proposes the entries in order with the `multisig` commands of [spl-governance-cli](https://github.com/marinade-finance/spl-governance-cli) on a Ledger. Approvers check each multisig transaction with `program_buffer.py check-multisig`, which also lists the approvals so far; the report prints the command for every entry.

The review and the proposal summary also give the owners' commands of spl-governance-cli 2.x (`multisig propose`, `check`, `approve`, `execute`): take `multisig.json` from the `program-buffer-proposal` artifact (the CLI checks that the multisig holds the buffer, so owners propose only after the handoff), propose the entries with a Ledger, check and approve each one, execute them in order, each with the executor's signature, and the abort with `propose --abort`.

With `verified-build`, the multisig signer pays the record's rent, so the handoff sends it what it lacks.

At the handoff the proposer also prefunds what the IDL proposal's resize needs: the Anchor IDL account's extra rent and, for a resize in several steps, the IDL treasury's share. The plan counts these, and the signer's record rent, as spent: they stay on chain when the vote fails or the multisig never executes, unlike the buffers' rent, which the abort returns.

The Program Metadata IDL needs several instructions in one transaction, which a multisig transaction cannot hold, so a multisig program publishes its IDL to its Anchor IDL account (`idl-account = anchor`). That account must exist already, owned by the `idl-governance` treasury. The IDL goes to its own proposal for `idl-governance`, `idl-proposal.yaml` (`idl-abort.yaml` closes the IDL buffers), executed after the upgrade. Anchor's `IdlResize` grows only an IDL account whose `data_len` is 0, by at most 10,000 bytes per call, and charges its authority `rent(new size) - lamports`, panicking when the account holds more, as one paid at the older, higher rent does. So when the IDL outgrows the account, the write job also creates an empty IDL buffer; the proposal sets it on the account, resizes it (to at least the size its lamports pay for) and then sets the new IDL. The handoff prefunds the account to the rent of the first step; further steps take their rent from the treasury, which the handoff funds. With one step, the IDL account never reads empty between transactions. With several, it reads empty from the first until the one that sets the new IDL, so `idl-abort.yaml` is only for an IDL proposal none of whose transactions executed: after a partial execution, execute (or re-propose) the remaining transactions; the IDL buffer still belongs to the treasury.

Anchor 1.0 removed the legacy IDL instructions (mainnet's validator-bonds, on Anchor 1.2.1, answers them with `InstructionFallbackNotFound`, 101), and a `no-idl` build has none, so the plan checks them:

- The deployed program runs the write job's and the cleanup's (create buffer, write, set authority, close). Each is simulated on an account that makes the handler itself fail with a known Anchor error (`AccountNotInitialized`, or `ConstraintZero` for create buffer), as Anchor 0.27 (the deployed mSOL) and 0.31.1 do: on chain, with the fee from the IDL treasury, `refund-to` or the proposer, whichever holds enough; when none does, on a local validator loaded with the deployed code.
- The build runs the IDL proposal and its abort after the upgrade. It is not on chain yet, so the plan executes both against it, each on a fresh local validator: `solana-test-validator` from `cli-image`, with the build at the program's address and the program's Anchor IDL account as on mainnet. The buffers are written by the write job's code (on the build there, on the deployed program in the run), handed over and prefunded by the handoff's, and then the manifest's exact instructions run in its transactions, set buffer, resize and close probed first. The plan then checks the IDL account (the new IDL; for the abort, unchanged) and that the buffers' rent reached `refund-to`.
- What this does not cover: a local key K stands for the IDL authority (the IDL account's authority is overridden to it) and signs the instructions directly, where the governance signs them through CPI; and `solana-test-validator` keeps its genesis rent (6,960 lamports per byte, mainnet's is 5,080), so the IDL account's and the authority's lamports are scaled by that ratio. Rent is linear in the size, so the resize planned from mainnet holds unchanged, which is checked. The CPI execution itself is covered by the local suite.
- The IDL account and K start the local validator with mainnet's lamports, scaled, whatever the authority holds; a local payer funds only what the write job's and the handoff's code pay. Local transactions are polled every 0.2 s: both runs for a 296 KiB packed IDL (337 writes, 30 resize steps) took 159 s and 146 s, so the plan job's timeout is 30 minutes.
- `plan.json` records how each was checked (`idl.handler_check`). The step pulls `cli-image` on the plan runner (on GitHub, the whole Funding plan step took 48 s with the probes alone) and signs only local transactions, with keys it makes, so with `idl-account = anchor` the plan job installs `python3-cryptography`. A validator that does not start within 90 s fails the plan.
- The local validators run with `--security-opt seccomp=unconfined`: Agave 3.x+ requires io_uring, which Docker's default seccomp profile blocks. The container runs on an ephemeral runner and holds no secrets.

The write job sends each Anchor `IdlWrite` once per blockhash and, when one expires without a status, decides from the buffer's `data_len`, read at a slot past the expiry, whether to send that chunk again: `IdlWrite` appends, so a chunk sent twice would be written twice. It never signs a second transaction for a chunk while the first may still land: a refused preflight (a lost response the RPC retried, a node that lags) keeps the signed transaction and rebroadcasts it until it has a status or its blockhash expires. The cleanup and the sweep of a run whose resolved `idl-account` is `anchor` also look for the program's Anchor IDL buffers. Only then: that scan covers all the program's accounts, which can be many.

### Build settings

`.github/program-buffer.toml` is read at the commit being built, so a settings change stays tied to the commits it applies to. Its keys override the caller inputs of the same name. A commit older than the file uses the caller's values.

| Key | Default | Purpose |
| --- | --- | --- |
| `library-name` | — | Crate `[lib]` name |
| `base-image` | derived from `Cargo.lock`'s `solana-program` | Verifiable build image. The run records the digest it pulled; the review's rebuild command and the verified-build record use that digest, so a retagged image cannot change what voters rebuild |
| `solana-verify-version` | `0.4.15` | A bump can change the hash |
| `cargo-args` | — | After `--` of `solana-verify build`; `{commit}`, `{commit_short}` (7 characters) and `{version}` (the library crate's `[package] version`) are substituted, e.g. `--config "env.GIT_REV='{commit_short}'"` |
| `idl` | `none` | `anchor` runs `anchor idl build` in `anchor-image`; a path takes a committed IDL JSON |
| `anchor-image` | `solanafoundation/anchor:v<Anchor.toml anchor_version>`; `quay.io/ottersec/anchor` from Anchor 1 (Docker Hub stops at v1.0.0) | Image for `anchor idl build`; its pulled digest goes into the review's IDL command |
| `idl-rust-toolchain` | the image's `nightly` (anchor 0.31.1: 1.88.0-nightly of 2025-04-19) | Toolchain of `anchor idl build`, which needs a nightly; set a dated one when `Cargo.lock` needs a newer Rust |
| `idl-committed` | — | An IDL the repository keeps; the run compares it with the generated one |
| `close-anchor-idl` | `false` | `true` closes the program's legacy Anchor IDL account (`anchor:idl`, owned by the upgrade authority) in the proposal, before the upgrade, so the deployed program runs Anchor's `IdlCloseAccount`; the Program Metadata IDL replaces it |
| `idl-account` | `program-metadata` | Where the IDL goes: the Program Metadata canonical account, or `anchor`, the program's existing Anchor IDL account, through the `idl-governance` proposal (see [Multisig upgrade authority](#multisig-upgrade-authority)) |

The published IDL is the one generated from the built commit. When the repository also commits one (`idl-committed`), the run compares the two and raises a warning annotation if they differ. The summary then lists the instructions, accounts, types, events and errors that differ, plus the diff. The generated IDL is also compared with the IDL on chain, which shows voters what the proposal changes. The full diffs are in the build artifact (`idl-committed.diff`, `idl-onchain.diff`).

### Tested, and what is not covered

`actions/program-buffer/tests/local_validator_test.py` runs the tool on a `solana-test-validator` (Agave 4.x, with the Program Metadata binary dumped from mainnet). The proposal transactions are executed the way the governance executes them: through CPI, by `tests/cpi-executor`, signed by its treasury PDA. The suite runs twice, once with mainnet's feature set and once with every feature active. It covers:

- a build that outgrows its program data;
- an upgrade with a first IDL, an IDL update that shrinks, and an unchanged IDL;
- the abort proposal;
- IDLs larger than one proposal transaction may grow an account, both create and update;
- transactions executed out of order;
- the failed-run cleanup;
- a multisig upgrade authority, with the multisig and otter-verify programs dumped from mainnet: the multisig transactions created from `multisig.json` and approved by two owners, including the program data extensions (with every feature active); every entry executed with the executor's signature, and the upgrade and the verified-build record refused without it; the verified-build record paid by the multisig signer; `check-multisig` on a matching and a tampered entry; the abort through the multisig; the Anchor IDL account updated by the `idl-proposal.yaml` transactions without a resize, with one `IdlResize` from an account holding more lamports than its rent, and with two; `close-buffers --program` closing Anchor IDL buffers, with `sweep --program` keeping the fees of that close until then; an Anchor IDL write that landed while the RPC showed no status for it, which is not written twice; a write whose first send lost its response and whose repeat was refused, which is not signed twice; the plan's checks of the IDL instructions (simulated on chain for the deployed program, and on a local validator without a fee payer; the IDL proposal and idl-abort executed against the build on local validators, in every plan of the multisig scenarios, with one resize step, two, and none; a plan refused for a binary holding only the handlers' names; validator-bonds' Anchor 1.2.1 build answering each handler with 101); `idl-abort.yaml` executed through CPI after the program upgrade, against the upgraded build, closing both IDL buffers and leaving the IDL account's data and lamports; a handoff refused, with the buffer still the proposer's, once the upgrade authority is no longer the one the run proposes for; a handoff that fails when the authority moves while its transaction is in flight; a handoff re-run after its transaction landed, which sends nothing, and one refused when the program data or the Program Metadata IDL changed after the handoff; the handoff's upgrade simulation accepting each build and refusing a buffer of bytes the loader does not take; and, without a validator, an error seen at processed counting as not landed at expiry while a confirmed one fails, the plan refusing an executor that is the multisig or its signer, `verified-build` with an upgrade authority that is not a system account and `close-anchor-idl` with a multisig, the proposal refusing a missing executor, a Program Metadata IDL address holding a buffer, and the source changes from a commit, a tag, a later commit (a rollback) and the verified-build record, and a handoff whose proposer is the upgrade authority. The growth scenarios pad the build with zeros (same executable hash) when it would not outgrow the program they start from, so they hold for any build size.

The instruction encoders reproduce the instructions of an executed validator-bonds proposal. The proposer's extension was also simulated on mainnet, where the local validator lacks the 10,240-byte minimum.

Not covered:

- Only SPL Governance and Serum multisig authorities.
- An Anchor IDL account that does not exist yet (`idl-account = anchor` updates one only).
- The tool reaches its own script through `uses: $/actions/program-buffer` (runner 2.336.0+). actionlint 1.7.12 does not know this syntax yet.

## npm publish (`npm-publish.yml`)

A manually dispatched reusable workflow that publishes the packages of a pnpm workspace to npm with [trusted publishing](https://docs.npmjs.com/trusted-publishers): npm exchanges the job's GitHub OIDC token for a short-lived publish token, so no npm token is stored anywhere.

1. **build** (no secrets, no `id-token`): checks out `ref`, which must be reachable from `release-branch` outside a dry run. It runs `pnpm install --frozen-lockfile`, `build-command` and `test-command`, then lists the workspace's public packages in dependency order. It keeps those named in `packages` (`all` by default) whose version npm does not have yet, and `pnpm pack`s each: `workspace:` ranges become versions and `publishConfig` applies. It records each tarball's sha512, in the form npm stores as `dist.integrity`, as a job output, apart from the artifact the tarballs travel in. With `release-package` set, every published package outside `independent-packages` must carry that package's version, which names the tag `v<version>`. The summary lists what will be published and what npm already has. A **dry run** stops here.
2. **publish** waits for approval of the `environment` (`npm-publish`): the reviewers are the gate. It installs a pinned npm and checks each tarball against the build's sha512. It runs `npm publish ./<file>.tgz --ignore-scripts`, which uploads the file as it is: npm reads a tarball argument without repacking it and runs no lifecycle script. Then it waits until the registry serves the version and checks that its `dist.integrity` is the build's sha512. The job never checks out or installs the repository, so no dependency's install script runs while it holds `id-token: write`. A version npm already has is skipped when its `dist.integrity` matches and fails the run when it does not, so re-running a partly failed publish continues it.
3. **release** (only when a lockstep package was published): checks the tarballs against the build's sha512 again, then creates the GitHub Release `v<version>` at the built commit, with the tarballs attached and generated notes.

The run summary lists each tarball's sha512. Anyone can compare a published version with it: `npm view <name>@<version> dist.integrity`, or `npm pack <name>@<version>` and hash the file.

Provenance is generated automatically for public repositories only: a signed statement, in the public Sigstore log, that this sha512 was built from this commit by this workflow run. `npm audit signatures` checks it. npm skips it for a private repository, but trusted publishing itself works there. GitHub artifact attestations would cover a private repository only on GitHub Enterprise Cloud.

### Setup per repository

1. Each published `package.json` needs a `repository.url` that matches the GitHub repository exactly, e.g. `git+https://github.com/marinade-finance/typescript-common.git` (with `directory`). Without the match, npm refuses the trusted publish.
2. Create the environment `npm-publish` with:
   - required reviewers: named people, not a team a CI bot belongs to (a bot's PAT can approve a deployment through the API), with *Prevent self-review* on;
   - deployment branches limited to the default branch.

   The environment holds no secrets. Its branch rule is what keeps a workflow edited on another branch from publishing: the trusted publisher names the environment, and npm refuses an OIDC token from a job without it.
3. On npmjs.com, for each package: *Settings → Trusted publishing → GitHub Actions*, with organization `marinade-finance`, the repository, workflow file **`publish.yml`** and environment `npm-publish`. Under *Allowed actions*, enable `npm publish`: entries created since 3 September 2026 allow only `npm stage publish` unless told otherwise. `npm trust` can script this. npm does not validate the entry when it is saved, so the first run is the test.

   Why `publish.yml` and not `npm-publish.yml`: GitHub's OIDC token for the publish job carries two workflow claims. `workflow_ref` names the workflow that was started, the caller (`marinade-finance/typescript-common/.github/workflows/publish.yml@refs/heads/main`). `job_workflow_ref` names the file the job is defined in, this reusable workflow (`marinade-finance/.github/.github/workflows/npm-publish.yml@<sha>`). npm matches the entry against `repository`, the file name in `workflow_ref` and `environment`, and does not read `job_workflow_ref`. So npm trusts whatever `publish.yml` on the environment's branch runs; that the caller pins this workflow by commit SHA is what fixes the code.
4. After the first run works: *Settings → Publishing access → Require two-factor authentication and disallow tokens* on each package, and revoke the npm tokens that used to publish them. A maintainer can still publish by hand with 2FA.
5. Add the caller, `.github/workflows/publish.yml`:

```yaml
name: Publish to npm

on:
  workflow_dispatch:
    inputs:
      packages:
        description: "'all', or package names separated by commas or spaces"
        default: all
      dry-run:
        description: Build, test and pack only
        type: boolean
        default: true
      dist-tag:
        type: choice
        options: [latest, next]
        default: latest

permissions: {}

concurrency:
  group: npm-publish
  cancel-in-progress: false

jobs:
  publish:
    permissions:
      contents: write # the release job creates the tag and the GitHub Release
      id-token: write # the publish job's OIDC token; npm needs it in caller and callee
    uses: marinade-finance/.github/.github/workflows/npm-publish.yml@<sha>
    with:
      ref: ${{ github.sha }}
      packages: ${{ inputs.packages }}
      dry-run: ${{ inputs.dry-run }}
      dist-tag: ${{ inputs.dist-tag }}
      release-package: '@marinade.finance/ts-common'
      independent-packages: '@marinade.finance/eslint-config @marinade.finance/jest-shell-matcher'
```

No `secrets: inherit`: the workflow needs none. A package whose `prepack` script embeds a value gets it through `pack-secret` and `pack-secret-env`. The value must be set when `pack-secret-env` is: the run fails rather than publish a package without it. The build job has no environment, so the value is a repository secret (*Settings → Secrets and variables → Actions*), passed by name:

```yaml
    secrets:
      pack-secret: ${{ secrets.MIXPANEL_TOKEN }}
    with:
      pack-secret-env: MIXPANEL_TOKEN
```

Such a value ends up inside the published package, readable by anyone who installs it, so a repository secret is enough; it only keeps it out of logs. The hook must be `prepack`: `pnpm pack` does not run `prepublishOnly`.

### Inputs

| Input | Default | |
| --- | --- | --- |
| `ref` | required | Commit to publish; the caller passes `github.sha` |
| `packages` | `all` | `all`, or names separated by commas or spaces |
| `dry-run` | `true` | Stop after build |
| `dist-tag` | `latest` | A prerelease version (`x.y.z-rc.1`) refuses `latest` |
| `environment` | `npm-publish` | Environment of the publish job |
| `release-branch` | `main` | The commit must be reachable from it, and the run must start from it |
| `release-package` | empty | Names the release version and tag; empty skips the lockstep check and the release |
| `independent-packages` | empty | Excluded from the lockstep check |
| `build-command` / `test-command` | `pnpm build` / `pnpm test` | Empty `test-command` skips tests |
| `node-version` / `pnpm-version` / `npm-version` | `24` / `11` / `11.18.0` | npm ≥ 11.5.1 for trusted publishing |
| `pack-secret-env` + secret `pack-secret` | empty | Environment variable set during build and pack |

### Not covered

- Only GitHub-hosted runners: npm accepts OIDC tokens from GitHub Actions, GitLab and CircleCI, not from self-hosted runners or Buildkite.
- No [staged publishing](https://docs.npmjs.com/staged-publishing) (`npm stage publish`, a 2FA approval per package on npm): it packs a directory, not a tarball, so the bytes npm gets would not be the ones the build hashed, and a lockstep release would need one approval per package.
- A package published for the first time cannot have a trusted publisher yet: publish it once by hand, then configure it.

## Other workflows

- [`trivy-scan.yml`](./.github/workflows/trivy-scan.yml) — filesystem vulnerability scan run on this repo.
- [`verify-dependabot.yml`](./.github/workflows/verify-dependabot.yml) — validates `dependabot.yml` config.
