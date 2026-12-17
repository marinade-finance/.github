#!/usr/bin/env python3
"""End-to-end test of program_buffer.py on a local solana-test-validator.

The proposal transactions are executed the way SPL Governance executes them: through CPI,
by tests/cpi-executor, signed by its PDA `[b"treasury"]`, which is the test programs' upgrade
authority. CPI matters: it refuses the permissionless ExtendProgram and limits how much one
transaction may grow an account.

The multisig scenario upgrades through the mainnet Serum multisig program, driven the way
spl-governance-cli's multisig commands drive it, and publishes the IDL to the program's Anchor IDL account,
whose authority is the same treasury PDA.

Two runs: one with the feature set of mainnet in late 2026 (ExtendProgramChecked inactive, so
the proposer extends a growing program), one with every feature active (the proposal extends).

Needs Docker, the `cryptography` package, and:
- the Program Metadata program: `solana program dump ProgM6JCCvbYkfKqJYHePx4xxSUSqJp7rh8Lyv7nk7S pm.so`
- tests/cpi-executor built: `cargo-build-sbf --manifest-path tests/cpi-executor/Cargo.toml`
- two builds of one Anchor program (the deployed and the proposed .so) and its IDL
- the multisig and otter-verify programs, and an Anchor 1.x build (validator-bonds): --multisig-so,
  --otter-verify-so and --anchor1-so, dumped from mainnet into those paths when missing

    python3 tests/local_validator_test.py --pm-so pm.so --executor-so cpi_executor.so \\
        --old-so old.so --new-so new.so --idl idl.json
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import program_buffer as pb  # noqa: E402

TOOL = str(HERE.parent / "program_buffer.py")
RPC = "http://127.0.0.1:8899"
MULTISIG_PROGRAM = "msigmtwzgXJHj2ext4XJjCDmpbcMuufFb5cHuwg6Xdt"
ANCHOR1_PROGRAM = "vBoNdEvzMrSai7is21XgVYik65mqtaKXuSdMBJ1xkW4"  # validator-bonds, built with Anchor 1.2.1


def run(*argv: str, capture: bool = False) -> str:
    print("$", " ".join(argv), flush=True)
    result = subprocess.run(argv, check=True, text=True, capture_output=capture)
    return result.stdout if capture else ""


def tool(*argv: str):
    run(sys.executable, "-I", TOOL, *argv)


class Validator:
    def __init__(self, image: str, work: Path, programs: list[tuple[str, str, str]], bpf: list[tuple[str, str]],
                 deactivate: list[str], accounts: list[tuple[str, str]] = ()):
        self.name = f"pb-test-validator-{os.getpid()}"
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
        # Agave 3.x+ asserts io_uring support, which Docker's default seccomp profile blocks.
        args = ["docker", "run", "-d", "--rm", "--name", self.name, "--network", "host",
                "--security-opt", "seccomp=unconfined",
                "-v", f"{work}:/work", "--entrypoint", "solana-test-validator", image,
                "--ledger", "/tmp/ledger", "--reset", "--quiet"]
        for address, so in bpf:
            args += ["--bpf-program", address, f"/work/{so}"]
        for address, so, authority in programs:
            args += ["--upgradeable-program", address, f"/work/{so}", authority]
        for feature in deactivate:
            args += ["--deactivate-feature", feature]
        for address, path in accounts:
            args += ["--account", address, f"/work/{path}"]
        try:
            run(*args)
            self.rpc = pb.Rpc(RPC)
            for _ in range(90):
                try:
                    if self.rpc.call("getHealth", attempts=1) == "ok":
                        return
                except pb.Failure:
                    pass
                time.sleep(1)
            raise SystemExit("validator did not start")
        except BaseException:
            self.stop()
            raise

    def stop(self):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)


def airdrop(rpc: pb.Rpc, key: str, sol: int):
    sig = rpc.call("requestAirdrop", [key, sol * pb.LAMPORTS_PER_SOL])
    for _ in range(60):
        status = rpc.call("getSignatureStatuses", [[sig]])["value"][0]
        if status and status.get("confirmationStatus") in ("confirmed", "finalized"):
            return
        time.sleep(0.5)
    raise SystemExit(f"airdrop to {key} not confirmed")


class Governance:
    """Executes proposal transactions like SPL Governance: each one a single top-level
    instruction of the executor, which invokes every instruction signed by the treasury PDA."""

    def __init__(self, rpc: pb.Rpc, executor: str, fee_payer: pb.Keypair):
        self.rpc, self.executor, self.fee_payer = rpc, executor, fee_payer
        self.treasury = pb.find_pda([b"treasury"], executor)

    def instruction(self, inner: list[pb.Ix]) -> pb.Ix:
        data = struct.pack("<I", len(inner)) + b"".join(
            base64.b64decode(pb.encode_instruction_data(ix)) for ix in inner)
        metas: dict[str, tuple[bool, bool]] = {}
        for ix in inner:
            for m in ix.accounts:
                s, w = metas.get(m.pubkey, (False, False))
                metas[m.pubkey] = (s or (m.signer and m.pubkey != self.treasury), w or m.writable)
            metas.setdefault(ix.program, (False, False))
        return pb.Ix(self.executor, tuple(pb.Meta(k, s, w) for k, (s, w) in metas.items()), data)

    def execute(self, groups: list[list[dict]]):
        for i, group in enumerate(groups):
            inner = [pb.decode_instruction_data(base64.b64decode(entry["base64"]))[0] for entry in group]
            for attempt in range(10):
                try:
                    pb.send_and_confirm(self.rpc, self.fee_payer, [self.instruction(inner)],
                                        label=f"governance executes transaction {i + 1}/{len(groups)}")
                    break
                except pb.Failure as e:
                    # a program extends once per block; whoever executes retries
                    if "extended in this block already" not in str(e) or attempt == 9:
                        raise
                    time.sleep(0.5)


def sighash(name: str) -> bytes:
    return hashlib.sha256(f"global:{name}".encode()).digest()[:8]


class Multisig:
    """The mainnet Serum multisig program, driven as spl-governance-cli's multisig commands drive it: one multisig
    transaction per multisig.json entry, proposed by an owner, approved, then executed with the stored
    accounts as the remaining accounts."""

    def __init__(self, rpc: pb.Rpc, payer: pb.Keypair, owners: list[pb.Keypair], threshold: int):
        self.rpc, self.payer, self.owners, self.threshold = rpc, payer, owners, threshold
        self.keypair = pb.Keypair.generate()
        self.address = self.keypair.pubkey
        for nonce in range(255, -1, -1):
            signer = pb.create_program_address([pb.pubkey_bytes(self.address), bytes([nonce])], MULTISIG_PROGRAM)
            if signer:
                self.nonce, self.signer = nonce, signer
                break

    def send(self, ixs: list[pb.Ix], signers: tuple[pb.Keypair, ...], label: str):
        pb.send_and_confirm(self.rpc, self.payer, ixs, signers, label=label)

    def create(self):
        size = 8 + 4 + 32 * len(self.owners) + 8 + 1 + 4
        data = (sighash("create_multisig") + struct.pack("<I", len(self.owners))
                + b"".join(pb.pubkey_bytes(o.pubkey) for o in self.owners) + struct.pack("<QB", self.threshold, self.nonce))
        self.send([pb.ix_create_account(self.payer.pubkey, self.address, self.rpc.rent(size), size, MULTISIG_PROGRAM),
                   pb.Ix(MULTISIG_PROGRAM, (pb.rw(self.address), pb.ro(pb.SYSVAR_RENT)), data)],
                  (self.keypair,), "create the multisig")

    def propose(self, entry: dict) -> str:
        ix = pb.multisig_entry_ix(entry)
        tx = pb.Keypair.generate()
        data = (sighash("create_transaction") + pb.pubkey_bytes(ix.program) + struct.pack("<I", len(ix.accounts))
                + b"".join(pb.pubkey_bytes(m.pubkey) + bytes([m.signer, m.writable]) for m in ix.accounts)
                + struct.pack("<I", len(ix.data)) + ix.data)
        size = 8 + 32 + 32 + 4 + 34 * len(ix.accounts) + 4 + len(ix.data) + 4 + len(self.owners) + 1 + 4
        proposer = self.owners[0]
        self.send([pb.ix_create_account(self.payer.pubkey, tx.pubkey, self.rpc.rent(size), size, MULTISIG_PROGRAM),
                   pb.Ix(MULTISIG_PROGRAM, (pb.ro(self.address), pb.rw(tx.pubkey), pb.signer(proposer.pubkey),
                                            pb.ro(pb.SYSVAR_RENT)), data)],
                  (tx, proposer), f"propose {entry['name']}")
        return tx.pubkey

    def approve(self, tx: str):
        for owner in self.owners[:self.threshold]:
            self.send([pb.Ix(MULTISIG_PROGRAM, (pb.ro(self.address), pb.rw(tx), pb.signer(owner.pubkey)),
                             sighash("approve"))], (owner,), f"approve {tx} by {owner.pubkey}")

    def execute(self, tx: str, entry: dict, signers: tuple[pb.Keypair, ...] = ()):
        """The stored accounts follow, with the signer flag only where a key of `signers` signs: the
        multisig signer signs inside, by its seeds."""
        ix = pb.multisig_entry_ix(entry)
        signing = {k.pubkey for k in signers}
        remaining = tuple(pb.Meta(m.pubkey, m.signer and m.pubkey in signing, m.writable) for m in ix.accounts)
        execute = pb.Ix(MULTISIG_PROGRAM, (pb.ro(self.address), pb.ro(self.signer), pb.rw(tx), *remaining,
                                           pb.ro(ix.program)), sighash("execute_transaction"))
        for attempt in range(10):
            try:
                self.send([execute], signers, f"execute {entry['name']}")
                return
            except pb.Failure as e:
                # a program extends once per block; whoever executes retries
                if "extended in this block already" not in str(e) or attempt == 9:
                    raise
                time.sleep(0.5)

    def run(self, entries: list[dict], signers: tuple[pb.Keypair, ...] = ()):
        for entry in entries:
            tx = self.propose(entry)
            self.approve(tx)
            self.execute(tx, entry, signers)


def anchor_idl_account(work: Path, program: str, authority: str, idl: bytes, lamports: int) -> str:
    """The program's Anchor IDL account as a solana-test-validator --account file."""
    packed = pb.pack_idl(idl)
    data = pb.ANCHOR_IDL_DISCRIMINATOR + pb.pubkey_bytes(authority) + struct.pack("<I", len(packed)) + packed
    address = pb.anchor_idl_address(program)
    name = f"anchor-idl-{program}.json"
    pb.write_json(str(work / name), {"pubkey": address, "account": {
        "lamports": lamports, "data": [base64.b64encode(data).decode(), "base64"], "owner": program,
        "executable": False, "rentEpoch": 0, "space": len(data)}})
    return name


class Scenario:
    def __init__(self, work: Path, image: str, rpc: pb.Rpc, program: str, keys: dict[str, pb.Keypair],
                 governance: Governance):
        self.work, self.image, self.rpc, self.program, self.keys = work, image, rpc, program, keys
        self.governance = governance

    def path(self, name: str) -> str:
        return str(self.work / name)

    def write_program_buffer(self, so: str) -> str:
        buffer = pb.Keypair.generate()
        buffer.save(self.path("buffer-keypair.json"))
        os.chmod(self.path("buffer-keypair.json"), 0o644)  # readable by the CLI container
        out = run("docker", "run", "--rm", "--network", "host", "-v", f"{self.work}:/work",
                  "--entrypoint", "solana", self.image, "program", "write-buffer", f"/work/{Path(so).name}",
                  "--buffer", "/work/buffer-keypair.json", "-u", RPC, "-k", "/work/proposer.json",
                  "--use-rpc", "--with-compute-unit-price", "1", "--max-sign-attempts", "50", capture=True)
        address = out.split("Buffer:")[1].split()[0]
        assert address == buffer.pubkey, (address, buffer.pubkey)
        return address

    def propose(self, so: str, idl: str | None, tag: str, multisig: Multisig | None = None, executor: str = "",
                verified_build: bool = False) -> dict:
        """The build's plan, then the write job step by step. Returns its artifacts. With a multisig, the
        upgrade authority is its signer and the IDL goes to the Anchor IDL account."""
        p, r = self.keys["proposer"].pubkey, self.keys["refund"].pubkey
        t = self.governance.treasury
        authority = multisig.signer if multisig else t
        onchain, plan = self.path(f"{tag}-onchain.json"), self.path(f"{tag}-plan.json")
        settings = self.path(f"{tag}-settings.json")
        pb.write_json(settings, {"commit": "0" * 40, "library-name": "test_program", "build-argv": ["true"],
                                 "solana-verify-version": "0.4.15", "idl": "idl.json", "source": {},
                                 "base-image": self.image,
                                 **({"idl-account": "anchor"} if multisig else {})})
        compare_dir = self.path(f"{tag}-idl")
        os.makedirs(compare_dir, exist_ok=True)
        if idl:
            # what the workflow's IDL job runs before the plan, against the same chain state
            tool("idl-compare", "--rpc", RPC, "--workspace", str(self.work), "--settings", settings,
                 "--program", self.program, "--idl", idl, "--out-dir", compare_dir)
        if multisig:
            tool("onchain", "--rpc", RPC, "--program", self.program, "--multisig", multisig.address,
                 "--idl-account", "anchor", "--idl-authority", t, "--out", onchain)
        else:
            tool("onchain", "--rpc", RPC, "--program", self.program, "--upgrade-authority", t, "--out", onchain)
        vb = ["--verified-build"] if verified_build else []
        record = ["--settings", settings, "--repository", "example/repo", *vb]
        tool("plan", "--rpc", RPC, "--onchain", onchain, "--so", so, "--idl", idl or "", "--proposer", p,
             "--refund-to", r, *record, "--probe-image", self.image, "--out", plan)
        plan_data = pb.read_json(plan)
        if idl:
            onchain_idl = pb.read_json(f"{compare_dir}/idl-compare.json")["onchain"]
            assert bool(onchain_idl.get("missing")) == (plan_data["idl"]["mode"] == "create"), onchain_idl
        tool("report", "--stage", "build", "--settings", settings, "--plan", plan, "--onchain", onchain,
             "--refund-to", r, "--executor", executor, "--repository", "example/repo",
             "--out", self.path(f"{tag}-build-report.md"))
        airdrop(self.rpc, p, plan_data["required_lamports"] // pb.LAMPORTS_PER_SOL + 1)
        tool("check-funds", "--rpc", RPC, "--plan", plan, "--proposer", p)
        program_buffer = self.write_program_buffer(so)
        tool("verify-buffer", "--rpc", RPC, "--buffer", program_buffer, "--so", so, "--authority", p)
        idl_buffer = ""
        if idl and plan_data["idl"]["mode"] != "unchanged":
            tool("write-idl-buffer", "--rpc", RPC, "--keypair", self.path("proposer.json"), "--idl", idl,
                 "--plan", plan, "--buffer-keypair", self.path("idl-buffer-keypair.json"),
                 "--out", self.path("idl-buffer.txt"))
            idl_buffer = Path(self.path("idl-buffer.txt")).read_text().strip()
        review_dir = self.path(f"{tag}-review")
        tool("proposal", "--plan", plan, "--onchain", onchain, "--settings", settings, "--program-buffer",
             program_buffer, "--idl-buffer", idl_buffer, "--refund-to", r, "--executor", executor,
             "--repository", "example/repo", "--run-url", "https://example.invalid/run", "--out-dir", review_dir, *vb)
        tool("report", "--stage", "review", "--settings", settings, "--plan", plan, "--onchain", onchain,
             "--program-buffer", program_buffer, "--idl-buffer", idl_buffer, "--refund-to", r, "--executor", executor,
             "--repository", "example/repo", "--out-dir", review_dir, "--out", self.path(f"{tag}-review.md"))
        tool("extend", "--rpc", RPC, "--keypair", self.path("proposer.json"), "--plan", plan, "--onchain", onchain)
        check = self.path(f"{tag}-upgrade-check.txt")
        handoff = ["handoff", "--rpc", RPC, "--keypair", self.path("proposer.json"), "--plan", plan, "--onchain",
                   onchain, "--program-buffer", program_buffer, "--idl-buffer", idl_buffer, "--idl", idl or "", *record]
        tool(*handoff, "--out", check)
        simulated = Path(check).read_text()
        proposal_extends = (plan_data.get("extend") or {}).get("mode") == "proposal"
        assert simulated.startswith("not simulated" if proposal_extends else "simulated as"), simulated
        # a re-run after the handoff landed sends nothing and passes its checks
        balance = self.rpc.balance(p)
        tool(*handoff, "--out", self.path(f"{tag}-upgrade-check-rerun.txt"))
        assert self.rpc.balance(p) == balance, "the re-run handoff sent a transaction"
        assert Path(self.path(f"{tag}-upgrade-check-rerun.txt")).read_text().startswith("not simulated in this attempt")
        # a re-run still checks that the proposal fits the chain: here an account grown after the handoff
        grown = []
        if (plan_data.get("extend") or {}).get("mode") == "proposal":
            grown.append((pb.programdata_address(self.program), pb.CPI_GROWTH_LIMIT, "the program data changed"))
        if plan_data.get("idl") and plan_data["idl"].get("mode") == "update" and "metadata" in plan_data["idl"]:
            grown.append((plan_data["idl"]["metadata"], 100, "the Program Metadata IDL"))
        for address, extra, expected in grown:
            try:
                with GrownAccount(address, extra):
                    pb.cmd_handoff(argparse.Namespace(
                        rpc=RPC, keypair=self.path("proposer.json"), plan=plan, onchain=onchain,
                        program_buffer=program_buffer, idl_buffer=idl_buffer, idl=idl or "", compute_unit_price=0,
                        verified_build=verified_build, settings=settings, repository="example/repo", out=""))
                raise AssertionError(f"{tag}: a re-run passed with {address} grown")
            except pb.Failure as e:
                assert expected in str(e) and "close the buffers with the review artifact's aborts" in str(e), e
                print(f"{tag}: re-run refused after {address} grew, as expected")
        tool("verify-buffer", "--rpc", RPC, "--buffer", program_buffer, "--so", so, "--authority", authority)
        out_dir = self.path(f"{tag}-proposal")
        tool("proposal", "--plan", plan, "--onchain", onchain, "--settings", settings, "--program-buffer",
             program_buffer, "--idl-buffer", idl_buffer, "--refund-to", r, "--executor", executor,
             "--repository", "example/repo", "--run-url", "https://example.invalid/run", "--out-dir", out_dir, *vb)
        tool("report", "--stage", "proposal", "--settings", settings, "--plan", plan, "--onchain", onchain,
             "--program-buffer", program_buffer, "--idl-buffer", idl_buffer, "--refund-to", r, "--executor", executor,
             "--repository", "example/repo", "--out-dir", out_dir, "--out", self.path(f"{tag}-report.md"),
             "--upgrade-check", check, *(["--idl-compare", f"{compare_dir}/idl-compare.json"] if idl else []))
        report = Path(self.path(f"{tag}-report.md")).read_text()
        assert f"Upgrade {simulated.strip()}." in report and "### After execution" in report, tag
        tool("sweep", "--rpc", RPC, "--keypair", self.path("proposer.json"), "--refund-to", r)
        assert self.rpc.balance(p) == 0, "the sweep leaves the proposer empty"
        out = Path(out_dir)
        return {"plan": plan_data, "program_buffer": program_buffer, "idl_buffer": idl_buffer,
                "out_dir": out_dir, "onchain": pb.read_json(onchain),
                **{key: pb.read_json(str(out / name)) for key, name in (
                    ("payloads", "payloads.json"), ("multisig", "multisig.json"), ("idl_payloads", "idl-payloads.json"))
                   if (out / name).is_file()}}

    def check_upgraded(self, so: str, result: dict, idl: str | None):
        info = pb.read_program(self.rpc, self.program)
        assert info["hash"] == pb.executable_hash(Path(so).read_bytes()), "program upgraded to the build"
        assert self.rpc.account(result["program_buffer"]) is None, "program buffer consumed"
        if idl and result["idl_buffer"]:
            assert self.rpc.account(result["idl_buffer"]) is None, "IDL buffer closed"
            entry = pb.read_pm_account(self.rpc, pb.canonical_metadata_address(self.program))
            assert entry and entry["canonical"] and entry["seed"] == "idl", entry
            assert entry["authority"] is None, "canonical metadata carries no authority"
            assert (entry["encoding"], entry["compression"], entry["format"]) == (1, 2, 1)
            assert json.loads(zlib.decompress(entry["data"])) == json.loads(Path(idl).read_bytes()), "IDL content"
            assert entry["size"] == pb.PM_HEADER + len(entry["data"]), "account sized to the data"
            assert entry["lamports"] >= self.rpc.rent(entry["size"]), "rent exempt"


    def check_anchor_idl(self, result: dict, idl: str):
        entry = pb.parse_anchor_idl(self.rpc.account(pb.anchor_idl_address(self.program)), "IDL account")
        assert json.loads(zlib.decompress(entry["data"])) == json.loads(Path(idl).read_bytes()), "Anchor IDL content"
        assert entry["authority"] == self.governance.treasury, entry["authority"]
        assert entry["lamports"] >= self.rpc.rent(entry["size"]), "rent exempt"
        resize = result["plan"]["idl"].get("resize")
        if resize:
            assert entry["size"] == resize["to"], (entry["size"], resize)
        empty = pb.anchor_idl_empty_buffer(result["idl_buffer"], self.program)
        assert self.rpc.account(result["idl_buffer"]) is None and self.rpc.account(empty) is None, "IDL buffers closed"


def outgrowing(work: Path, so: str, start: str, name: str, growth: int, at_least: int = 0) -> str:
    """`so`, or a copy padded with zeros so that it exceeds the `start` binary by `growth` bytes, and holds at
    least `at_least`. Trailing zeros change neither the program nor its executable hash, so the scenario holds
    for any build size."""
    code = Path(so).read_bytes()
    size = max((work / start).stat().st_size + growth, at_least)
    if len(code) >= size:
        return so
    (work / name).write_bytes(code.ljust(size, b"\0"))
    print(f"{name}: {Path(so).name} padded from {len(code)} to {size} bytes")
    return str(work / name)


def signature_of(encoded: str) -> str:
    return pb.b58encode(base64.b64decode(encoded)[1:65])  # after the compact signature count


class LostSend:
    """Within it, the first Anchor IDL write of write-idl-buffer (its second transaction) goes out, but its
    response is lost and the RPC's repeat is refused with BlockhashNotFound, as a lagging node answers."""

    def __init__(self):
        self.signed: list[str] = []
        self.lost: str | None = None

    def __enter__(self):
        real = self.real = pb.Rpc.call

        def call(rpc, method, params=None, attempts=6):
            if method != "sendTransaction":
                return real(rpc, method, params, attempts)
            sig = signature_of(params[0])
            if sig not in self.signed:
                self.signed.append(sig)
            result = real(rpc, method, params, attempts)
            if len(self.signed) == 2 and sig == self.signed[1] and not params[1].get("skipPreflight"):
                self.lost = sig
                raise pb.RpcError(method, {"code": -32002, "message": "Transaction simulation failed: Blockhash "
                                           "not found", "data": {"err": "BlockhashNotFound", "logs": []}})
            return result

        pb.Rpc.call = call
        return self

    def __exit__(self, *exc):
        pb.Rpc.call = self.real


class MovedAuthority:
    """Within it, once a transaction is sent, the program data reads with another upgrade authority: an
    authority that moved while the handoff was in flight."""

    def __init__(self, programdata: str, authority: str):
        self.programdata, self.authority, self.sent = programdata, authority, False

    def __enter__(self):
        real = self.real = pb.Rpc.call

        def call(rpc, method, params=None, attempts=6):
            result = real(rpc, method, params, attempts)
            self.sent = self.sent or method == "sendTransaction"
            if self.sent and method == "getAccountInfo" and params[0] == self.programdata and result["value"]:
                data = bytearray(base64.b64decode(result["value"]["data"][0]))
                data[13:45] = pb.pubkey_bytes(self.authority)
                result["value"]["data"][0] = base64.b64encode(bytes(data)).decode()
            return result

        pb.Rpc.call = call
        return self

    def __exit__(self, *exc):
        pb.Rpc.call = self.real


class GrownAccount:
    """Within it, `address` reads `extra` bytes larger: an account another proposal grew after the handoff."""

    def __init__(self, address: str, extra: int):
        self.address, self.extra = address, extra

    def __enter__(self):
        real = self.real = pb.Rpc.call

        def call(rpc, method, params=None, attempts=6):
            result = real(rpc, method, params, attempts)
            if method == "getAccountInfo" and params[0] == self.address and result["value"]:
                data = base64.b64decode(result["value"]["data"][0]) + bytes(self.extra)
                result["value"]["data"][0] = base64.b64encode(data).decode()
            return result

        pb.Rpc.call = call
        return self

    def __exit__(self, *exc):
        pb.Rpc.call = self.real


class HiddenWrite:
    """Within it, the first Anchor IDL write of write-idl-buffer (its second transaction) shows no status once it
    has landed, and the height read with it is past its blockhash's: what a lagging RPC node can answer."""

    def __init__(self):
        self.firsts: list[str] = []
        self.target: str | None = None
        self.polling_target = False
        self.hidden = 0

    def __enter__(self):
        real = self.real = pb.Rpc.call

        def call(rpc, method, params=None, attempts=6):
            result = real(rpc, method, params, attempts)
            if method == "getSignatureStatuses":
                first = params[0][0]
                if first not in self.firsts:
                    self.firsts.append(first)
                landed = any(s and s.get("confirmationStatus") in ("confirmed", "finalized") for s in result["value"])
                if self.target is None and len(self.firsts) == 2 and first == self.firsts[1] and landed:
                    self.target = first
                self.polling_target = first == self.target
                if self.polling_target:
                    self.hidden += 1
                    return {**result, "value": [None] * len(result["value"])}
            if method == "getEpochInfo" and self.polling_target:
                return {**result, "blockHeight": 2**62}
            return result

        pb.Rpc.call = call
        return self

    def __exit__(self, *exc):
        pb.Rpc.call = self.real


def junk_buffer(rpc: pb.Rpc, payer: pb.Keypair, size: int) -> str:
    """A BPF loader buffer, authority `payer`, of `size` bytes that start like an ELF and are none."""
    buffer = pb.Keypair.generate()
    content = b"\x7fELF" + bytes(size - 4)
    pb.send_and_confirm(rpc, payer, [
        pb.ix_create_account(payer.pubkey, buffer.pubkey, rpc.rent(pb.BPF_BUFFER_HEADER + size),
                             pb.BPF_BUFFER_HEADER + size, pb.BPF_LOADER_UPGRADEABLE),
        pb.Ix(pb.BPF_LOADER_UPGRADEABLE, (pb.rw(buffer.pubkey), pb.ro(payer.pubkey)), struct.pack("<I", 0)),
        pb.Ix(pb.BPF_LOADER_UPGRADEABLE, (pb.rw(buffer.pubkey), pb.signer(payer.pubkey)),
              struct.pack("<IIQ", 1, 0, size) + content)], (buffer,), label="junk buffer")
    return buffer.pubkey


def big_idl(path: Path, entries: int, seed: str):
    """An IDL whose zlib form exceeds what one proposal transaction may add to an account."""
    noise = [hashlib.sha256(f"{seed}{i}".encode()).hexdigest() for i in range(entries)]
    path.write_text(json.dumps({"address": "", "metadata": {"name": "big"}, "instructions": [], "docs": noise}))
    print(f"{path.name}: {len(pb.pack_idl(path.read_bytes()))} bytes packed")


def multisig_scenarios(args, work: Path, rpc: pb.Rpc, keys: dict[str, pb.Keypair], governance: Governance,
                       multisig: Multisig, program: str, label: str, mainnet_like: bool):
    """Program n: upgrade authority the multisig's signer, Anchor IDL authority the treasury."""
    refund, executor = keys["refund"].pubkey, keys["e"]
    new_so, old_so = str(work / "new.so"), str(work / "old.so")
    n = Scenario(work, args.image, rpc, program, keys, governance)
    multisig.create()
    info = pb.read_multisig(rpc, multisig.address)
    assert (info["signer"], info["threshold"], info["owner_set_seqno"]) == (multisig.signer, 2, 0), info
    assert pb.read_program(rpc, n.program)["authority"] == multisig.signer

    # n1: the build outgrows the program data; the upgrade needs the executor's signature
    # at least the size of old.so too, which n2 deploys without an extension
    grown = outgrowing(work, new_so, "otter.so", "new-n.so", 10 * pb.CPI_GROWTH_LIMIT, Path(old_so).stat().st_size)
    before = pb.read_program(rpc, n.program)
    result = n.propose(grown, None, "n1", multisig, executor.pubkey)
    artifact, extend = result["multisig"], result["plan"]["extend"]
    assert extend and extend["mode"] == ("proposer" if mainnet_like else "proposal"), extend
    extensions = [] if mainnet_like else [f"extend-{i}" for i in range(1, len(extend["steps"]) + 1)]
    assert [e["name"] for e in artifact["transactions"]] == [*extensions, "upgrade"], artifact["transactions"]
    assert [e["name"] for e in artifact["abort"]] == ["close-buffer"]
    assert not (Path(result["out_dir"]) / "proposal.yaml").exists(), "no governance manifest for the upgrade"
    assert (artifact["multisig"], artifact["signer"], artifact["threshold"], artifact["executor"]) == (
        multisig.address, multisig.signer, 2, executor.pubkey), artifact
    upgrade = artifact["transactions"][-1]
    bound = {"pubkey": executor.pubkey, "is_signer": True, "is_writable": False}
    assert all(e["accounts"][-1] == bound for e in artifact["transactions"] + artifact["abort"]), "E binds every entry"
    multisig.run(artifact["transactions"][:-1], (executor,))
    tx = multisig.propose(upgrade)
    multisig.approve(tx)
    multisig_json = str(Path(result["out_dir"]) / "multisig.json")
    tool("check-multisig", "--rpc", RPC, "--transaction", tx, "--multisig-json", multisig_json, "--name", "upgrade")
    tool("check-multisig", "--rpc", RPC, "--transaction", tx, "--multisig", multisig.address,
         "--instruction", pb.encode_instruction_data(pb.multisig_entry_ix(upgrade)))
    tampered = json.loads(json.dumps(artifact))
    tampered["transactions"][-1]["accounts"][-1]["is_signer"] = False
    pb.write_json(str(work / "n1-tampered.json"), tampered)
    try:
        tool("check-multisig", "--rpc", RPC, "--transaction", tx, "--multisig-json", str(work / "n1-tampered.json"),
             "--name", "upgrade")
        raise AssertionError("check-multisig passed a tampered entry")
    except subprocess.CalledProcessError:
        print("check-multisig refused the tampered entry, as expected")
    try:
        multisig.execute(tx, upgrade)
        raise AssertionError("the upgrade executed without the executor")
    except pb.Failure as e:
        print(f"upgrade without the executor refused as expected: {str(e).splitlines()[0][:100]}")
    assert pb.read_program(rpc, n.program)["hash"] == before["hash"]
    multisig.execute(tx, upgrade, (executor,))
    n.check_upgraded(grown, result, None)
    # the review gives the owners' commands of spl-governance-cli, every entry executed by E
    review = Path(work / "n1-review.md").read_text()
    cli = f"pnpm cli -u {pb.MAINNET_RPC}"
    for line in ("spl-governance-cli](https://github.com/marinade-finance/spl-governance-cli) 2.x (`main`",
                 f"{cli} -k usb://ledger multisig propose multisig.json",
                 f"{cli} multisig check multisig.json <UPGRADE TRANSACTION>",
                 f"{cli} -k usb://ledger multisig approve multisig.json <UPGRADE TRANSACTION>",
                 f"{cli} -k <EXECUTOR KEYPAIR or usb://ledger> multisig execute multisig.json <UPGRADE TRANSACTION>",
                 f"Each needs the executor `{executor.pubkey}`, which signs and pays:",
                 f"{cli} -k usb://ledger multisig propose multisig.json --abort",
                 (f"{cli} -k <EXECUTOR KEYPAIR or usb://ledger> multisig execute multisig.json "
                  "<CLOSE-BUFFER TRANSACTION>"),
                 f"The executor `{executor.pubkey}` co-signs every transaction, the abort's too",
                 "python3 -I program_buffer.py check-multisig --transaction <UPGRADE TRANSACTION>"):
        assert line in review, f"the review lacks: {line}"
    assert "--fee-payer" not in review, "no entry executes without the executor"
    print(f"[{label}] n1: multisig upgrade with {len(extensions)} extension(s), executor required")

    # n2: the IDL account holds more lamports than its rent and grows in one step; the verified-build
    # record is paid by the multisig signer, which the handoff funds
    one_step = str(work / "idl-m-one.json")
    result = n.propose(old_so, one_step, "n2", multisig, executor.pubkey, verified_build=True)
    idl = result["plan"]["idl"]
    resize = idl["resize"]
    assert idl["account"] == "anchor" and idl["mode"] == "update" and len(resize["steps"]) == 1, idl
    assert resize["to"] > pb.ANCHOR_IDL_HEADER + idl["packed_bytes"], "grown to what its lamports pay for"
    assert [e["name"] for e in result["multisig"]["transactions"]] == ["upgrade", "verified-build"]
    record = result["plan"]["costs"]["verified_build_record_rent"]
    assert rpc.balance(multisig.signer) == record, "the handoff funds the record's rent"
    multisig.run(result["multisig"]["transactions"][:1], (executor,))
    # the record, too, executes only with the executor's signature
    record_entry = result["multisig"]["transactions"][1]
    assert record_entry["accounts"][-1] == bound, record_entry["accounts"]
    tx = multisig.propose(record_entry)
    multisig.approve(tx)
    try:
        multisig.execute(tx, record_entry)
        raise AssertionError("the verified-build record executed without the executor")
    except pb.Failure as e:
        print(f"verified-build without the executor refused as expected: {str(e).splitlines()[0][:100]}")
    assert rpc.account(pb.otter_verify_address(n.program, multisig.signer)) is None
    multisig.execute(tx, record_entry, (executor,))
    groups = result["idl_payloads"]["idl"]
    assert len(groups) == 2, [len(g) for g in groups]
    governance.execute(groups)
    n.check_upgraded(old_so, result, None)
    n.check_anchor_idl(result, one_step)
    vb = rpc.account(pb.otter_verify_address(n.program, multisig.signer))
    assert vb and vb["owner"] == pb.OTTER_VERIFY and rpc.balance(multisig.signer) == 0, "the signer paid the record"
    review = Path(work / "n2-review.md").read_text()
    assert (f"pnpm cli -u {pb.MAINNET_RPC} -k <EXECUTOR KEYPAIR or usb://ledger> multisig execute multisig.json "
            "<VERIFIED-BUILD TRANSACTION>") in review, "the record is executed by the executor"
    print(f"[{label}] n2: IDL resized {resize['from']} -> {resize['to']}, verified-build record {pb.sol(record)} SOL")

    # n3: a large IDL grows in two steps, the account reading empty between them. The IDL proposal runs on the
    # deployed program, before any upgrade, and the upgrade is then aborted: the post-upgrade IDL proposal is
    # n2's and n4's, the post-upgrade idl-abort n5's
    large = work / "idl-m-large.json"
    big_idl(large, 500, "m")
    result = n.propose(new_so, str(large), "n3", multisig, executor.pubkey)
    resize = result["plan"]["idl"]["resize"]
    assert resize and len(resize["steps"]) >= 2 and resize["authority_rent"] > 0, resize
    groups = result["idl_payloads"]["idl"]
    assert len(groups) == len(resize["steps"]) + 1
    assert result["idl_payloads"]["abort"] == groups[-1:], "the abort closes what the last transaction closes"
    abort_manifest = (Path(result["out_dir"]) / "idl-abort.yaml").read_text()
    assert "none of whose transactions executed" in abort_manifest, "idl-abort says when it applies"
    governance.execute(groups[:1])
    assert pb.parse_anchor_idl(rpc.account(pb.anchor_idl_address(n.program)), "IDL")["data_length"] == 0
    governance.execute(groups[1:])
    n.check_anchor_idl(result, str(large))
    treasury = rpc.balance(governance.treasury)
    assert treasury == 0 or treasury >= rpc.rent(0), f"the IDL authority keeps {treasury}, below rent exemption"
    before = rpc.balance(refund)
    multisig.run(result["multisig"]["abort"], (executor,))
    assert rpc.account(result["program_buffer"]) is None
    assert rpc.balance(refund) - before == result["plan"]["costs"]["program_buffer_rent"]
    assert pb.read_program(rpc, n.program)["hash"] == pb.executable_hash(Path(old_so).read_bytes())
    print(f"[{label}] n3: IDL resized in {len(resize['steps'])} steps, upgrade aborted through the multisig")

    # n4: a smaller IDL fits the account, no resize
    small = work / "idl-m-small.json"
    big_idl(small, 40, "s")
    result = n.propose(new_so, str(small), "n4", multisig, executor.pubkey)
    assert not result["plan"]["idl"]["resize"] and len(result["idl_payloads"]["idl"]) == 1
    multisig.run(result["multisig"]["transactions"], (executor,))
    governance.execute(result["idl_payloads"]["idl"])
    n.check_upgraded(new_so, result, None)
    n.check_anchor_idl(result, str(small))

    # n5: the upgrade executes, the IDL proposal is abandoned: idl-abort.yaml, executed through CPI against the
    # upgraded build, closes both IDL buffers (the IDL outgrows the account) and leaves the IDL account's data
    abandoned = work / "idl-m-abandoned.json"
    big_idl(abandoned, 600, "x")
    # the IDL authority holds far more than any payer the plan's rehearsal funds: it starts the local validator
    # with its own balance, scaled, rather than receiving it from a payer
    airdrop(rpc, governance.treasury, 500)
    assert rpc.balance(governance.treasury) > 100 * pb.LAMPORTS_PER_SOL
    result = n.propose(old_so, str(abandoned), "n5", multisig, executor.pubkey)
    resize = result["plan"]["idl"]["resize"]
    assert resize and len(resize["steps"]) == 1, resize
    assert all(how.startswith(("simulated", "IDL proposal executed", "idl-abort executed"))
               for how in result["plan"]["idl"]["handler_check"].values()), result["plan"]["idl"]["handler_check"]
    multisig.run(result["multisig"]["transactions"], (executor,))
    n.check_upgraded(old_so, result, None)
    empty = pb.anchor_idl_empty_buffer(result["idl_buffer"], n.program)
    held = sum(rpc.account(b)["lamports"] for b in (result["idl_buffer"], empty))
    before, refund_before = rpc.account(pb.anchor_idl_address(n.program)), rpc.balance(refund)
    governance.execute(result["idl_payloads"]["abort"])
    after = rpc.account(pb.anchor_idl_address(n.program))
    assert rpc.account(result["idl_buffer"]) is None and rpc.account(empty) is None, "both IDL buffers closed"
    assert (after["data"], after["lamports"]) == (before["data"], before["lamports"]), "the IDL account is unchanged"
    assert json.loads(zlib.decompress(pb.parse_anchor_idl(after, "IDL")["data"])) == json.loads(small.read_bytes())
    assert rpc.balance(refund) - refund_before == held, "the IDL buffers' rent to refund-to"
    print(f"[{label}] n5: upgraded, then idl-abort executed against the upgraded build: {pb.sol(held)} SOL returned; "
          f"the plan rehearsed it with an IDL authority of {pb.sol(rpc.balance(governance.treasury))} SOL")

    def refused(what: str, expected: str, *argv: str):
        result = subprocess.run([sys.executable, "-I", TOOL, *argv], text=True, capture_output=True, check=False)
        assert result.returncode != 0, f"{what}: not refused"
        assert expected in result.stderr, f"{what}: refused for another reason: {result.stderr}"
        print(f"{what}: refused, as expected ({expected})")

    proposer = keys["proposer"].pubkey
    idl_address = pb.anchor_idl_address(n.program)
    both = pb.ANCHOR_IDL_HANDLERS_BEFORE + pb.ANCHOR_IDL_HANDLERS_AFTER[:2]
    # The plan simulated the deployed program's IDL instructions on chain, and executed the IDL proposal and
    # idl-abort against the build on local validators. Here the probes pass for n (Anchor 0.31.1, deployed) and
    # refuse the Program Metadata program.
    checks = pb.read_json(str(work / "n2-plan.json"))["idl"]["handler_check"]
    assert checks["deployed"].startswith("simulated on chain"), checks
    assert checks["proposal"].startswith("IDL proposal executed on a local validator"), checks
    assert checks["abort"].startswith("idl-abort executed on a local validator"), checks
    assert not pb.undispatched_anchor_idl_handlers(rpc, n.program, idl_address, refund, both)
    assert pb.undispatched_anchor_idl_handlers(rpc, pb.PROGRAM_METADATA, idl_address, refund, both) == list(both)
    # the planner refuses a binary holding only the handlers' names (n4 read the large IDL on chain, so n2's is a
    # change)
    names_only = work / "pm-names.so"
    names_only.write_bytes((work / "pm.so").read_bytes() + b"".join(f"Instruction: {h}".encode() for h in both))
    refused("a build holding only the names of the IDL instructions", "the build does not run Anchor's IDL "
            "instructions ['IdlSetBuffer', 'IdlResizeAccount', 'IdlCloseAccount'] (simulated on a local validator",
            "plan", "--rpc", RPC, "--onchain", str(work / "n4-onchain.json"), "--so", str(names_only),
            "--idl", one_step, "--probe-image", args.image, "--out", str(work / "n5-plan.json"))
    # an Anchor 1.x build answers each of them with InstructionFallbackNotFound (101) on a local validator
    errors = pb.local_probe_errors(args.image, ANCHOR1_PROGRAM, Path(args.anchor1_so).read_bytes(),
                                   pb.anchor_idl_address(ANCHOR1_PROGRAM), None, pb.ANCHOR_IDL_HANDLERS_AFTER)
    assert errors == {h: {"InstructionError": [0, {"Custom": 101}]} for h in pb.ANCHOR_IDL_HANDLERS_AFTER}, errors
    print(f"Anchor 1.x build: {json.dumps(errors)}")
    # without an account to pay the simulation on chain, the deployed program runs on a local validator too
    plan4 = pb.read_json(str(work / "n4-plan.json"))
    checks = pb.check_anchor_idl(rpc, pb.read_json(str(work / "n4-onchain.json")), plan4["idl"],
                                 Path(new_so).read_bytes(), pb.pack_idl(small.read_bytes()), [], args.image, refund)
    assert all("local validator" in how for how in checks.values()), checks
    print("IDL instruction checks: n passes; Program Metadata, names only and Anchor 1.x are refused")

    airdrop(rpc, proposer, 5)
    # an upgrade authority that changed since the plan gets no buffer, which stays the proposer's
    held = n.write_program_buffer(new_so)
    stale = pb.read_json(str(work / "n4-onchain.json"))
    stale["signer"] = refund
    pb.write_json(str(work / "n4-stale-onchain.json"), stale)
    refused("a handoff to a changed authority",
            f"the upgrade authority of {n.program} is now {multisig.signer}, the run proposes for {refund}",
            "handoff", "--rpc", RPC, "--keypair", str(work / "proposer.json"), "--plan", str(work / "n4-plan.json"),
            "--onchain", str(work / "n4-stale-onchain.json"), "--program-buffer", held)
    assert pb.read_bpf_buffer(rpc, held)["authority"] == proposer, "the buffer stays the proposer's"
    # an authority that moves while the handoff is in flight: the handoff fails, the buffer is the authority's
    # it went to, which closes it
    try:
        with MovedAuthority(pb.programdata_address(n.program), refund):
            pb.cmd_handoff(argparse.Namespace(
                rpc=RPC, keypair=str(work / "proposer.json"), plan=str(work / "n4-plan.json"),
                onchain=str(work / "n4-onchain.json"), program_buffer=held, idl_buffer="", idl="",
                compute_unit_price=0, verified_build=False, settings="", repository="", out=""))
        raise AssertionError("the handoff missed the moved authority")
    except pb.Failure as e:
        assert f"changed to {refund} during the handoff: the buffer {held} is now held by {multisig.signer}" in str(e)
        print(f"handoff during an authority move refused, as expected: {str(e)[:120]}")
    close = pb.executor_bound(pb.ix_bpf_close_buffer(held, refund, multisig.signer), executor.pubkey)
    multisig.run([pb.multisig_entry("close-buffer", close)], (executor,))
    assert rpc.account(held) is None and not pb.find_buffers(rpc, proposer)

    # a run that fails after writing the Anchor IDL buffers: close-buffers --program closes them; until then
    # sweep --program keeps the fees of that close. Twice: the first chunk's write lands while the RPC shows
    # no status for it, so the writer reads the buffer instead of sending the chunk again; and its first send
    # loses its response and the RPC's repeat is refused, so the writer polls rather than signing another.
    idl_account = rpc.account(idl_address)
    plan3 = pb.read_json(str(work / "n3-plan.json"))
    packed = pb.pack_idl(large.read_bytes())

    def write(tag: str) -> dict:
        pb.write_anchor_idl_buffer(argparse.Namespace(
            rpc=RPC, keypair=str(work / "proposer.json"), idl=str(large), compute_unit_price=0,
            buffer_keypair=str(work / f"idl-buffer-{tag}.json"), out=str(work / f"idl-buffer-{tag}.txt")), plan3)
        return pb.parse_anchor_idl(rpc.account(Path(work / f"idl-buffer-{tag}.txt").read_text().strip()), tag)

    with HiddenWrite() as hidden:
        written = write("hidden")
    assert hidden.target and hidden.hidden >= 2, "a landed write showed no status"
    assert written["data"] == packed, "no chunk appended twice"
    print(f"a landed write hidden from {hidden.hidden} status reads: the buffer holds the IDL once")
    with LostSend() as lost:
        written = write("lost")
    chunks = -(-len(packed) // pb.ANCHOR_IDL_WRITE_CHUNK)
    assert lost.lost and len(lost.signed) == 1 + chunks, f"{len(lost.signed)} signed, {1 + chunks} transactions"
    assert written["data"] == packed, "no chunk appended twice"
    print(f"a write whose response was lost: {len(lost.signed)} transactions signed once each, the IDL once")
    assert len(pb.find_anchor_idl_buffers(rpc, proposer, n.program)) == 4, "two IDL and two empty buffers"
    tool("sweep", "--rpc", RPC, "--keypair", str(work / "proposer.json"), "--refund-to", refund, "--program", n.program)
    assert rpc.balance(proposer) == rpc.rent(0) + pb.CLOSE_FEE_RESERVE, "the sweep keeps the reserve"
    tool("close-buffers", "--rpc", RPC, "--keypair", str(work / "proposer.json"), "--refund-to", refund,
         "--program", n.program)
    tool("sweep", "--rpc", RPC, "--keypair", str(work / "proposer.json"), "--refund-to", refund, "--program", n.program)
    assert not pb.find_anchor_idl_buffers(rpc, proposer, n.program) and not pb.find_buffers(rpc, proposer)
    assert rpc.balance(proposer) == 0
    assert rpc.account(idl_address) == idl_account, "the IDL account is left alone"
    print(f"[{label}] multisig scenarios passed")


def run_suite(args, mainnet_like: bool):
    work = Path(tempfile.mkdtemp(prefix="pb-test-"))
    os.chmod(work, 0o755)
    # the tool keeps the slot of its last confirmed transaction in RUNNER_TEMP; a fresh ledger starts below it
    (work / "runner-temp").mkdir()
    os.environ["RUNNER_TEMP"] = str(work / "runner-temp")
    for name, src in (("pm.so", args.pm_so), ("old.so", args.old_so), ("new.so", args.new_so),
                      ("executor.so", args.executor_so), ("msig.so", args.multisig_so),
                      ("otter.so", args.otter_verify_so)):
        (work / name).write_bytes(Path(src).read_bytes())
    keys = {k: pb.Keypair.generate() for k in ("proposer", "refund", "voter", "executor", "a", "b", "g", "e",
                                                "o1", "o2", "o3")}
    keys["proposer"].save(str(work / "proposer.json"))
    os.chmod(work / "proposer.json", 0o644)  # readable by the CLI container
    executor = keys["executor"].pubkey
    treasury = pb.find_pda([b"treasury"], executor)
    program_a, program_b, program_g = keys["a"].pubkey, keys["b"].pubkey, keys["g"].pubkey
    multisig = Multisig(None, keys["voter"], [keys["o1"], keys["o2"], keys["o3"]], 2)
    # n runs the builds' Anchor IDL instructions, so it sits at their declared program id, the only one an
    # Anchor program runs at
    program_n = json.loads(Path(args.idl).read_text())["address"]
    # its Anchor IDL account, as liquid staking's: small, holding more lamports than its rent (paid at an
    # older, higher rent), authority the treasury; n2's IDL, of a fixed size, grows it in one step
    one_step = work / "idl-m-one.json"
    big_idl(one_step, 100, "one")
    needed = pb.ANCHOR_IDL_HEADER + len(pb.pack_idl(one_step.read_bytes()))
    initial = json.dumps({"address": program_n, "metadata": {"name": "initial"}, "instructions": []})
    idl_file = anchor_idl_account(work, program_n, treasury, initial.encode(), (needed + 300 + 128) * 6960 - 1234)
    validator = Validator(
        args.image, work,
        # g starts as the Program Metadata binary, n as the otter-verify one; each is upgraded to the build,
        # padded where needed so that it outgrows them (outgrowing)
        [(program_a, "old.so", treasury), (program_b, "old.so", treasury), (program_g, "pm.so", treasury),
         (program_n, "otter.so", multisig.signer)],
        [(pb.PROGRAM_METADATA, "pm.so"), (executor, "executor.so"), (MULTISIG_PROGRAM, "msig.so"),
         (pb.OTTER_VERIFY, "otter.so")],
        [pb.FEATURE_EXTEND_PROGRAM_CHECKED] if mainnet_like else [],
        [(pb.anchor_idl_address(program_n), idl_file)])
    rpc = validator.rpc
    refund = keys["refund"].pubkey
    new_so, old_so = str(work / "new.so"), str(work / "old.so")
    label = "mainnet features" if mainnet_like else "all features"
    try:
        assert pb.feature_active(rpc, pb.FEATURE_EXTEND_PROGRAM_CHECKED) == (not mainnet_like)
        airdrop(rpc, keys["voter"].pubkey, 5)
        governance = Governance(rpc, executor, keys["voter"])

        # growth: the build outgrows the program data
        g = Scenario(work, args.image, rpc, program_g, keys, governance)
        before = pb.read_program(rpc, program_g)
        grown = outgrowing(work, new_so, "pm.so", "new-g.so", pb.LOADER_MIN_EXTEND)
        result = g.propose(grown, None, "g1")
        extend = result["plan"]["extend"]
        assert extend and extend["mode"] == ("proposer" if mainnet_like else "proposal"), extend
        after_write = pb.read_program(rpc, program_g)
        if mainnet_like:
            assert after_write["capacity"] >= Path(grown).stat().st_size, "proposer extended before the vote"
            assert after_write["hash"] == before["hash"], "the deployed code is untouched"
            assert len(result["payloads"]["upgrade"]) == 1, "the proposal is the upgrade alone"
        else:
            assert after_write["capacity"] == before["capacity"], "nothing extends before the vote"
            assert len(result["payloads"]["upgrade"]) == len(extend["steps"]) + 1
            # the upgrade executed before the extensions fails without effect
            try:
                governance.execute([result["payloads"]["upgrade"][-1]])
                raise AssertionError("upgrade ran before the extension")
            except pb.Failure as e:
                print(f"early upgrade refused as expected: {str(e).splitlines()[0][:100]}")
        governance.execute(result["payloads"]["upgrade"])
        g.check_upgraded(grown, result, None)
        print(f"[{label}] growth: {extend['mode']} extended {extend['bytes']} bytes in "
              f"{len(extend['steps'])} step(s), rent {pb.sol(extend['rent'])} SOL")

        # program a: upgrade with a first, small IDL
        a = Scenario(work, args.image, rpc, program_a, keys, governance)
        result = a.propose(new_so, args.idl, "a1")
        assert result["plan"]["idl"]["mode"] == "create"
        governance.execute(result["payloads"]["upgrade"])
        a.check_upgraded(new_so, result, args.idl)

        # program a: back to the old build with a smaller IDL (update + trim)
        small = work / "idl-small.json"
        idl = json.loads(Path(args.idl).read_text())
        idl["instructions"] = idl["instructions"][:1]
        small.write_text(json.dumps(idl))
        result = a.propose(old_so, str(small), "a2")
        assert result["plan"]["idl"]["mode"] == "update"
        governance.execute(result["payloads"]["upgrade"])
        a.check_upgraded(old_so, result, str(small))

        # program a: same IDL again is left alone, the vote fails, the abort proposal refunds
        result = a.propose(new_so, str(small), "a3")
        assert result["plan"]["idl"]["mode"] == "unchanged" and not result["idl_buffer"]
        before = rpc.balance(refund)
        governance.execute(result["payloads"]["abort"])
        assert rpc.account(result["program_buffer"]) is None
        assert pb.read_program(rpc, program_a)["hash"] == pb.executable_hash(Path(old_so).read_bytes())
        assert rpc.balance(refund) - before == result["plan"]["costs"]["program_buffer_rent"]

        # program b: a large IDL (create with extends), then a much larger one (update with extends)
        b = Scenario(work, args.image, rpc, program_b, keys, governance)
        large, larger = work / "idl-large.json", work / "idl-larger.json"
        big_idl(large, 400, "a")
        big_idl(larger, 1300, "b")

        # program b: the first IDL's proposal fails the vote; the abort leaves the canonical address prefunded,
        # System-owned, and the next run still creates the IDL there
        result = b.propose(new_so, str(large), "b0")
        assert result["plan"]["idl"]["mode"] == "create"
        governance.execute(result["payloads"]["abort"])
        metadata = rpc.account(pb.canonical_metadata_address(program_b))
        assert metadata and metadata["owner"] == pb.SYSTEM_PROGRAM and metadata["lamports"] > 0, metadata
        assert rpc.account(result["program_buffer"]) is None and rpc.account(result["idl_buffer"]) is None
        print(f"[{label}] b0: aborted, {pb.sol(metadata['lamports'])} SOL left at the canonical IDL address")
        for idl_file, tag, mode, so in ((large, "b1", "create", new_so), (larger, "b2", "update", old_so)):
            result = b.propose(so, str(idl_file), tag)
            assert result["plan"]["idl"]["mode"] == mode
            groups = result["payloads"]["upgrade"]
            print(f"[{label}] {tag}: {[len(g) for g in groups]} instructions per proposal transaction")
            if mode == "create":
                # the data transaction executed before the sizing ones fails without effect
                try:
                    governance.execute([groups[-1]])
                    raise AssertionError("data transaction ran before allocation")
                except pb.Failure as e:
                    print(f"out-of-order data transaction refused as expected: {str(e).splitlines()[0][:100]}")
            governance.execute(groups)
            b.check_upgraded(so, result, str(idl_file))

        # a run that fails after writing: close-buffers returns everything the proposer still owns
        airdrop(rpc, keys["proposer"].pubkey, 5)
        a.write_program_buffer(new_so)
        tool("write-idl-buffer", "--rpc", RPC, "--keypair", str(work / "proposer.json"), "--idl", str(large),
             "--buffer-keypair", str(work / "idl-buffer-keypair.json"), "--out", str(work / "idl-buffer.txt"))
        assert len(pb.find_buffers(rpc, keys["proposer"].pubkey)) == 2
        tool("close-buffers", "--rpc", RPC, "--keypair", str(work / "proposer.json"), "--refund-to", refund)
        tool("sweep", "--rpc", RPC, "--keypair", str(work / "proposer.json"), "--refund-to", refund)
        assert not pb.find_buffers(rpc, keys["proposer"].pubkey)
        assert rpc.balance(keys["proposer"].pubkey) == 0

        # the handoff's upgrade simulation refuses a buffer the loader does not take, before anything moves
        airdrop(rpc, keys["proposer"].pubkey, 5)
        junk = junk_buffer(rpc, keys["proposer"], 512)
        try:
            pb.simulate_upgrade(rpc, {"program": program_a, "refund_to": refund}, pb.read_program(rpc, program_a),
                                junk, keys["proposer"].pubkey, treasury)
            raise AssertionError("the upgrade simulation accepted a buffer that is no program")
        except pb.Failure as e:
            assert "the loader would refuse it at execution" in str(e), e
            print(f"[{label}] upgrade simulation refused a junk buffer: {str(e).splitlines()[0][:120]}")
        assert pb.read_bpf_buffer(rpc, junk)["authority"] == keys["proposer"].pubkey, "nothing moved"
        tool("close-buffers", "--rpc", RPC, "--keypair", str(work / "proposer.json"), "--refund-to", refund)
        tool("sweep", "--rpc", RPC, "--keypair", str(work / "proposer.json"), "--refund-to", refund)

        airdrop(rpc, keys["voter"].pubkey, 5)
        multisig.rpc = rpc
        multisig_scenarios(args, work, rpc, keys, governance, multisig, program_n, label, mainnet_like)

        print(f"\n[{label}] ALL SCENARIOS PASSED (work dir {work})\n")
    finally:
        validator.stop()


class ScriptedRpc(pb.Rpc):
    """An RPC that answers send_and_confirm from a script: getSignatureStatuses returns the next of
    `statuses`, and the blockhash reads as expired from the first height read on."""

    def __init__(self, statuses: list):
        super().__init__("http://scripted.invalid", job_slot=False)
        self.statuses = list(statuses)

    def call(self, method, params=None, attempts=6):
        if method == "getLatestBlockhash":
            return {"value": {"blockhash": pb.SYSTEM_PROGRAM, "lastValidBlockHeight": 10}}
        if method == "sendTransaction":
            return "sent"
        if method == "getSignatureStatuses":
            return {"value": [self.statuses.pop(0)]}
        if method == "getEpochInfo":
            return {"blockHeight": 11, "absoluteSlot": 7}
        raise AssertionError(f"unexpected {method}")


def unit_tests():
    """send_and_confirm's reading of statuses: an error raises only once confirmed; one seen at processed can
    vanish with its fork, so at expiry it counts as not landed."""
    payer = pb.Keypair.generate()
    send = [pb.ix_transfer(payer.pubkey, pb.SYSTEM_PROGRAM, 1)]
    err = {"InstructionError": [0, {"Custom": 1}]}
    rpc = ScriptedRpc([None, {"err": err, "confirmationStatus": "processed", "slot": 5}])
    try:
        pb.send_and_confirm(rpc, payer, send, label="processed error", resend=False)
        raise AssertionError("a processed error settled the transaction")
    except pb.ExpiredUnconfirmed:
        pass
    rpc = ScriptedRpc([{"err": err, "confirmationStatus": "confirmed", "slot": 5}])
    try:
        pb.send_and_confirm(rpc, payer, send, label="confirmed error", resend=False)
        raise AssertionError("a confirmed error was not raised")
    except pb.ExpiredUnconfirmed:
        raise AssertionError("a confirmed error read as unconfirmed") from None
    except pb.Failure as e:
        assert "failed" in str(e), e
    print("unit: a processed error expires unconfirmed, a confirmed one fails")

    gov_program = pb.Keypair.generate().pubkey
    entry = {"label": "upgrade", "base64": "AA=="}
    lines = pb.proposal_section({"upgrade": [[entry]], "abort": [[entry]]},
                                {"governance": "G", "governance_program": gov_program, "realm": "R"}, "F", False)
    commands = [line for line in lines if line.startswith("pnpm cli ")]
    assert len(commands) == 4 and all(f" --program-id {gov_program} " in c for c in commands), commands
    assert not any("usb://ledger" in c for c in commands), commands
    print("unit: the proposal commands name the governance program and leave the wallet to the signer")

    # multisig-tool is gone (spl-governance-cli carries the owners' commands): a file that still sets it is refused
    workspace = Path(tempfile.mkdtemp(prefix="pb-settings-"))
    (workspace / ".github").mkdir()
    (workspace / ".github/program-buffer.toml").write_text(
        'library-name = "test_program"\nbase-image = "example/image:1"\nmultisig-tool = "scripts/multisig"\n')
    git = ["git", "-C", str(workspace), "-c", "user.name=test", "-c", "user.email=test@example.invalid"]
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "settings"], check=True)
    result = subprocess.run([sys.executable, "-I", TOOL, "settings", "--workspace", str(workspace), "--file",
                             ".github/program-buffer.toml", "--out", str(workspace / "settings.json")],
                            text=True, capture_output=True, check=False)
    assert result.returncode and "unknown key(s) ['multisig-tool']" in result.stderr, result.stderr
    shutil.rmtree(workspace)
    print("unit: a settings file with the removed multisig-tool key is refused")

    def settings(toml: str, *caller: str) -> tuple[subprocess.CompletedProcess, dict]:
        ws = Path(tempfile.mkdtemp(prefix="pb-arch-"))
        (ws / ".github").mkdir()
        image = "" if "base-image" in toml else 'base-image = "example/image:1"\n'
        (ws / ".github/program-buffer.toml").write_text(f'library-name = "test_program"\n{image}{toml}')
        g = ["git", "-C", str(ws), "-c", "user.name=test", "-c", "user.email=test@example.invalid"]
        subprocess.run(["git", "init", "-q", str(ws)], check=True)
        subprocess.run([*g, "add", "-A"], check=True)
        subprocess.run([*g, "commit", "-q", "-m", "settings"], check=True)
        done = subprocess.run([sys.executable, "-I", TOOL, "settings", "--workspace", str(ws), "--file",
                               ".github/program-buffer.toml", "--out", str(ws / "settings.json"), *caller],
                              text=True, capture_output=True, check=False)
        out = json.loads((ws / "settings.json").read_text()) if done.returncode == 0 else {}
        shutil.rmtree(ws)
        return done, out

    _, out = settings("")
    assert out["build-argv"][-4:] == ["--base-image", "example/image:1", "--arch", "v3"], out["build-argv"]
    assert (out["arch"], out["source"]["arch"]) == ("v3", "derived"), out
    _, out = settings('arch = "v0"\n', "--arch=v2")
    assert out["build-argv"][-2:] == ["--arch", "v0"] and out["source"]["arch"] == "file", out
    _, out = settings("", "--arch=v2")
    assert out["build-argv"][-2:] == ["--arch", "v2"] and out["source"]["arch"] == "caller", out
    done, _ = settings('arch = "v4"\n')
    assert done.returncode and "must be v0, v1, v2 or v3" in done.stderr, done.stderr
    done, _ = settings('base-image = "solanafoundation/solana-verifiable-build:3.1.12"\n')
    assert done.returncode and "arch v3 needs a 4.x base-image" in done.stderr, done.stderr
    done, _ = settings('base-image = "docker.io/solanafoundation/solana-verifiable-build:3.1.12"\n')
    assert done.returncode and "arch v3 needs a 4.x base-image" in done.stderr, done.stderr
    for legacy in ("3.1.12", "2.1.21"):
        _, out = settings(f'base-image = "solanafoundation/solana-verifiable-build:{legacy}"\narch = "v0"\n')
        assert "--arch" not in out["build-argv"] and out["arch"] == "v0", out
    _, out = settings('base-image = "docker.io/solanafoundation/solana-verifiable-build:2.1.21"\narch = "v0"\n')
    assert "--arch" not in out["build-argv"], out
    _, out = settings('base-image = "solanafoundation/solana-verifiable-build:4.0.3"\narch = "v0"\n')
    assert out["build-argv"][-2:] == ["--arch", "v0"], out
    _, out = settings('base-image = "solanafoundation/solana-verifiable-build:4.0.3"\n')
    assert out["build-argv"][-2:] == ["--arch", "v3"], out
    _, out = settings('cargo-args = "--features x"\n')
    argv = out["build-argv"]
    assert argv.index("--arch") < argv.index("--") and argv[-2:] == ["--features", "x"], argv
    pinned = pb.pinned_build_argv({**out, "base-image-digest": "example/image@sha256:abc"})
    assert "--arch v3 -- --features x" in shlex.join(pinned) and "example/image@sha256:abc" in pinned, pinned
    print("unit: arch defaults to v3, the file wins over the caller, and the voters' command carries it")

    # the write job's proposal refusals, made by the plan first so that a dry run fails; no RPC is reached
    work = Path(tempfile.mkdtemp(prefix="pb-unit-"))
    ms, signer_key, prog, refund = (pb.Keypair.generate().pubkey for _ in range(4))
    onchain = {"program": prog, "programdata": pb.programdata_address(prog), "signer": signer_key,
               "hash": "0" * 64, "capacity": 1 << 20, "programdata_size": 1 << 20, "last_deploy_slot": 1,
               "multisig": {"multisig": ms, "program": MULTISIG_PROGRAM, "signer": signer_key, "owners": [],
                            "threshold": 1, "owner_set_seqno": 0},
               "anchor_idl": {"address": pb.anchor_idl_address(prog), "exists": False},
               "verified_build": {"address": pb.otter_verify_address(prog, signer_key), "exists": False,
                                  "uploader_is_system": True},
               "idl": {"address": pb.canonical_metadata_address(prog), "exists": False}}
    unit_settings = {"commit": "0" * 40, "build-argv": ["true"], "solana-verify-version": "0.4.15",
                     "library-name": "test_program", "idl": "none", "source": {}}
    (work / "program.so").write_bytes(b"\0" * 64)

    def cli(command: str, onchain_value: dict, settings_value: dict, *argv: str) -> subprocess.CompletedProcess:
        pb.write_json(str(work / "onchain.json"), onchain_value)
        pb.write_json(str(work / "settings.json"), settings_value)
        common = {"plan": ["--rpc", "http://127.0.0.1:9", "--so", str(work / "program.so"), "--repository",
                           "example/repo", "--out", str(work / "plan.json")],
                  "proposal": ["--plan", str(work / "plan-in.json"), "--program-buffer", prog, "--refund-to", refund,
                               "--repository", "example/repo", "--run-url", "https://example.invalid/run",
                               "--out-dir", str(work / "proposal")]}[command]
        return subprocess.run([sys.executable, "-I", TOOL, command, "--onchain", str(work / "onchain.json"),
                               "--settings", str(work / "settings.json"), *common, *argv],
                              text=True, capture_output=True, check=False)

    def refused(result: subprocess.CompletedProcess, expected: str):
        assert result.returncode and expected in result.stderr, result.stderr

    for executor in (signer_key, ms):
        refused(cli("plan", onchain, unit_settings, "--executor", executor),
                "must be a public key other than the multisig and its signer")
    refused(cli("plan", {**onchain, "verified_build": {**onchain["verified_build"], "uploader_is_system": False}},
                unit_settings, "--verified-build"), "cannot pay the record's rent")
    refused(cli("plan", onchain, {**unit_settings, "close-anchor-idl": "true"}),
            "close-anchor-idl is not supported with a multisig upgrade authority")
    pb.write_json(str(work / "plan-in.json"), {"program": prog, "built_hash": "0" * 64, "idl": None, "extend": None})
    refused(cli("proposal", onchain, unit_settings), "--executor is required with a multisig upgrade authority")
    for executor in (signer_key, ms):
        try:
            pb.multisig_artifact({"extend": None}, onchain, prog, refund, executor, None)
            raise AssertionError(f"multisig.json bound to {executor}")
        except pb.Failure as e:
            assert "other than the multisig and its signer" in str(e), e
    print("unit: the plan refuses an executor that is the multisig or its signer, verified-build without a system "
          "authority and close-anchor-idl with a multisig; the proposal refuses a missing executor")

    # a Program Metadata IDL address holding a buffer: the IDL comparison and the plan refuse it, naming the close
    pm_buffer = {"owner": pb.PROGRAM_METADATA, "lamports": 1, "executable": False,
                 "data": bytes([pb.PM_DISC_BUFFER]) + bytes(32) + pb.pubkey_bytes(signer_key) + bytes(64)}
    real_account, real_rent = pb.Rpc.account, pb.Rpc.rent
    pb.Rpc.account = lambda rpc, address, commitment="confirmed": pm_buffer
    pb.Rpc.rent = lambda rpc, size: size
    try:
        (work / "idl.json").write_text(json.dumps({"address": prog, "instructions": []}))
        pb.write_json(str(work / "settings.json"), unit_settings)
        blocked = f"close it with `npx @solana-program/program-metadata close idl {prog}`"
        for run_it in (
                lambda: pb.cmd_idl_compare(argparse.Namespace(
                    rpc="http://127.0.0.1:9", workspace=str(work), settings=str(work / "settings.json"),
                    program=prog, idl=str(work / "idl.json"), out_dir=str(work / "idl"))),
                lambda: pb.cmd_plan(argparse.Namespace(
                    rpc="http://127.0.0.1:9", onchain=str(work / "onchain-pm.json"), so=str(work / "program.so"),
                    idl=str(work / "idl.json"), proposer="", refund_to="", compute_unit_price=0, verified_build=False,
                    settings="", repository="", probe_image="", executor="", out=str(work / "plan.json")))):
            plain = {k: v for k, v in onchain.items() if k != "multisig"}
            plain["idl"] = {**onchain["idl"], "exists": True,
                            "blocked": pb.pm_idl_blocked(onchain["idl"]["address"], prog, pb.read_pm_account(
                                pb.Rpc("http://127.0.0.1:9", job_slot=False), onchain["idl"]["address"]))}
            pb.write_json(str(work / "onchain-pm.json"), plain)
            try:
                run_it()
                raise AssertionError("a Program Metadata buffer at the IDL address passed")
            except pb.Failure as e:
                assert "holds a buffer, left by an unfinished program-metadata write" in str(e) and blocked in str(e), e
    finally:
        pb.Rpc.account, pb.Rpc.rent = real_account, real_rent
    print("unit: a Program Metadata buffer at the IDL address fails the IDL comparison and the plan, naming the close")

    # the source changes from the deployed release: a tag, a commit, the verified-build record's commit
    repo = work / "repo"
    git = ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for i, name in enumerate(("deployed", "fix", "feature")):
        (repo / f"{name}.rs").write_text(f"// {name}\n" * (i + 1))
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", f"{name} commit"], check=True)
        if name == "deployed":
            subprocess.run([*git, "tag", "v1"], check=True)
    deployed = subprocess.run([*git, "rev-parse", "v1"], check=True, capture_output=True, text=True).stdout.strip()

    api = work / "api"

    def pulls(commit: str, *prs: dict):
        path = api / "repos" / "example" / "repo" / "commits" / commit / "pulls"
        path.parent.mkdir(parents=True, exist_ok=True)
        pb.write_json(str(path), list(prs))

    def diff(base: str, record: dict | None = None,
             workspace: Path = repo) -> tuple[subprocess.CompletedProcess, dict | None]:
        out = work / "source-diff.json"
        out.unlink(missing_ok=True)
        pb.write_json(str(work / "onchain-vb.json"), {"verified_build": {"record": record} if record else {}})
        result = subprocess.run([sys.executable, "-I", TOOL, "source-diff", "--workspace", str(workspace), "--onchain",
                                 str(work / "onchain-vb.json"), f"--base={base}", "--repository", "example/repo",
                                 "--github-api", api.as_uri(), "--out", str(out)],
                                text=True, capture_output=True, check=False)
        return result, pb.read_json(str(out)) if out.is_file() else None

    for base, record, origin in (("v1", None, "deployed-ref"), (deployed, None, "deployed-ref"),
                                 ("", {"git_url": "https://github.com/Example/repo.git", "commit": deployed},
                                  "the verified-build record's commit")):
        result, found = diff(base, record)
        assert result.returncode == 0 and found, result.stderr
        assert (found["from"], found["origin"], found["ancestor"]) == (deployed, origin, True), found
        assert [c.split(" ", 1)[1] for c in found["commits"]] == ["feature commit", "fix commit"], found["commits"]
        assert "2 files changed" in found["stat"][-1], found["stat"]
        lines = "\n".join(pb.source_changes_lines(found, "example/repo"))
        assert f"https://github.com/example/repo/compare/{deployed}..{found['to']})" in lines and "fix commit" in lines, lines
    result, found = diff("", {"git_url": "https://github.com/other/repo", "commit": deployed})
    assert result.returncode == 0 and found is None, "another repository's record lists nothing"
    result, found = diff("", {"git_url": "https://github.com/example/repo", "commit": "f" * 40})
    assert result.returncode == 0 and found is None and "not a commit of the built repository" in result.stderr
    # a branch of the checkout, which actions/checkout fetches as origin/<branch>
    subprocess.run([*git, "update-ref", "refs/remotes/origin/release", deployed], check=True)
    result, found = diff("release")
    assert result.returncode == 0 and found and found["from"] == deployed, result.stderr
    result, found = diff("nosuch")
    assert result.returncode and "deployed-ref 'nosuch' is not a commit of the built repository" in result.stderr
    result, found = diff("--all")
    assert result.returncode and "deployed-ref '--all' is not a commit of the built repository" in result.stderr
    # a rollback: the deployed release is a later commit, which the build lacks
    subprocess.run([*git, "checkout", "-q", "-b", "later"], check=True)
    (repo / "later.rs").write_text("// later\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "later commit"], check=True)
    subprocess.run([*git, "checkout", "-q", "-"], check=True)
    result, found = diff("later")
    assert result.returncode == 0 and found and not found["ancestor"] and not found["commits"], found
    assert [c.split(" ", 1)[1] for c in found["dropped"]] == ["later commit"], found
    lines = "\n".join(pb.source_changes_lines(found, "example/repo"))
    assert f"compare/{found['from']}..{found['to']})" in lines and "removes these 1 commit(s)" in lines, lines
    assert found["merged"] is None and "are not read from GitHub" in result.stderr, result.stderr
    # a deployed-ref inside a PR that main squash-merged and whose branch is deleted: only refs/pull/N/head has it
    upstream = work / "upstream"
    up = ["git", "-C", str(upstream), "-c", "user.name=test", "-c", "user.email=test@example.invalid"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(upstream)], check=True)

    def commit(subject: str, file: str) -> str:
        (upstream / f"{file}.rs").write_text(f"// {file}\n")
        subprocess.run([*up, "add", "-A"], check=True)
        subprocess.run([*up, "commit", "-q", "-m", subject], check=True)
        return subprocess.run([*up, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    commit("base commit", "base_commit")
    subprocess.run([*up, "checkout", "-q", "-b", "pr"], check=True)
    pr_one = commit("pr one", "pr_one")
    pr_head = commit("pr two", "pr_two")
    subprocess.run([*up, "checkout", "-q", "main"], check=True)
    subprocess.run([*up, "update-ref", "refs/pull/7/head", "pr"], check=True)
    subprocess.run([*up, "merge", "-q", "--squash", "pr"], check=True, capture_output=True)
    subprocess.run([*up, "commit", "-q", "-m", "squash pr (#7)"], check=True)
    squashed = subprocess.run([*up, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run([*up, "branch", "-q", "-D", "pr"], check=True)
    commit("main two", "main_two")
    subprocess.run([*up, "checkout", "-q", "-b", "open"], check=True)
    open_one = commit("open one", "open_one")
    subprocess.run([*up, "update-ref", "refs/pull/9/head", "open"], check=True)
    subprocess.run([*up, "checkout", "-q", "main"], check=True)
    clone = work / "clone"
    subprocess.run(["git", "clone", "-q", upstream.as_uri(), str(clone)], check=True)
    pulls(pr_head, {"number": 7, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": squashed})
    result, found = diff(pr_head, workspace=clone)
    assert result.returncode == 0 and found and not found["ancestor"] and found["dropped"] == [], result.stderr
    assert found["merged"] == {"pr": 7, "commit": squashed, "same_tree": True, "stat": []}, found
    assert [c.split(" ", 1)[1] for c in found["commits"]] == ["main two", "squash pr (#7)"], found["commits"]
    lines = "\n".join(pb.source_changes_lines(found, "example/repo"))
    assert (f"`{pr_head}` is a commit of PR #7, which GitHub merged as `{squashed[:7]}` with the same tree." in lines
            and "removes these" not in lines), lines
    # a commit inside the PR: the merge also holds the PR's later commits
    pulls(pr_one, {"number": 7, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": squashed})
    result, found = diff(pr_one, workspace=clone)
    assert result.returncode == 0 and found and found["dropped"] == [], result.stderr
    merged = found["merged"]
    assert (merged["pr"], merged["commit"], merged["same_tree"]) == (7, squashed, False), found
    assert any("pr_two.rs" in row for row in merged["stat"]), merged
    lines = "\n".join(pb.source_changes_lines(found, "example/repo"))
    assert (f"merged as `{squashed[:7]}`, a tree that differs from it in:" in lines and "pr_two.rs" in lines
            and f"Files changed from `{pr_one}` to the built commit:" in lines and "removes these" not in lines), lines
    # an unmerged PR, and a merge GitHub records outside the build, still warn
    pulls(open_one, {"number": 9, "merged_at": None, "merge_commit_sha": open_one})
    result, found = diff(open_one, workspace=clone)
    assert result.returncode == 0 and found and found["merged"] is None, result.stderr
    assert [c.split(" ", 1)[1] for c in found["dropped"]] == ["open one"], found
    pulls(open_one, {"number": 9, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": open_one})
    result, found = diff(open_one, workspace=clone)
    assert result.returncode == 0 and found and found["merged"] is None, result.stderr
    assert "removes these 1 commit(s)" in "\n".join(pb.source_changes_lines(found, "example/repo"))
    # a proposer that is the upgrade authority itself has nothing to hand off
    same = pb.Keypair.generate()
    same.save(str(work / "same.json"))
    pb.write_json(str(work / "onchain-same.json"), {"signer": same.pubkey})
    pb.write_json(str(work / "plan-same.json"), {"program": prog})
    try:
        pb.cmd_handoff(argparse.Namespace(
            rpc="http://127.0.0.1:9", keypair=str(work / "same.json"), plan=str(work / "plan-same.json"),
            onchain=str(work / "onchain-same.json"), program_buffer=prog, idl_buffer="", idl="", compute_unit_price=0,
            verified_build=False, settings="", repository="", out=""))
        raise AssertionError("a handoff to the proposer itself ran")
    except pb.Failure as e:
        assert "is the upgrade authority: there is nothing to hand off" in str(e), e
    shutil.rmtree(work)
    print("unit: source changes from a tag, a commit, a later commit (rollback) and the verified-build record's "
          "commit; a commit of a PR GitHub merged into the build is recognised, its deleted branch fetched from "
          "the PR head, while an unmerged PR or a merge outside the build still warns; an unknown deployed-ref fails, an unknown record commit only warns; a proposer that is the "
          "upgrade authority is refused")


def mainnet_program(address: str, path: str | None) -> str:
    """The program's code as mainnet runs it (its program data after the header), cached at `path`."""
    target = Path(path) if path else Path(tempfile.gettempdir()) / f"pb-test-{address}.so"
    if not target.is_file():
        data = pb.Rpc("https://api.mainnet-beta.solana.com").account(pb.programdata_address(address))["data"]
        target.write_bytes(data[pb.BPF_PROGRAMDATA_HEADER:])
        print(f"dumped {address} from mainnet to {target}")
    return str(target)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--pm-so", required=True)
    p.add_argument("--executor-so", required=True)
    p.add_argument("--old-so", required=True)
    p.add_argument("--new-so", required=True)
    p.add_argument("--idl", required=True)
    p.add_argument("--image", default="solanafoundation/solana-verifiable-build:4.0.3")
    p.add_argument("--multisig-so", help=f"{MULTISIG_PROGRAM}, dumped from mainnet when missing")
    p.add_argument("--otter-verify-so", help=f"{pb.OTTER_VERIFY}, dumped from mainnet when missing")
    p.add_argument("--anchor1-so", help=f"{ANCHOR1_PROGRAM}, an Anchor 1.x build, dumped from mainnet when missing")
    p.add_argument("--only", choices=("mainnet", "all"), default=None)
    args = p.parse_args()
    args.multisig_so = mainnet_program(MULTISIG_PROGRAM, args.multisig_so)
    args.otter_verify_so = mainnet_program(pb.OTTER_VERIFY, args.otter_verify_so)
    args.anchor1_so = mainnet_program(ANCHOR1_PROGRAM, args.anchor1_so)
    unit_tests()
    if args.only != "all":
        run_suite(args, mainnet_like=True)
    if args.only != "mainnet":
        run_suite(args, mainnet_like=False)


if __name__ == "__main__":
    main()
