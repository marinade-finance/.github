#!/usr/bin/env python3
"""Tooling of the program-buffer workflows (see README "Program buffer proposals").

Standard library only; the commands that sign need the `cryptography` package.
"""

from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, replace
from pathlib import Path

SYSTEM_PROGRAM = "11111111111111111111111111111111"
COMPUTE_BUDGET = "ComputeBudget111111111111111111111111111111"
BPF_LOADER_UPGRADEABLE = "BPFLoaderUpgradeab1e11111111111111111111111"
PROGRAM_METADATA = "ProgM6JCCvbYkfKqJYHePx4xxSUSqJp7rh8Lyv7nk7S"
SPL_GOVERNANCE = "GovMaiHfpVPw8BAM1mbdzgmSZYDw2tdP32J2fapoQoYs"
SYSVAR_RENT = "SysvarRent111111111111111111111111111111111"
ANCHOR_IDL_IX_TAG = struct.pack("<Q", 0x0A69E9A778BCF440)  # anchor_lang::idl::IDL_IX_TAG
# IdlInstruction variants
ANCHOR_IDL_CREATE_BUFFER = 1
ANCHOR_IDL_WRITE = 2
ANCHOR_IDL_SET_BUFFER = 3
ANCHOR_IDL_SET_AUTHORITY = 4
ANCHOR_IDL_CLOSE = 5
ANCHOR_IDL_RESIZE = 6
# IdlAccount is #[account("internal")]: its discriminator is of "internal:IdlAccount", not "account:..."
ANCHOR_IDL_DISCRIMINATOR = hashlib.sha256(b"internal:IdlAccount").digest()[:8]
ANCHOR_IDL_HEADER = 44  # discriminator, authority, u32 data_len, then the zlib JSON
ANCHOR_IDL_RESIZE_LIMIT = 10_000  # IdlResize grows the account by at most this much per call
ANCHOR_IDL_WRITE_CHUNK = 900
ANCHOR_IDL_SEND_ATTEMPTS = 5  # sends of one Anchor IDL buffer transaction (each with a fresh blockhash)
NO_RESEND_ATTEMPTS = ANCHOR_IDL_SEND_ATTEMPTS
# the empty IDL buffer, created with this seed from the IDL buffer's address so that it needs no keypair
ANCHOR_IDL_EMPTY_SEED = "empty"
# Serum multisig (coral-xyz/multisig) accounts
MULTISIG_DISCRIMINATOR = hashlib.sha256(b"account:Multisig").digest()[:8]
MULTISIG_TRANSACTION_DISCRIMINATOR = hashlib.sha256(b"account:Transaction").digest()[:8]
OTTER_VERIFY = "verifycLy8mB96wd9wqq3WDXQwM4oU6r42Th37Db9fC"  # the explorer's verified-build records
OTTER_VERIFY_INITIALIZE = bytes([175, 175, 109, 31, 13, 152, 155, 237])
OTTER_VERIFY_UPDATE = bytes([219, 200, 88, 176, 158, 63, 253, 127])
SYSVAR_CLOCK = "SysvarC1ock11111111111111111111111111111111"

BPF_BUFFER_HEADER = 37  # u32 tag, Option<Pubkey> authority
BPF_PROGRAMDATA_HEADER = 45  # u32 tag, u64 slot, Option<Pubkey> authority
PM_HEADER = 96
PM_IDL_SEED = b"idl"
PM_ENCODING_UTF8 = 1
PM_COMPRESSION_ZLIB = 2
PM_FORMAT_JSON = 1
PM_DATA_SOURCE_DIRECT = 0
PM_DISC_BUFFER = 1
PM_DISC_METADATA = 2
PM_COMPRESSION_NAMES = {0: "none", 1: "gzip", 2: "zlib"}

# inactive: the proposer extends (ExtendProgram, refused in CPI); active: the proposal does (ExtendProgramChecked)
FEATURE_EXTEND_PROGRAM_CHECKED = "2oMRZEDWT2tqtYMofhmmfQ8SsjqUFzT6sYXppQDavxwz"
FEATURE_PROGRAM = "Feature111111111111111111111111111111111111"
# unless the account grows to the maximum size
LOADER_MIN_EXTEND = 10_240
# per account per top-level instruction, so per governance-executed proposal transaction
CPI_GROWTH_LIMIT = 10_240
MAX_ACCOUNT_SIZE = 10 * 1024 * 1024

PM_WRITE_CHUNK = 900
CLOSE_FEE_RESERVE = 500_000  # lamports the sweep leaves while buffers are open: fees of a later close
BPF_WRITE_CHUNK = 1000
LAMPORTS_PER_SIGNATURE = 5000
COMPUTE_UNIT_LIMIT = 200_000
FEE_MARGIN_LAMPORTS = 10_000_000
# `solana program write-buffer` first checks the payer holds the buffer rent and every write's fee at max CU
CLI_CHECK_CU_LIMIT = 1_400_000
CLI_CHECK_WRITE_CHUNK = 900
LAMPORTS_PER_SOL = 1_000_000_000
MAINNET_RPC = "https://api.mainnet-beta.solana.com"


class Failure(Exception):
    """An error the workflow reports as an annotation and fails on."""


class ExpiredUnconfirmed(Failure):
    """A transaction whose blockhash expired while no status showed it. A node that lags can still hide one
    that landed, so only the account state, read at a slot past the expiry, tells whether to send it again."""



_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + out


def b58decode(text: str) -> bytes:
    n = 0
    for c in text:
        idx = _B58.find(c)
        if idx < 0:
            raise ValueError(f"invalid base58 character {c!r} in {text!r}")
        n = n * 58 + idx
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(text) - len(text.lstrip("1"))) + raw


def pubkey_bytes(key: str) -> bytes:
    raw = b58decode(key)
    if len(raw) != 32:
        raise Failure(f"{key!r} is not a 32-byte public key")
    return raw


def is_pubkey(key: str) -> bool:
    try:
        return len(b58decode(key)) == 32
    except ValueError:
        return False


_P = 2**255 - 19
_D = -121665 * pow(121666, _P - 2, _P) % _P


def _on_curve(point: bytes) -> bool:
    """Whether 32 bytes decompress to an ed25519 point (PDAs must not)."""
    y = int.from_bytes(point, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    if x2 == 0:
        return True
    return pow(x2, (_P - 1) // 2, _P) == 1


def create_program_address(seeds: list[bytes], program: str) -> str | None:
    """The address of exactly these seeds, None when it is on the curve."""
    h = hashlib.sha256(b"".join(seeds) + pubkey_bytes(program) + b"ProgramDerivedAddress").digest()
    return None if _on_curve(h) else b58encode(h)


def find_pda(seeds: list[bytes], program: str) -> str:
    for bump in range(255, -1, -1):
        address = create_program_address([*seeds, bytes([bump])], program)
        if address:
            return address
    raise Failure(f"no PDA for seeds {seeds!r}")


def create_with_seed(base: str, seed: str, owner: str) -> str:
    return b58encode(hashlib.sha256(pubkey_bytes(base) + seed.encode() + pubkey_bytes(owner)).digest())


def programdata_address(program: str) -> str:
    return find_pda([pubkey_bytes(program)], BPF_LOADER_UPGRADEABLE)


def native_treasury_address(governance: str, governance_program: str = SPL_GOVERNANCE) -> str:
    return find_pda([b"native-treasury", pubkey_bytes(governance)], governance_program)


def pm_seed(seed: bytes) -> bytes:
    if len(seed) > 16:
        raise Failure("a Program Metadata seed is at most 16 bytes")
    return seed.ljust(16, b"\0")


def canonical_metadata_address(program: str, seed: bytes = PM_IDL_SEED) -> str:
    return find_pda([pubkey_bytes(program), pm_seed(seed)], PROGRAM_METADATA)


def executable_hash(code: bytes) -> str:
    """The hash solana-verify prints: sha256 of the bytecode without trailing zeros."""
    return hashlib.sha256(code.rstrip(b"\0")).hexdigest()


def sol(lamports: int) -> str:
    return f"{lamports / LAMPORTS_PER_SOL:.9f}".rstrip("0").rstrip(".")




# read at least at the job's last confirmed slot, so a lagging node behind a load balancer answers -32016 (retried)
MIN_CONTEXT_SLOT_METHODS = {"getAccountInfo", "getBalance", "getEpochInfo", "getLatestBlockhash",
                            "getProgramAccounts", "getMultipleAccounts", "sendTransaction", "simulateTransaction"}


class Rpc:
    def __init__(self, url: str, job_slot: bool = True):
        self.url = url
        # the job's steps are separate processes: the slot they must read at is kept in the job's temp dir
        # (not for another cluster, as a local validator is)
        temp = os.environ.get("RUNNER_TEMP") if job_slot else None
        self.slot_file = Path(temp) / "program-buffer-min-slot" if temp else None
        self.min_slot = 0
        if self.slot_file and self.slot_file.is_file():
            text = self.slot_file.read_text().strip()
            self.min_slot = int(text) if text.isdigit() else 0

    def saw_slot(self, slot: int):
        if slot > self.min_slot:
            self.min_slot = slot
            if self.slot_file:
                self.slot_file.write_text(f"{slot}\n")

    def call(self, method: str, params: list | None = None, attempts: int = 6):
        params = list(params or [])
        if self.min_slot and method in MIN_CONTEXT_SLOT_METHODS:
            if params and isinstance(params[-1], dict):
                params[-1] = {**params[-1], "minContextSlot": self.min_slot}
            else:
                params.append({"minContextSlot": self.min_slot})
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        delay = 1.0
        for attempt in range(attempts):
            try:
                # Cloudflare-fronted RPCs answer 403 to urllib's default user agent
                req = urllib.request.Request(self.url, body, {"content-type": "application/json",
                                                              "user-agent": "program-buffer/1"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    reply = json.load(resp)
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
                if attempt == attempts - 1:
                    raise Failure(f"RPC {method} failed: {e}") from e
                time.sleep(delay)
                delay *= 2
                continue
            if "error" in reply:
                err = reply["error"]
                if attempt < attempts - 1 and err.get("code") in (-32005, -32014, -32016, 429):
                    time.sleep(delay)
                    delay *= 2
                    continue
                if err.get("code") == -32016:
                    raise RpcError(method, err, f"the RPC node is still behind slot {self.min_slot}, where this "
                                                f"job's last transaction confirmed; re-run, or use another RPC")
                raise RpcError(method, err)
            return reply["result"]
        raise Failure(f"RPC {method} failed")

    def account(self, address: str, commitment: str = "confirmed") -> dict | None:
        value = self.call("getAccountInfo", [address, {"encoding": "base64", "commitment": commitment}])["value"]
        if value is None:
            return None
        return {
            "owner": value["owner"],
            "lamports": value["lamports"],
            "data": base64.b64decode(value["data"][0]),
            "executable": value["executable"],
        }

    def balance(self, address: str) -> int:
        return self.call("getBalance", [address, {"commitment": "confirmed"}])["value"]

    def rent(self, size: int) -> int:
        return self.call("getMinimumBalanceForRentExemption", [size])

    def program_accounts(self, program: str, filters: list) -> list[dict]:
        result = self.call(
            "getProgramAccounts",
            [program, {"encoding": "base64", "commitment": "confirmed", "filters": filters,
                       "dataSlice": {"offset": 0, "length": 0}}],
        )
        return [{"pubkey": a["pubkey"], "lamports": a["account"]["lamports"]} for a in result]


class RpcError(Failure):
    def __init__(self, method: str, error: dict, hint: str = ""):
        self.error = error
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        logs = data.get("logs")
        detail = f"RPC {method}: {error.get('message')}"
        if data.get("err") is not None:
            detail += f" ({json.dumps(data['err'])})"
        if hint:
            detail += f": {hint}"
        if logs:
            detail += "\n  " + "\n  ".join(logs)
        super().__init__(detail)




@dataclass(frozen=True)
class Meta:
    pubkey: str
    signer: bool = False
    writable: bool = False


@dataclass(frozen=True)
class Ix:
    program: str
    accounts: tuple[Meta, ...]
    data: bytes
    label: str = ""


def ro(key: str) -> Meta:
    return Meta(key)


def rw(key: str) -> Meta:
    return Meta(key, writable=True)


def signer(key: str, writable: bool = False) -> Meta:
    return Meta(key, signer=True, writable=writable)


def ix_transfer(source: str, destination: str, lamports: int) -> Ix:
    return Ix(SYSTEM_PROGRAM, (signer(source, True), rw(destination)), struct.pack("<IQ", 2, lamports),
              f"System transfer {sol(lamports)} SOL to {destination}")


def ix_create_account(payer: str, new: str, lamports: int, space: int, owner: str) -> Ix:
    data = struct.pack("<IQQ", 0, lamports, space) + pubkey_bytes(owner)
    return Ix(SYSTEM_PROGRAM, (signer(payer, True), signer(new, True)), data, f"System create account {new}")


def ix_create_account_with_seed(payer: str, base: str, seed: str, lamports: int, space: int, owner: str) -> Ix:
    new = create_with_seed(base, seed, owner)
    data = (struct.pack("<I", 3) + pubkey_bytes(base) + struct.pack("<Q", len(seed.encode())) + seed.encode()
            + struct.pack("<QQ", lamports, space) + pubkey_bytes(owner))
    return Ix(SYSTEM_PROGRAM, (signer(payer, True), rw(new), signer(base)), data,
              f"System create account {new} (seed {seed!r} of {base})")


def ix_compute_unit_limit(units: int) -> Ix:
    return Ix(COMPUTE_BUDGET, (), struct.pack("<BI", 2, units))


def ix_compute_unit_price(micro_lamports: int) -> Ix:
    return Ix(COMPUTE_BUDGET, (), struct.pack("<BQ", 3, micro_lamports))




def ix_bpf_upgrade(program: str, buffer: str, spill: str, authority: str) -> Ix:
    accounts = (rw(programdata_address(program)), rw(program), rw(buffer), rw(spill), ro(SYSVAR_RENT),
                ro(SYSVAR_CLOCK), signer(authority))
    return Ix(BPF_LOADER_UPGRADEABLE, accounts, struct.pack("<I", 3),
              f"BPF loader Upgrade {program} from buffer {buffer}, buffer lamports to {spill}")


def anchor_idl_address(program: str) -> str:
    """The legacy Anchor IDL account: create_with_seed(find_program_address([]), "anchor:idl", program)."""
    base = find_pda([], program)
    return b58encode(hashlib.sha256(pubkey_bytes(base) + b"anchor:idl" + pubkey_bytes(program)).digest())


def ix_anchor_idl_close(program: str, authority: str, destination: str) -> Ix:
    """Anchor's built-in IdlCloseAccount, handled by the program itself (Anchor before 1.0)."""
    idl = anchor_idl_address(program)
    return Ix(program, (rw(idl), signer(authority), rw(destination)), ANCHOR_IDL_IX_TAG + bytes([ANCHOR_IDL_CLOSE]),
              f"Anchor IdlCloseAccount {idl} of {program}, lamports to {destination}")


# Anchor's built-in IDL instructions, on IDL buffers (program-owned, laid out as the IDL account) and the IDL account


def anchor_idl_empty_buffer(buffer: str, program: str) -> str:
    return create_with_seed(buffer, ANCHOR_IDL_EMPTY_SEED, program)


def ix_anchor_idl_create_buffer(program: str, buffer: str, authority: str) -> Ix:
    return Ix(program, (rw(buffer), signer(authority)), ANCHOR_IDL_IX_TAG + bytes([ANCHOR_IDL_CREATE_BUFFER]),
              f"Anchor IdlCreateBuffer {buffer} of {program}, authority {authority}")


def ix_anchor_idl_write(program: str, buffer: str, authority: str, chunk: bytes) -> Ix:
    data = ANCHOR_IDL_IX_TAG + bytes([ANCHOR_IDL_WRITE]) + struct.pack("<I", len(chunk)) + chunk
    return Ix(program, (rw(buffer), signer(authority)), data, f"Anchor IdlWrite {len(chunk)} bytes into {buffer}")


def ix_anchor_idl_set_authority(program: str, account: str, authority: str, new_authority: str) -> Ix:
    data = ANCHOR_IDL_IX_TAG + bytes([ANCHOR_IDL_SET_AUTHORITY]) + pubkey_bytes(new_authority)
    return Ix(program, (rw(account), signer(authority)), data,
              f"Anchor IdlSetAuthority of {account} to {new_authority}")


def ix_anchor_idl_set_buffer(program: str, buffer: str, authority: str) -> Ix:
    idl = anchor_idl_address(program)
    return Ix(program, (rw(buffer), rw(idl), signer(authority)), ANCHOR_IDL_IX_TAG + bytes([ANCHOR_IDL_SET_BUFFER]),
              f"Anchor IdlSetBuffer of {idl} from buffer {buffer}")


def ix_anchor_idl_resize(program: str, authority: str, data_len: int) -> Ix:
    idl = anchor_idl_address(program)
    data = ANCHOR_IDL_IX_TAG + bytes([ANCHOR_IDL_RESIZE]) + struct.pack("<Q", data_len)
    return Ix(program, (rw(idl), signer(authority, True), ro(SYSTEM_PROGRAM)), data,
              f"Anchor IdlResize {idl} to {data_len} bytes, rent from {authority}")


def ix_anchor_idl_close_buffer(program: str, buffer: str, authority: str, destination: str) -> Ix:
    return Ix(program, (rw(buffer), signer(authority), rw(destination)), ANCHOR_IDL_IX_TAG + bytes([ANCHOR_IDL_CLOSE]),
              f"Anchor IdlCloseAccount buffer {buffer} of {program}, lamports to {destination}")


def otter_verify_address(program: str, uploader: str) -> str:
    return find_pda([b"otter_verify", pubkey_bytes(uploader), pubkey_bytes(program)], OTTER_VERIFY)


def ix_otter_verify(program: str, uploader: str, exists: bool, version: str, git_url: str, commit: str,
                    args: list[str], deploy_slot: int) -> Ix:
    """The build record the explorer's verified-build tab trusts when the upgrade authority signs it, as
    solana-verify export-pda-tx composes it. The uploader pays its rent, so it must be a system account."""
    def string(value: str) -> bytes:
        return struct.pack("<I", len(value.encode())) + value.encode()
    params = (string(version) + string(git_url) + string(commit) + struct.pack("<I", len(args))
              + b"".join(string(a) for a in args) + struct.pack("<Q", deploy_slot))
    accounts = (rw(otter_verify_address(program, uploader)), signer(uploader, writable=True), ro(program),
                ro(SYSTEM_PROGRAM))
    data = (OTTER_VERIFY_UPDATE if exists else OTTER_VERIFY_INITIALIZE) + params
    return Ix(OTTER_VERIFY, accounts, data,
              f"otter-verify {'update' if exists else 'initialize'} the verified-build record of {program}: "
              f"{git_url} at {commit}, solana-verify {version} {shlex.join(args)}")


def parse_verified_build_record(data: bytes) -> dict | None:
    """The version, git_url and commit of an otter-verify record, after its discriminator, program and signer."""
    offset, out = 72, {}
    try:
        for key in ("version", "git_url", "commit"):
            (n,) = struct.unpack_from("<I", data, offset)
            out[key] = data[offset + 4:offset + 4 + n].decode()
            offset += 4 + n
    except (struct.error, UnicodeDecodeError):
        return None
    return out


def ix_bpf_set_buffer_authority(buffer: str, authority: str, new_authority: str) -> Ix:
    return Ix(BPF_LOADER_UPGRADEABLE, (rw(buffer), signer(authority), ro(new_authority)), struct.pack("<I", 4),
              f"BPF loader SetAuthority of buffer {buffer} to {new_authority}")


def ix_bpf_close_buffer(buffer: str, recipient: str, authority: str) -> Ix:
    return Ix(BPF_LOADER_UPGRADEABLE, (rw(buffer), rw(recipient), signer(authority)), struct.pack("<I", 5),
              f"BPF loader Close buffer {buffer}, lamports to {recipient}")


def _payer_metas(payer: str | None) -> tuple[Meta, ...]:
    """The optional accounts that pay rent the program data account does not hold yet."""
    return (ro(SYSTEM_PROGRAM), signer(payer, True)) if payer else ()


def ix_bpf_extend(program: str, additional: int, payer: str | None = None) -> Ix:
    """ExtendProgram: permissionless, top-level only."""
    accounts = (rw(programdata_address(program)), rw(program), *_payer_metas(payer))
    return Ix(BPF_LOADER_UPGRADEABLE, accounts, struct.pack("<II", 6, additional),
              f"BPF loader ExtendProgram {program} by {additional} bytes")


def ix_bpf_extend_checked(program: str, authority: str, additional: int, payer: str | None = None) -> Ix:
    """ExtendProgramChecked: signed by the upgrade authority, also as an inner instruction."""
    accounts = (rw(programdata_address(program)), rw(program), signer(authority), *_payer_metas(payer))
    return Ix(BPF_LOADER_UPGRADEABLE, accounts, struct.pack("<II", 9, additional),
              f"BPF loader ExtendProgramChecked {program} by {additional} bytes")


# An absent optional Program Metadata account is passed as the program's own address.


def _pm_opt(key: str | None) -> Meta:
    return ro(key or PROGRAM_METADATA)


def ix_pm_write(buffer: str, authority: str, offset: int, data: bytes | None = None,
                source_buffer: str | None = None) -> Ix:
    payload = struct.pack("<BI", 0, offset) + (data or b"")
    what = f"from buffer {source_buffer}" if source_buffer else f"{len(data or b'')} bytes at {offset}"
    return Ix(PROGRAM_METADATA, (rw(buffer), signer(authority), _pm_opt(source_buffer)), payload,
              f"Program Metadata Write {what} into {buffer}")


def ix_pm_initialize(metadata: str, authority: str, program: str, programdata: str, seed: bytes) -> Ix:
    """Initializes metadata whose data was written into the account beforehand."""
    data = bytes([1]) + pm_seed(seed) + bytes(
        [PM_ENCODING_UTF8, PM_COMPRESSION_ZLIB, PM_FORMAT_JSON, PM_DATA_SOURCE_DIRECT])
    accounts = (rw(metadata), signer(authority), ro(program), ro(programdata), _pm_opt(None))
    return Ix(PROGRAM_METADATA, accounts, data, f"Program Metadata Initialize {metadata} (seed {seed.decode()})")


def ix_pm_set_authority(account: str, authority: str, new_authority: str | None) -> Ix:
    data = bytes([2]) + (bytes([1]) + pubkey_bytes(new_authority) if new_authority else bytes([0]))
    accounts = (rw(account), signer(authority), _pm_opt(None), _pm_opt(None))
    return Ix(PROGRAM_METADATA, accounts, data, f"Program Metadata SetAuthority of {account} to {new_authority}")


def ix_pm_set_data(metadata: str, authority: str, buffer: str, program: str, programdata: str) -> Ix:
    data = bytes([3, PM_ENCODING_UTF8, PM_COMPRESSION_ZLIB, PM_FORMAT_JSON, PM_DATA_SOURCE_DIRECT])
    accounts = (rw(metadata), signer(authority), rw(buffer), ro(program), ro(programdata))
    return Ix(PROGRAM_METADATA, accounts, data, f"Program Metadata SetData of {metadata} from buffer {buffer}")


def ix_pm_trim(account: str, authority: str, program: str, programdata: str, destination: str) -> Ix:
    accounts = (rw(account), signer(authority), ro(program), ro(programdata), rw(destination), ro(SYSVAR_RENT))
    return Ix(PROGRAM_METADATA, accounts, bytes([5]), f"Program Metadata Trim {account}, lamports to {destination}")


def ix_pm_close(account: str, authority: str, destination: str, program: str | None = None,
                programdata: str | None = None) -> Ix:
    accounts = (rw(account), signer(authority), _pm_opt(program), _pm_opt(programdata), rw(destination))
    return Ix(PROGRAM_METADATA, accounts, bytes([6]), f"Program Metadata Close {account}, lamports to {destination}")


def ix_pm_allocate(account: str, authority: str, program: str | None = None, programdata: str | None = None,
                   seed: bytes | None = None) -> Ix:
    data = bytes([7]) + (pm_seed(seed) if seed is not None else b"")
    accounts = (rw(account), signer(authority), _pm_opt(program), _pm_opt(programdata), ro(SYSTEM_PROGRAM))
    return Ix(PROGRAM_METADATA, accounts, data, f"Program Metadata Allocate {account}")


def ix_pm_extend(account: str, authority: str, length: int, program: str | None = None,
                 programdata: str | None = None) -> Ix:
    accounts = (rw(account), signer(authority), _pm_opt(program), _pm_opt(programdata))
    return Ix(PROGRAM_METADATA, accounts, struct.pack("<BH", 8, length),
              f"Program Metadata Extend {account} by {length} bytes")


def pm_extend_chunks(length: int) -> list[int]:
    return [min(CPI_GROWTH_LIMIT, length - off) for off in range(0, length, CPI_GROWTH_LIMIT)]




def encode_instruction_data(ix: Ix) -> str:
    """Borsh InstructionData, the base64 a Realms custom instruction and spl-governance-cli take."""
    out = bytearray(pubkey_bytes(ix.program))
    out += struct.pack("<I", len(ix.accounts))
    for m in ix.accounts:
        out += pubkey_bytes(m.pubkey) + bytes([int(m.signer), int(m.writable)])
    out += struct.pack("<I", len(ix.data)) + ix.data
    return base64.b64encode(bytes(out)).decode()


def decode_instruction_data(raw: bytes, offset: int = 0) -> tuple[Ix, int]:
    program = b58encode(raw[offset:offset + 32])
    offset += 32
    (count,) = struct.unpack_from("<I", raw, offset)
    offset += 4
    metas = []
    for _ in range(count):
        metas.append(Meta(b58encode(raw[offset:offset + 32]), bool(raw[offset + 32]), bool(raw[offset + 33])))
        offset += 34
    (size,) = struct.unpack_from("<I", raw, offset)
    offset += 4
    data = raw[offset:offset + size]
    return Ix(program, tuple(metas), data), offset + size


def decode_proposal_transaction(raw: bytes) -> list[Ix]:
    """ProposalTransactionV2: type, proposal, option u8, index u16, hold-up u32, Vec<InstructionData>."""
    offset = 1 + 32 + 1 + 2 + 4
    (count,) = struct.unpack_from("<I", raw, offset)
    offset += 4
    ixs = []
    for _ in range(count):
        ix, offset = decode_instruction_data(raw, offset)
        ixs.append(ix)
    return ixs




def _compact_u16(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def compile_message(payer: str, ixs: list[Ix], blockhash: str) -> tuple[bytes, list[str]]:
    """Legacy message; returns its bytes and the required signer order."""
    flags: dict[str, list[bool]] = {payer: [True, True]}
    order = [payer]

    def add(key: str, is_signer: bool, is_writable: bool):
        if key not in flags:
            flags[key] = [is_signer, is_writable]
            order.append(key)
        else:
            flags[key][0] |= is_signer
            flags[key][1] |= is_writable

    for ix in ixs:
        for m in ix.accounts:
            add(m.pubkey, m.signer, m.writable)
        add(ix.program, False, False)

    def category(key: str) -> int:
        s, w = flags[key]
        return 0 if s and w else 1 if s else 2 if w else 3

    keys = [payer] + sorted(order[1:], key=category)  # stable: keeps first-seen order within a category
    index = {k: i for i, k in enumerate(keys)}
    signers = [k for k in keys if flags[k][0]]
    readonly_signed = sum(1 for k in signers if not flags[k][1])
    readonly_unsigned = sum(1 for k in keys if not flags[k][0] and not flags[k][1])

    msg = bytearray([len(signers), readonly_signed, readonly_unsigned])
    msg += _compact_u16(len(keys)) + b"".join(pubkey_bytes(k) for k in keys)
    msg += pubkey_bytes(blockhash)
    msg += _compact_u16(len(ixs))
    for ix in ixs:
        msg.append(index[ix.program])
        msg += _compact_u16(len(ix.accounts)) + bytes(index[m.pubkey] for m in ix.accounts)
        msg += _compact_u16(len(ix.data)) + ix.data
    return bytes(msg), signers


class Keypair:
    def __init__(self, secret64: bytes):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        if len(secret64) != 64:
            raise Failure("a keypair file holds 64 bytes")
        self._key = Ed25519PrivateKey.from_private_bytes(secret64[:32])
        public = self._key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        if public != secret64[32:]:
            raise Failure("keypair file: the public half does not match the secret")
        self.pubkey = b58encode(public)
        self.secret64 = secret64

    @classmethod
    def load(cls, path: str) -> Keypair:
        try:
            values = json.loads(Path(path).read_text())
        except (OSError, json.JSONDecodeError) as e:
            raise Failure(f"cannot read keypair {path}: {e}") from e
        return cls(bytes(values))

    @classmethod
    def generate(cls) -> Keypair:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

        key = Ed25519PrivateKey.generate()
        seed = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        return cls(seed + key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))

    def save(self, path: str):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(list(self.secret64), f)

    def sign(self, message: bytes) -> bytes:
        return self._key.sign(message)


def send_and_confirm(rpc: Rpc, payer: Keypair, ixs: list[Ix], extra_signers: tuple[Keypair, ...] = (),
                     cu_price: int = 0, label: str = "", attempts: int = 5, compute_budget: bool = True,
                     resend: bool = True, poll: float = 1.5) -> str:
    """Sends a transaction until it is confirmed; safe to retry because every caller's
    instructions either are idempotent or fail harmlessly when already applied.
    Without `compute_budget` the fee is exactly one signature per signer. Without `resend`, for instructions
    that apply twice if sent twice, it signs one transaction only, and an expired one raises ExpiredUnconfirmed
    instead of a new one, after which the RPC reads at least the slot where the expiry was seen: the caller
    decides from the accounts whether to send again. `poll` is the wait between status reads."""
    budget = [ix_compute_unit_limit(COMPUTE_UNIT_LIMIT)] if compute_budget else []
    if cu_price and compute_budget:
        budget.append(ix_compute_unit_price(cu_price))
    all_ixs = budget + ixs
    keypairs = {kp.pubkey: kp for kp in (payer, *extra_signers)}
    sent: list[str] = []
    instruction_retried = False

    def settled(statuses: list) -> str | None:
        """The signature that confirmed, None while none has; raises for one that failed once confirmed. An
        error seen only at processed can vanish with its fork, and the transaction then still land."""
        failed = None
        for sig, status in zip(sent, statuses, strict=True):
            if status is None or status.get("confirmationStatus") not in ("confirmed", "finalized"):
                continue
            if status.get("err"):
                failed = failed or (sig, status["err"])
                continue
            log(f"{label}: confirmed {sig}")
            if status.get("slot"):
                rpc.saw_slot(status["slot"])
            return sig
        if failed:
            raise Failure(f"{label}: transaction {failed[0]} failed: {failed[1]}")
        return None

    def in_flight(statuses: list) -> bool:
        """Whether one landed without an error and may still confirm."""
        return any(status is not None and not status.get("err") for status in statuses)

    for attempt in range(attempts):
        latest = rpc.call("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]
        message, signer_keys = compile_message(payer.pubkey, all_ixs, latest["blockhash"])
        missing = [k for k in signer_keys if k not in keypairs]
        if missing:
            raise Failure(f"{label}: no keypair for signer(s) {missing}")
        signatures = [keypairs[k].sign(message) for k in signer_keys]
        tx = _compact_u16(len(signatures)) + b"".join(signatures) + message
        if len(tx) > 1232:
            raise Failure(f"{label}: transaction of {len(tx)} bytes exceeds 1232")
        signature = b58encode(signatures[0])
        sent.append(signature)
        encoded = base64.b64encode(tx).decode()
        try:
            rpc.call("sendTransaction", [encoded, {"encoding": "base64", "preflightCommitment": "confirmed",
                                                  "maxRetries": 0}])
        except RpcError as e:
            # A load-balanced RPC can simulate on a node that has not seen the blockhash or the previous
            # transaction yet. Retry what that can cause; an instruction error once, in case the node lagged
            # behind the previous transaction; anything else (insufficient funds, ...) is raised at once.
            err = (e.error.get("data") or {}).get("err") if isinstance(e.error.get("data"), dict) else None
            transient = (err is None or err in ("BlockhashNotFound", "AccountNotFound")
                         or "Blockhash not found" in str(e))
            instruction = isinstance(err, dict) and "InstructionError" in err
            if not resend and (transient or instruction or err == "AlreadyProcessed"):
                # Rpc.call resends the same bytes when a response is lost, and the node answering the repeat
                # may have the first one already, or lag behind it: this transaction may still land. Never sign
                # another; rebroadcast this one until it has a status or its blockhash expires.
                log(f"{label}: preflight refused, keeping the signed transaction {signature}: {e}")
            else:
                lagging = instruction and not instruction_retried
                instruction_retried = instruction_retried or lagging
                if (transient or lagging) and attempt < attempts - 1:
                    log(f"{label}: preflight failed (attempt {attempt + 1}/{attempts}), retrying: {e}")
                    sent.pop()
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        deadline_height = latest["lastValidBlockHeight"]
        while True:
            time.sleep(poll)
            done = settled(rpc.call("getSignatureStatuses", [sent, {"searchTransactionHistory": False}])["value"])
            if done:
                return done
            if resend:
                height = rpc.call("getBlockHeight", [{"commitment": "confirmed"}])
            else:
                # the slot of the same reading: any block that can hold the transaction is at or before it
                info = rpc.call("getEpochInfo", [{"commitment": "confirmed"}])
                height, seen_slot = info["blockHeight"], info["absoluteSlot"]
            if height > deadline_height:
                # the statuses above were read before this height: a transaction that landed in between shows
                # only now, and sending another would apply it twice (an Anchor IdlWrite appends)
                again = rpc.call("getSignatureStatuses", [sent, {"searchTransactionHistory": False}])["value"]
                done = settled(again)
                if done:
                    return done
                if in_flight(again):
                    continue  # landed and not yet confirmed: poll on; an error at processed counts as not landed
                if not resend:
                    # getSignatureStatuses takes no minContextSlot, so a lagging node may still hide it
                    rpc.saw_slot(seen_slot)
                    raise ExpiredUnconfirmed(f"{label}: blockhash expired with no status for {sent}")
                log(f"{label}: blockhash expired (attempt {attempt + 1}/{attempts}), resending")
                break
            try:
                rpc.call("sendTransaction", [encoded, {"encoding": "base64", "skipPreflight": True,
                                                      "maxRetries": 0}], attempts=2)
            except Failure:
                pass
    raise Failure(f"{label}: not confirmed after {attempts} attempts (signatures {sent})")




def log(message: str):
    print(message, file=sys.stderr, flush=True)


def read_program(rpc: Rpc, program: str) -> dict:
    account = rpc.account(program)
    if account is None:
        raise Failure(f"program {program} does not exist")
    if account["owner"] != BPF_LOADER_UPGRADEABLE or struct.unpack_from("<I", account["data"])[0] != 2:
        raise Failure(f"{program} is not a program of the BPF upgradeable loader")
    programdata = b58encode(account["data"][4:36])
    pd = rpc.account(programdata)
    if pd is None or struct.unpack_from("<I", pd["data"])[0] != 3:
        raise Failure(f"programdata {programdata} of {program} is missing or not ProgramData")
    data = pd["data"]
    (slot,) = struct.unpack_from("<Q", data, 4)
    authority = b58encode(data[13:45]) if data[12] == 1 else None
    code = data[BPF_PROGRAMDATA_HEADER:]
    return {
        "program": program,
        "programdata": programdata,
        "authority": authority,
        "last_deploy_slot": slot,
        "capacity": len(code),
        "programdata_size": len(data),
        "programdata_lamports": pd["lamports"],
        "hash": executable_hash(code),
    }


def feature_active(rpc: Rpc, feature: str) -> bool:
    account = rpc.account(feature)
    return bool(account and account["owner"] == FEATURE_PROGRAM and account["data"][:1] == b"\x01")


def extension_plan(rpc: Rpc, program: dict, so_len: int, checked: bool) -> dict | None:
    """How the program data grows to hold `so_len` bytes of code, or None when it already does."""
    growth = so_len - program["capacity"]
    if growth <= 0:
        return None
    if checked:
        # one per proposal transaction: a program extends once per block
        mode, step = "proposal", CPI_GROWTH_LIMIT
        additional = -(-growth // step) * step
    else:
        mode, step = "proposer", None
        additional = max(growth, LOADER_MIN_EXTEND)
    new_size = program["programdata_size"] + additional
    if new_size > MAX_ACCOUNT_SIZE:
        if program["programdata_size"] + growth > MAX_ACCOUNT_SIZE:
            raise Failure(f"{so_len} bytes of code exceed the {MAX_ACCOUNT_SIZE}-byte account limit")
        # growing to the maximum size is exempt from the minimum
        additional = MAX_ACCOUNT_SIZE - program["programdata_size"]
        new_size = MAX_ACCOUNT_SIZE
    steps = [additional] if step is None else [min(step, additional - off) for off in range(0, additional, step)]
    return {
        "mode": mode,
        "growth": growth,
        "bytes": additional,
        "steps": steps,
        "new_capacity": new_size - BPF_PROGRAMDATA_HEADER,
        "rent": max(0, rpc.rent(new_size) - program["programdata_lamports"]),
    }


def read_bpf_buffer(rpc: Rpc, buffer: str) -> dict | None:
    account = rpc.account(buffer)
    if account is None:
        return None
    data = account["data"]
    if account["owner"] != BPF_LOADER_UPGRADEABLE or struct.unpack_from("<I", data)[0] != 1:
        raise Failure(f"{buffer} is not a BPF loader buffer")
    return {
        "authority": b58encode(data[5:37]) if data[4] == 1 else None,
        "hash": executable_hash(data[BPF_BUFFER_HEADER:]),
        "lamports": account["lamports"],
    }


def read_pm_account(rpc: Rpc, address: str, prefunded_ok: bool = False) -> dict | None:
    """None when the account does not exist; with `prefunded_ok` also when it only holds lamports
    (System-owned, no data), as an aborted proposal leaves the canonical IDL address it prefunded."""
    account = rpc.account(address)
    if account is None:
        return None
    if prefunded_ok and account["owner"] == SYSTEM_PROGRAM and not account["data"]:
        return None
    if account["owner"] != PROGRAM_METADATA:
        raise Failure(f"{address} is not owned by the Program Metadata program")
    data = account["data"]
    out = {"lamports": account["lamports"], "size": len(data), "discriminator": data[0]}
    if data[0] == PM_DISC_BUFFER:
        out["authority"] = None if data[33:65] == bytes(32) else b58encode(data[33:65])
        out["data"] = data[PM_HEADER:]
    elif data[0] == PM_DISC_METADATA:
        (length,) = struct.unpack_from("<I", data, 87)
        out.update({
            "authority": None if data[33:65] == bytes(32) else b58encode(data[33:65]),
            "mutable": bool(data[65]),
            "canonical": bool(data[66]),
            "seed": data[67:83].rstrip(b"\0").decode(errors="replace"),
            "encoding": data[83], "compression": data[84], "format": data[85], "data_source": data[86],
            "data": data[PM_HEADER:PM_HEADER + length],
        })
    return out


def pm_idl_blocked(address: str, program: str, entry: dict | None) -> str | None:
    """Why the canonical IDL address holds nothing the proposal can create or update, or None."""
    if entry is None or entry["discriminator"] == PM_DISC_METADATA:
        return None
    what = ("a buffer, left by an unfinished program-metadata write" if entry["discriminator"] == PM_DISC_BUFFER
            else f"an account of discriminator {entry['discriminator']}")
    return (f"the Program Metadata IDL address {address} of {program} holds {what}, not the IDL: close it with "
            f"`npx @solana-program/program-metadata close idl {program}`, signed by the upgrade authority (through "
            "a proposal when that is a treasury), then start a new run")


def unpack_pm_content(entry: dict) -> bytes:
    if entry["compression"] == PM_COMPRESSION_ZLIB:
        return zlib.decompress(entry["data"])
    if entry["compression"] == 1:
        return zlib.decompress(entry["data"], 16 + zlib.MAX_WBITS)
    return entry["data"]


def read_governance(rpc: Rpc, governance: str) -> dict:
    account = rpc.account(governance)
    if account is None:
        raise Failure(f"governance {governance} does not exist")
    data = account["data"]
    realm = b58encode(data[1:33])
    return {"governance": governance, "governance_program": account["owner"], "realm": realm,
            "native_treasury": native_treasury_address(governance, account["owner"])}


def parse_anchor_idl(account: dict, address: str) -> dict:
    """An Anchor IDL account or IDL buffer: they share the IdlAccount layout."""
    data = account["data"]
    if len(data) < ANCHOR_IDL_HEADER or data[:8] != ANCHOR_IDL_DISCRIMINATOR:
        raise Failure(f"{address} is not an Anchor IDL account")
    (length,) = struct.unpack_from("<I", data, 40)
    return {"authority": b58encode(data[8:40]), "data_length": length, "data": data[ANCHOR_IDL_HEADER:][:length],
            "size": len(data), "lamports": account["lamports"]}


def anchor_idl_content(entry: dict) -> bytes:
    """The IDL JSON, or an empty object when the account holds none (as a partly executed proposal leaves it)."""
    try:
        return zlib.decompress(entry["data"])
    except zlib.error:
        return b"{}"


def read_multisig(rpc: Rpc, address: str) -> dict:
    """A Serum multisig: Anchor account of owners, threshold, nonce, ownerSetSeqno. Its signer is the address
    of the seeds [multisig, nonce] under the program that owns the account."""
    account = rpc.account(address)
    if account is None:
        raise Failure(f"multisig {address} does not exist")
    data = account["data"]
    if data[:8] != MULTISIG_DISCRIMINATOR:
        raise Failure(f"{address} is not a multisig account")
    (count,) = struct.unpack_from("<I", data, 8)
    owners = [b58encode(data[12 + 32 * i:44 + 32 * i]) for i in range(count)]
    threshold, nonce, seqno = struct.unpack_from("<QBI", data, 12 + 32 * count)
    signer_key = create_program_address([pubkey_bytes(address), bytes([nonce])], account["owner"])
    if signer_key is None:
        raise Failure(f"multisig {address}: nonce {nonce} gives no signer address")
    return {"multisig": address, "program": account["owner"], "owners": owners, "threshold": threshold,
            "nonce": nonce, "owner_set_seqno": seqno, "signer": signer_key}


def read_multisig_transaction(rpc: Rpc, address: str) -> dict:
    """multisig, programId, accounts Vec<(pubkey, isSigner, isWritable)>, data, signers Vec<bool>, didExecute,
    ownerSetSeqno."""
    account = rpc.account(address)
    if account is None:
        raise Failure(f"multisig transaction {address} does not exist")
    data = account["data"]
    if data[:8] != MULTISIG_TRANSACTION_DISCRIMINATOR:
        raise Failure(f"{address} is not a multisig transaction account")
    multisig, program = b58encode(data[8:40]), b58encode(data[40:72])
    (count,) = struct.unpack_from("<I", data, 72)
    offset = 76
    metas = []
    for _ in range(count):
        metas.append(Meta(b58encode(data[offset:offset + 32]), bool(data[offset + 32]), bool(data[offset + 33])))
        offset += 34
    (size,) = struct.unpack_from("<I", data, offset)
    ix_data = data[offset + 4:offset + 4 + size]
    offset += 4 + size
    (count,) = struct.unpack_from("<I", data, offset)
    signers = [bool(b) for b in data[offset + 4:offset + 4 + count]]
    offset += 4 + count
    did_execute = bool(data[offset])
    (seqno,) = struct.unpack_from("<I", data, offset + 1)
    return {"owner": account["owner"], "multisig": multisig, "ix": Ix(program, tuple(metas), ix_data),
            "signers": signers, "did_execute": did_execute, "owner_set_seqno": seqno}




def write_json(path: str, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(value, indent=2) + "\n")


def read_json(path: str):
    return json.loads(Path(path).read_text())


def github_output(**values):
    target = os.environ.get("GITHUB_OUTPUT")
    lines = [f"{k.replace('_', '-')}={v}" for k, v in values.items()]
    if target:
        with open(target, "a") as f:
            f.write("\n".join(lines) + "\n")
    for line in lines:
        log(line)


def pack_idl(idl_bytes: bytes) -> bytes:
    return zlib.compress(idl_bytes, 9)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def canonical_json(raw: bytes) -> str:
    return hashlib.sha256(_canonical(json.loads(raw)).encode()).hexdigest()



SETTING_KEYS = ("library-name", "base-image", "solana-verify-version", "arch", "cargo-args", "idl", "anchor-image",
                "idl-rust-toolchain", "idl-committed", "close-anchor-idl", "idl-account")


def crate_version(workspace: Path, library: str) -> str:
    """[package] version of the crate whose library is `library` ([lib] name, else the package name)."""
    listed = [f for f in subprocess.run(["git", "-C", str(workspace), "ls-files", "-z", "*Cargo.toml"], check=True,
                                        capture_output=True, text=True).stdout.split("\0") if f]
    root = workspace / "Cargo.toml"
    shared = None
    if root.is_file():
        shared = tomllib.loads(root.read_text()).get("workspace", {}).get("package", {}).get("version")
    found = []
    for rel in listed:
        try:
            manifest = tomllib.loads((workspace / rel).read_text())
        except (OSError, tomllib.TOMLDecodeError):
            continue
        package = manifest.get("package")
        if not isinstance(package, dict) or "name" not in package:
            continue
        if (manifest.get("lib", {}).get("name") or package["name"].replace("-", "_")) != library:
            continue
        version = package.get("version")
        if isinstance(version, dict) and version.get("workspace"):
            version = shared
        found.append((rel, version))
    if len(found) != 1 or not isinstance(found[0][1], str):
        raise Failure(f"cargo-args uses {{version}}: no single crate with library {library} and a version: {found}")
    return found[0][1]


def cmd_settings(args):
    """Merges the settings file at the built commit over the caller's defaults."""
    workspace = Path(args.workspace)
    settings_path = workspace / args.file
    from_file = {}
    if settings_path.is_file():
        from_file = tomllib.loads(settings_path.read_text())
        unknown = sorted(set(from_file) - set(SETTING_KEYS))
        if unknown:
            raise Failure(f"{args.file}: unknown key(s) {unknown}, expected {list(SETTING_KEYS)}")
        log(f"Settings from {args.file} at the built commit: {from_file}")
    else:
        log(f"{args.file} is not in the built commit; using the caller's values")

    defaults = {k: getattr(args, k.replace("-", "_")) or "" for k in SETTING_KEYS}
    resolved = {k: str(from_file.get(k, defaults[k])) for k in SETTING_KEYS}
    source = {k: ("file" if k in from_file else "caller" if defaults[k] else "derived") for k in SETTING_KEYS}

    commit = subprocess.run(["git", "-C", str(workspace), "rev-parse", "HEAD"], check=True,
                            capture_output=True, text=True).stdout.strip()

    if not resolved["library-name"]:
        raise Failure("library-name is not set: add it to the settings file or the caller's inputs")

    if not resolved["base-image"]:
        lock = tomllib.loads((workspace / "Cargo.lock").read_text())
        versions = sorted({p["version"] for p in lock.get("package", []) if p.get("name") == "solana-program"})
        if len(versions) != 1:
            raise Failure(f"Cargo.lock pins solana-program {versions or 'not at all'}; set base-image explicitly")
        resolved["base-image"] = f"solanafoundation/solana-verifiable-build:{versions[0]}"

    if not resolved["solana-verify-version"]:
        resolved["solana-verify-version"] = "0.4.15"

    # mainnet deploys only sBPF v3 since SIMD-0500
    resolved["arch"] = resolved["arch"] or "v3"
    if resolved["arch"] not in ("v0", "v1", "v2", "v3"):
        raise Failure(f"arch {resolved['arch']!r} must be v0, v1, v2 or v3")
    image = re.fullmatch(r"solanafoundation/solana-verifiable-build:(\d+)\..*",
                         docker_repository(resolved["base-image"]))
    legacy_image = bool(image) and int(image.group(1)) < 4
    if resolved["arch"] == "v3" and legacy_image:
        raise Failure(f"arch v3 needs a 4.x base-image, {resolved['base-image']} has no v3 target: "
                      "set base-image, or arch for a cluster that still takes v0")

    idl = resolved["idl"] or "none"
    if idl == "anchor" and not resolved["anchor-image"]:
        anchor = tomllib.loads((workspace / "Anchor.toml").read_text()).get("toolchain", {}).get("anchor_version")
        if not anchor:
            raise Failure("idl = 'anchor' needs Anchor.toml [toolchain] anchor_version or anchor-image")
        major = re.match(r"\d+", anchor)
        if not major:
            raise Failure(f"Anchor.toml anchor_version {anchor!r} is not a version; set anchor-image")
        registry = "quay.io/ottersec/anchor" if int(major.group()) >= 1 else "solanafoundation/anchor"
        resolved["anchor-image"] = f"{registry}:v{anchor}"
    resolved["idl"] = idl
    close = resolved["close-anchor-idl"].strip().lower()
    if close not in ("", "true", "false"):
        raise Failure(f"close-anchor-idl {resolved['close-anchor-idl']!r} must be true or false")
    resolved["close-anchor-idl"] = "true" if close == "true" else ""
    # empty for the default, so the settings of a Program Metadata program read as before
    account = resolved["idl-account"].strip().lower()
    if account not in ("", "program-metadata", "anchor"):
        raise Failure(f"idl-account {resolved['idl-account']!r} must be program-metadata or anchor")
    resolved["idl-account"] = "anchor" if account == "anchor" else ""
    if resolved["idl-account"] and resolved["close-anchor-idl"]:
        raise Failure("close-anchor-idl would close the Anchor IDL account that idl-account = anchor publishes to")
    if resolved["idl-rust-toolchain"] and not re.fullmatch(r"[A-Za-z0-9._-]+", resolved["idl-rust-toolchain"]):
        raise Failure(f"idl-rust-toolchain {resolved['idl-rust-toolchain']!r} is not a rustup toolchain name")

    cargo_args = resolved["cargo-args"].replace("{commit}", commit).replace("{commit_short}", commit[:7])
    if "{version}" in cargo_args:
        cargo_args = cargo_args.replace("{version}", crate_version(workspace, resolved["library-name"]))
    try:
        cargo_argv = shlex.split(cargo_args)
    except ValueError as e:
        raise Failure(f"cargo-args {cargo_args!r}: {e}") from e

    build_argv = ["solana-verify", "build", "--library-name", resolved["library-name"],
                  "--base-image", resolved["base-image"]]
    # cargo-build-sbf 2.1 and early 2.2 reject --arch v0; every pre-4.x default is the v0 target
    if not (resolved["arch"] == "v0" and legacy_image):
        build_argv += ["--arch", resolved["arch"]]
    if cargo_argv:
        build_argv += ["--", *cargo_argv]
    out = {**resolved, "cargo-args": cargo_args, "cargo-argv": cargo_argv, "commit": commit,
           "build-argv": build_argv, "source": source}
    write_json(args.out, out)
    github_output(commit=commit, library_name=resolved["library-name"], base_image=resolved["base-image"],
                  solana_verify_version=resolved["solana-verify-version"], idl=idl,
                  anchor_image=resolved["anchor-image"], idl_account=resolved["idl-account"] or "program-metadata")


def cmd_build(args):
    settings = read_json(args.settings)
    log("$ " + shlex.join(settings["build-argv"]))
    subprocess.run(settings["build-argv"], cwd=args.workspace, check=True)


def docker_repository(name: str) -> str:
    """A repository name in one form for comparing: Docker Hub names without a docker.io host and with
    library/ for official images, as `ubuntu`, `library/ubuntu` and `docker.io/library/ubuntu` are one."""
    for host in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if name.startswith(host):
            name = name[len(host):]
            break
    else:
        first = name.split("/", 1)[0]
        if "/" in name and ("." in first or ":" in first or first == "localhost"):
            return name
    return name if "/" in name else f"library/{name}"


def image_digest(image: str) -> str:
    """The pulled image as name@sha256:..., a reference no retag can move."""
    if "@sha256:" in image:
        return image
    try:
        out = subprocess.run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image], check=True,
                             capture_output=True, text=True).stdout
    except subprocess.CalledProcessError as e:
        raise Failure(f"cannot inspect {image}: {e.stderr.strip()}") from None
    name = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
    digests = [d for d in json.loads(out) or [] if docker_repository(d.split("@", 1)[0]) == docker_repository(name)]
    if not digests:
        raise Failure(f"{image} has no registry digest for {name}; pull it first")
    return digests[0]


def pinned_build_argv(settings: dict) -> list[str]:
    """The build command with the base image by the digest the run pulled, when known."""
    argv = list(settings["build-argv"])
    if settings.get("base-image-digest") and "--base-image" in argv:
        argv[argv.index("--base-image") + 1] = settings["base-image-digest"]
    return argv


def cmd_record_digest(args):
    """Adds <key>-digest of a pulled image to a settings JSON, or merges another such JSON into it."""
    path = Path(args.settings)
    data = read_json(path) if path.is_file() else {}
    if args.merge:
        data.update(read_json(args.merge))
    else:
        data[f"{args.key}-digest"] = image_digest(args.image)
        log(f"{args.key} {args.image} is {data[f'{args.key}-digest']}")
    write_json(path, data)


def anchor_idl_argv(settings: dict, workspace: str, out: str) -> list[str]:
    """`anchor idl build` in anchor-image. Anchor builds the IDL on RUSTUP_TOOLCHAIN (installing it), else on
    the image's `nightly`, which can be older than what Cargo.lock needs."""
    argv = ["docker", "run", "--rm", "-v", f"{workspace}:/work", "-w", "/work"]
    if settings.get("idl-rust-toolchain"):
        argv += ["-e", f"RUSTUP_TOOLCHAIN={settings['idl-rust-toolchain']}"]
    return argv + ["--entrypoint", "anchor", settings.get("anchor-image-digest") or settings["anchor-image"],
                   "idl", "build", "-p", settings["library-name"], "-o", out]


def cmd_idl(args):
    settings = read_json(args.settings)
    workspace = Path(args.workspace).resolve()
    mode = settings["idl"]
    out = Path(args.out)
    if mode == "none":
        log("No IDL configured (idl = 'none')")
        return
    if mode == "anchor":
        argv = anchor_idl_argv(settings, str(workspace), "/work/target/program-buffer-idl.json")
        log("$ " + shlex.join(argv))
        subprocess.run(argv, check=True)
        raw = (workspace / "target" / "program-buffer-idl.json").read_bytes()
    else:
        path = workspace / mode
        if not path.is_file():
            raise Failure(f"idl = {mode!r}: no such file in the built commit")
        raw = path.read_bytes()
    idl = json.loads(raw)
    if idl.get("address") and idl["address"] != args.program:
        raise Failure(f"the IDL names program {idl['address']}, not {args.program}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(raw)
    log(f"IDL {out}: {len(raw)} bytes, sha256 {hashlib.sha256(raw).hexdigest()}")



IDL_SECTIONS = ("instructions", "accounts", "types", "events", "errors", "constants")
DIFF_LINES_SHOWN = 300


def idl_changes(old: dict, new: dict) -> dict:
    """What differs, by section and entry name, plus the other top-level keys that differ."""
    changes = {}
    for section in IDL_SECTIONS:
        before = {e.get("name"): e for e in old.get(section) or [] if isinstance(e, dict)}
        after = {e.get("name"): e for e in new.get(section) or [] if isinstance(e, dict)}
        entry = {
            "added": sorted(map(str, set(after) - set(before))),
            "removed": sorted(map(str, set(before) - set(after))),
            "changed": sorted(str(k) for k in set(before) & set(after)
                              if _canonical(before[k]) != _canonical(after[k])),
        }
        if any(entry.values()):
            changes[section] = {k: v for k, v in entry.items() if v}
    other = sorted(k for k in set(old) | set(new)
                   if k not in IDL_SECTIONS and _canonical(old.get(k)) != _canonical(new.get(k)))
    if other:
        changes["other keys"] = other
    return changes


def compare_idl(new_raw: bytes, old_raw: bytes, old_label: str, diff_path: Path) -> dict:
    new, old = json.loads(new_raw), json.loads(old_raw)
    if _canonical(new) == _canonical(old):
        return {"equal": True}
    pretty = lambda d: json.dumps(d, indent=2, sort_keys=True).splitlines()  # noqa: E731
    diff = list(difflib.unified_diff(pretty(old), pretty(new), old_label, "generated", lineterm="", n=2))
    diff_path.write_text("\n".join(diff) + "\n")
    return {"equal": False, "changes": idl_changes(old, new), "diff": diff_path.name, "diff_lines": len(diff)}


def cmd_idl_compare(args):
    """The generated IDL against the IDL the repository commits and the one on chain."""
    settings = read_json(args.settings)
    generated = Path(args.idl)
    out_dir = Path(args.out_dir)
    result = {}
    if not generated.is_file():
        log("no IDL generated, nothing to compare")
        write_json(str(out_dir / "idl-compare.json"), result)
        return
    raw = generated.read_bytes()
    committed = settings.get("idl-committed")
    if committed:
        path = Path(args.workspace) / committed
        if not path.is_file():
            result["committed"] = {"path": committed, "missing": True}
            annotate("warning", f"idl-committed {committed} is not in the built commit")
        else:
            result["committed"] = {"path": committed, **compare_idl(raw, path.read_bytes(), committed,
                                                                     out_dir / "idl-committed.diff")}
            if not result["committed"]["equal"]:
                annotate("warning", f"The committed IDL {committed} differs from the one generated from this "
                                    f"commit, which is what gets published: {result['committed']['changes']}")
    if settings.get("idl-account") == "anchor":
        address = anchor_idl_address(args.program)
        account = Rpc(args.rpc).account(address)
        content = (anchor_idl_content(parse_anchor_idl(account, address))
                   if account is not None and account["owner"] == args.program else None)
    else:
        address = canonical_metadata_address(args.program)
        entry = read_pm_account(Rpc(args.rpc), address, prefunded_ok=True)
        blocked = pm_idl_blocked(address, args.program, entry)
        if blocked:
            raise Failure(blocked)
        content = None if entry is None else unpack_pm_content(entry)
    if content is None:
        result["onchain"] = {"missing": True}
    else:
        result["onchain"] = compare_idl(raw, content, "on chain", out_dir / "idl-onchain.diff")
    write_json(str(out_dir / "idl-compare.json"), result)
    log(json.dumps(result, indent=2))


SOURCE_COMMITS_SHOWN = 50
SOURCE_STAT_SHOWN = 100


def cmd_source_diff(args):
    """The commits and files from the deployed release to the built commit: --base, else the commit of the
    verified-build record on chain when it names this repository."""
    record = (read_json(args.onchain).get("verified_build") or {}).get("record") or {}
    base, origin = args.base, "deployed-ref"
    url = f"https://github.com/{args.repository}".lower()
    if not base and record.get("git_url", "").lower().removesuffix(".git") == url:
        base, origin = record.get("commit", ""), "the verified-build record's commit"
    if not base:
        log("no deployed-ref, and no verified-build record of this repository: no source changes listed")
        return
    git = ["git", "-C", args.workspace]

    def resolve() -> str:
        # a branch of the checkout is only origin/<branch>
        for name in ([] if base.startswith("-") else [base, f"origin/{base}"]):
            found = subprocess.run([*git, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"],
                                   capture_output=True, text=True, check=False)
            if not found.returncode:
                return found.stdout.strip()
        return ""

    def merged_pr(commit: str) -> dict | None:
        """The merged PR GitHub lists for `commit`; refs/pull heads are anyone's, GitHub's merge record is not."""
        url = f"{args.github_api}/repos/{args.repository}/commits/{commit}/pulls"
        request = urllib.request.Request(url, headers={"accept": "application/vnd.github+json",
                                                       "user-agent": "program-buffer/1"})
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                pulls = json.load(resp)
        except (OSError, ValueError) as e:
            annotate("warning", f"the PRs of {commit} are not read from GitHub, a squash-merged deployed-ref is not "
                     f"recognised: {e}", "Source changes")
            return None
        return next((p for p in pulls if p.get("merged_at") and p.get("merge_commit_sha")), None)

    start, pr = resolve(), None
    if not start and re.fullmatch(r"[0-9a-fA-F]{7,40}", base):
        # a commit of a merged PR whose branch is deleted is reachable only from the PR head
        pr = merged_pr(base)
        if pr:
            subprocess.run([*git, "fetch", "--quiet", "--no-tags", "origin", f"refs/pull/{pr['number']}/head"],
                           check=False, capture_output=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
            start = resolve()
    if not start:
        message = f"{origin} {base!r} is not a commit of the built repository"
        if args.base:
            raise Failure(message)
        annotate("warning", f"{message}: no source changes listed", "Source changes")
        return

    def out(*argv: str) -> str:
        return subprocess.run([*git, *argv], check=True, capture_output=True, text=True).stdout

    def is_ancestor(commit: str, of: str) -> bool:
        return subprocess.run([*git, "merge-base", "--is-ancestor", commit, of], check=False,
                              capture_output=True).returncode == 0

    head = out("rev-parse", "HEAD").strip()
    ancestor, merged = is_ancestor(start, head), None
    if not ancestor:
        pr = pr or merged_pr(start)
        if pr and is_ancestor(pr["merge_commit_sha"], head):
            stat = out("diff", "--stat=100", start, pr["merge_commit_sha"]).splitlines()
            merged = {"pr": pr["number"], "commit": pr["merge_commit_sha"], "same_tree": not stat, "stat": stat}
    write_json(args.out, {"base": base, "origin": origin, "from": start, "to": head, "ancestor": ancestor,
                          "commits": out("log", "--format=%h %s", f"{start}..{head}").splitlines(),
                          "dropped": [] if merged else out("log", "--format=%h %s", f"{head}..{start}").splitlines(),
                          "merged": merged, "stat": out("diff", "--stat=100", start, head).splitlines()})
    log(f"source changes from {base} ({start}) to {head} written to {args.out}")


def source_changes_lines(diff: dict, repository: str) -> list[str]:
    def text(rows: list[str], shown: int) -> list[str]:
        rows = [r.replace("```", "'''") for r in rows]
        more = [f"... {len(rows) - shown} more"] if len(rows) > shown else []
        return ["```text", *rows[:shown], *more, "```"]

    def stat(rows: list[str]) -> list[str]:
        # the last line is the summary, kept however many files changed
        return text(rows[:-1], SOURCE_STAT_SHOWN)[:-1] + [rows[-1], "```", ""]

    # two dots: the diff of the two commits, as the diffstat, which a rollback's merge base would hide
    compare = f"https://github.com/{repository}/compare/{diff['from']}..{diff['to']}"
    lines = ["## Source changes", "",
             (f"From `{diff['base']}` ({diff['origin']}, `{diff['from'][:7]}`) to the built `{diff['to'][:7]}`: "
              f"{len(diff['commits'])} commit(s), [compare]({compare}). Nothing checks that it built to the "
              "deployed hash."), ""]
    if diff["commits"]:
        lines += text(diff["commits"], SOURCE_COMMITS_SHOWN) + [""]
    if diff.get("dropped"):
        lines += [(f"`{diff['base']}` is not an ancestor of the built commit (a rollback, or another branch): the "
                   f"upgrade also removes these {len(diff['dropped'])} commit(s), which the build lacks:"), ""]
        lines += text(diff["dropped"], SOURCE_COMMITS_SHOWN) + [""]
    if merged := diff.get("merged"):
        merge = f"`{diff['base']}` is a commit of PR #{merged['pr']}, which GitHub merged as `{merged['commit'][:7]}`"
        if merged["same_tree"]:
            lines += [f"{merge} with the same tree.", ""]
        else:
            lines += [f"{merge}, a tree that differs from it in:", ""] + stat(merged["stat"])
    if diff["stat"]:
        lines += [f"Files changed from `{diff['base']}` to the built commit:", ""] + stat(diff["stat"])
    return lines


def annotate(level: str, message: str, title: str = "IDL"):
    print(f"::{level} title={title}::{message}" if os.environ.get("GITHUB_ACTIONS") else f"{level}: {message}",
          file=sys.stderr)


def idl_comparison_section(compare: dict, out_dir: Path) -> list[str]:
    lines = []

    def describe(title: str, result: dict) -> list[str]:
        if result.get("equal"):
            return [f"- {title}: identical."]
        out = [f"- {title}: **differs**."]
        for section, entry in result.get("changes", {}).items():
            if section == "other keys":
                out.append(f"  - other keys: {', '.join(f'`{k}`' for k in entry)}")
            else:
                out.append(f"  - {section}: " + "; ".join(f"{kind} {', '.join(f'`{n}`' for n in names)}"
                                                        for kind, names in entry.items()))
        diff_file = out_dir / result.get("diff", "")
        if result.get("diff") and diff_file.is_file():
            diff = diff_file.read_text().splitlines()
            shown = diff[:DIFF_LINES_SHOWN]
            more = (f"\n... {len(diff) - DIFF_LINES_SHOWN} more lines in `{result['diff']}` of the artifact"
                    if len(diff) > DIFF_LINES_SHOWN else "")
            out += ["", "  <details><summary>diff</summary>", "", "  ```diff",
                    *("  " + line for line in shown), "  ```" + more, "", "  </details>"]
        return out

    committed = compare.get("committed")
    if committed:
        if committed.get("missing"):
            lines.append(f"- Committed `{committed['path']}`: not in the built commit.")
        else:
            lines += describe(f"Committed `{committed['path']}` vs generated (published)", committed)
    onchain = compare.get("onchain")
    if onchain:
        lines += (["- On chain: none yet; the proposal creates it."] if onchain.get("missing")
                  else describe("On chain vs generated (what the proposal changes)", onchain))
    return ["## IDL", "", *lines, ""] if lines else []




def cmd_onchain(args):
    rpc = Rpc(args.rpc)
    info = read_program(rpc, args.program)
    if args.multisig:
        info["multisig"] = read_multisig(rpc, args.multisig)
        if info["authority"] != info["multisig"]["signer"]:
            raise Failure(f"upgrade authority of {args.program} is {info['authority']}, not the signer "
                          f"{info['multisig']['signer']} of multisig {args.multisig}")
        info["signer"] = info["authority"]
    elif args.governance:
        info["governance"] = read_governance(rpc, args.governance)
        treasury = info["governance"]["native_treasury"]
        if info["authority"] not in (treasury, args.governance):
            raise Failure(f"upgrade authority of {args.program} is {info['authority']}, neither governance "
                          f"{args.governance} nor its native treasury {treasury}")
        info["signer"] = info["authority"]
    elif args.upgrade_authority:
        if info["authority"] != args.upgrade_authority:
            raise Failure(f"upgrade authority is {info['authority']}, expected {args.upgrade_authority}")
        info["signer"] = info["authority"]
    else:
        raise Failure("--governance, --multisig or --upgrade-authority is required")
    info["extend_program_checked"] = feature_active(rpc, FEATURE_EXTEND_PROGRAM_CHECKED)
    anchor_idl = anchor_idl_address(args.program)
    anchor_account = rpc.account(anchor_idl)
    info["anchor_idl"] = {"address": anchor_idl, "exists": anchor_account is not None}
    if anchor_account is not None and anchor_account["owner"] == args.program:
        info["anchor_idl"].update({"authority": b58encode(anchor_account["data"][8:40]),
                                   "lamports": anchor_account["lamports"]})
    if args.idl_account == "anchor":
        if anchor_account is None or anchor_account["owner"] != args.program:
            raise Failure(f"idl-account = anchor: {args.program} has no Anchor IDL account at {anchor_idl}; "
                          "creating one is not supported")
        entry = parse_anchor_idl(anchor_account, anchor_idl)
        idl_governance = args.idl_governance or args.governance
        if idl_governance:
            info["idl_governance"] = read_governance(rpc, idl_governance)
            info["idl_authority"] = info["idl_governance"]["native_treasury"]
        elif args.idl_authority:
            info["idl_authority"] = args.idl_authority
        else:
            raise Failure("idl-account = anchor needs idl-governance, whose native treasury holds the IDL authority")
        if entry["authority"] != info["idl_authority"]:
            raise Failure(f"the Anchor IDL account {anchor_idl} belongs to {entry['authority']}, not "
                          f"{info['idl_authority']}" + (f", the treasury of {idl_governance}" if idl_governance else ""))
        info["idl_account"] = "anchor"
        info["anchor_idl"].update({"size": entry["size"], "data_length": entry["data_length"],
                                   "canonical_json_sha256": canonical_json(anchor_idl_content(entry))})
    record = otter_verify_address(args.program, info["signer"])
    signer_account = rpc.account(info["signer"])
    record_account = rpc.account(record)
    info["verified_build"] = {"address": record, "exists": record_account is not None,
                              "uploader_is_system": signer_account is None or signer_account["owner"] == SYSTEM_PROGRAM}
    if record_account is not None and record_account["owner"] == OTTER_VERIFY:
        info["verified_build"]["record"] = parse_verified_build_record(record_account["data"])
    metadata = canonical_metadata_address(args.program)
    entry = read_pm_account(rpc, metadata, prefunded_ok=True)
    info["idl"] = {"address": metadata, "exists": entry is not None}
    blocked = pm_idl_blocked(metadata, args.program, entry)
    if blocked:
        # refused by the plan only when the IDL goes there
        info["idl"]["blocked"] = blocked
    elif entry is not None:
        content = unpack_pm_content(entry)
        info["idl"].update({"size": entry["size"], "data_length": len(entry["data"]),
                            "lamports": entry["lamports"],
                            "authority": entry["authority"], "mutable": entry["mutable"],
                            "canonical_json_sha256": canonical_json(content),
                            "compression": PM_COMPRESSION_NAMES.get(entry["compression"], "?")})
    write_json(args.out, info)
    log(json.dumps(info, indent=2))


def anchor_idl_resize(rpc: Rpc, size: int, lamports: int, needed: int) -> dict | None:
    """How the Anchor IDL account grows to `needed` bytes, or None when it is large enough.

    IdlResize takes rent(new size) - lamports from its authority and panics when the account holds more, as one
    paid at an older, higher rent does: the account then grows to the size its lamports pay for. The proposer
    prefunds the account to the rent of the first step, so that step takes nothing; later steps, each at most
    ANCHOR_IDL_RESIZE_LIMIT bytes, take the rest from the authority."""
    if needed <= size:
        return None
    target = needed
    if rpc.rent(target) < lamports:
        per_byte = rpc.rent(1) - rpc.rent(0)
        target = max(needed, -(-(lamports - rpc.rent(0)) // per_byte))
        while rpc.rent(target) < lamports:
            target += 1
    limit = ANCHOR_IDL_RESIZE_LIMIT
    steps = [min(size + i * limit, target) for i in range(1, -(-(target - size) // limit) + 1)]
    first = rpc.rent(steps[0])
    if first < lamports:
        raise Failure(f"the Anchor IDL account holds {sol(lamports)} SOL, more than the rent of {steps[0]} bytes, "
                      f"the most one IdlResize grows it to: IdlResize cannot grow it")
    return {"from": size, "to": target, "steps": steps, "account_rent": first - lamports,
            "authority_rent": rpc.rent(target) - first}


def rent_topup(balance: int, need: int, rent_exempt: int) -> int:
    """What a system account holding `balance` must receive to pay `need`, so that it is empty or rent
    exempt both after the transfer and after paying (the runtime refuses a rent-paying system account)."""
    after = balance - need
    if after == 0 or after >= rent_exempt:
        return 0
    if after < 0 and need >= rent_exempt:
        return -after
    return need + rent_exempt - balance


def verified_build_ix(onchain: dict, settings: dict, repository: str) -> Ix:
    vb = onchain.get("verified_build") or {}
    if not vb.get("uploader_is_system"):
        raise Failure(f"--verified-build: the upgrade authority {onchain['signer']} cannot pay the record's rent; "
                      "only a native treasury (a system account) can")
    return ix_otter_verify(onchain["program"], onchain["signer"], vb.get("exists", False),
                           settings["solana-verify-version"], f"https://github.com/{repository}",
                           settings["commit"], pinned_build_argv(settings)[2:], onchain["last_deploy_slot"])


def verified_build_funding(rpc: Rpc, onchain: dict, record: Ix) -> int:
    """The lamports a multisig signer needs to pay the record's rent. A native treasury holds SOL; the
    multisig signer holds none, and the multisig cannot move any into it, so the proposer prefunds it."""
    size = len(record.data) + 65  # the record: discriminator, program, signer, the params, bump
    existing = rpc.account(record.accounts[0].pubkey)
    need = max(0, rpc.rent(size) - (existing["lamports"] if existing else 0))
    return rent_topup(rpc.balance(onchain["signer"]), need, rpc.rent(0)) if need else 0


# Anchor's legacy IDL handlers (absent from Anchor 1.0 and no-idl builds) run by the deployed program and by the build
ANCHOR_IDL_HANDLERS_BEFORE = ("IdlCreateBuffer", "IdlWrite", "IdlSetAuthority", "IdlCloseAccount")
ANCHOR_IDL_HANDLERS_AFTER = ("IdlSetBuffer", "IdlResizeAccount", "IdlCloseAccount")
# what Anchor 0.27 to 0.31 return when the handler itself runs on the probe's accounts below
ANCHOR_ACCOUNT_NOT_INITIALIZED = 3012
ANCHOR_CONSTRAINT_ZERO = 2013
LOCAL_VALIDATOR_START_SECONDS = 90
# solana-test-validator keeps the genesis rent; measured once started, the validator restarted if it differs
LOCAL_RENT_PER_BYTE = 6960
LOCAL_POLL_SECONDS = 0.2  # a local validator confirms within a slot or two
FAUCET_REQUEST = 500 * LAMPORTS_PER_SOL


def anchor_idl_probes(program: str, idl_account: str) -> dict[str, tuple[Ix, int]]:
    """Per handler, an instruction that makes the handler fail with a known error: on an absent account, or
    for IdlCreateBuffer on the program's existing IDL account (an absent one only crashes it). A program
    without the handler fails otherwise."""
    absent, authority = b58encode(os.urandom(32)), b58encode(os.urandom(32))
    resize = Ix(program, (rw(absent), signer(authority, True), ro(SYSTEM_PROGRAM)),
                ANCHOR_IDL_IX_TAG + bytes([ANCHOR_IDL_RESIZE]) + struct.pack("<Q", 1))
    return {
        "IdlCreateBuffer": (ix_anchor_idl_create_buffer(program, idl_account, authority), ANCHOR_CONSTRAINT_ZERO),
        "IdlWrite": (ix_anchor_idl_write(program, absent, authority, b"\0"), ANCHOR_ACCOUNT_NOT_INITIALIZED),
        "IdlSetAuthority": (ix_anchor_idl_set_authority(program, absent, authority, authority),
                            ANCHOR_ACCOUNT_NOT_INITIALIZED),
        "IdlCloseAccount": (ix_anchor_idl_close_buffer(program, absent, authority, authority),
                            ANCHOR_ACCOUNT_NOT_INITIALIZED),
        "IdlSetBuffer": (ix_anchor_idl_set_buffer(program, absent, authority), ANCHOR_ACCOUNT_NOT_INITIALIZED),
        "IdlResizeAccount": (resize, ANCHOR_ACCOUNT_NOT_INITIALIZED),
    }


def anchor_idl_probe_errors(rpc: Rpc, program: str, idl_account: str, payer: str,
                            handlers: tuple[str, ...]) -> dict[str, object]:
    """Per handler, the error its probe simulates to. `payer` pays the simulated fee, so it must hold more
    than its rent-exempt minimum; nothing is signed or sent."""
    probes = anchor_idl_probes(program, idl_account)
    errors = {}
    for name in handlers:
        message, signers = compile_message(payer, [probes[name][0]], SYSTEM_PROGRAM)
        tx = _compact_u16(len(signers)) + bytes(64 * len(signers)) + message
        result = rpc.call("simulateTransaction", [base64.b64encode(tx).decode(), {
            "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True, "commitment": "confirmed"}])
        errors[name] = result["value"]["err"]
    return errors


def undispatched_anchor_idl_handlers(rpc: Rpc, program: str, idl_account: str, payer: str,
                                     handlers: tuple[str, ...]) -> list[str]:
    """The handlers a simulation shows the program does not run."""
    probes = anchor_idl_probes(program, idl_account)
    missing = []
    for name, err in anchor_idl_probe_errors(rpc, program, idl_account, payer, handlers).items():
        expected = probes[name][1]
        if err != {"InstructionError": [0, {"Custom": expected}]}:
            log(f"{name} simulated on {program}: {json.dumps(err)}, expected custom error {expected}")
            missing.append(name)
    return missing


class LocalValidator:
    """solana-test-validator from `image` on a free local port, with `programs` (address: code) at their
    addresses, as Anchor programs only run at their declared id, and `accounts` (address: account) loaded."""

    def __init__(self, image: str, programs: dict[str, bytes], accounts: dict[str, dict]):
        self.image, self.programs, self.accounts = image, programs, accounts
        self.name = f"pb-probe-{os.getpid()}-{os.urandom(4).hex()}"

    def __enter__(self) -> Rpc:
        self.dir = Path(tempfile.mkdtemp(prefix="pb-probe-"))
        os.chmod(self.dir, 0o755)
        argv = ["docker", "run", "-d", "--name", self.name, "--security-opt", "seccomp=unconfined",  # io_uring
                "-p", "127.0.0.1::8899", "-v", f"{self.dir}:/work:ro", "--entrypoint", "solana-test-validator",
                self.image, "--ledger", "/tmp/ledger", "--reset", "--quiet"]
        for i, (address, code) in enumerate(self.programs.items()):
            (self.dir / f"p{i}.so").write_bytes(code)
            argv += ["--bpf-program", address, f"/work/p{i}.so"]
        for i, (address, account) in enumerate(self.accounts.items()):
            write_json(str(self.dir / f"a{i}.json"), {"pubkey": address, "account": {
                "lamports": account["lamports"], "data": [base64.b64encode(account["data"]).decode(), "base64"],
                "owner": account["owner"], "executable": account["executable"], "rentEpoch": 0,
                "space": len(account["data"])}})
            argv += ["--account", address, f"/work/a{i}.json"]
        for f in self.dir.iterdir():
            os.chmod(f, 0o644)
        log("$ " + shlex.join(argv))
        try:
            subprocess.run(argv, check=True, capture_output=True, text=True)
            port = subprocess.run(["docker", "port", self.name, "8899/tcp"], check=True, capture_output=True,
                                  text=True).stdout.split()[0]
            rpc = Rpc(f"http://{port}", job_slot=False)
            deadline = time.monotonic() + LOCAL_VALIDATOR_START_SECONDS
            while time.monotonic() < deadline:
                try:
                    if rpc.call("getHealth", attempts=1) == "ok":
                        return rpc
                except Failure:
                    pass
                time.sleep(1)
        except subprocess.CalledProcessError as e:
            self.__exit__()
            raise Failure(f"cannot start a local validator from {self.image}: {e.stderr.strip()}") from None
        logs = subprocess.run(["docker", "logs", "--tail", "20", self.name], capture_output=True, text=True,
                              check=False)
        self.__exit__()
        raise Failure(f"the local validator from {self.image} did not start in {LOCAL_VALIDATOR_START_SECONDS} s:\n"
                      + (logs.stdout + logs.stderr).strip())

    def __exit__(self, *exc):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, check=False)
        shutil.rmtree(self.dir, ignore_errors=True)


def funded_payer(local: Rpc, lamports: int = LAMPORTS_PER_SOL) -> Keypair:
    """A key the local validator's faucet funds with `lamports`, in requests of at most FAUCET_REQUEST."""
    payer = Keypair.generate()
    for amount in [FAUCET_REQUEST] * (lamports // FAUCET_REQUEST) + [lamports % FAUCET_REQUEST]:
        if not amount:
            continue
        sig = local.call("requestAirdrop", [payer.pubkey, amount])
        for _ in range(300):
            status = local.call("getSignatureStatuses", [[sig]])["value"][0]
            if status and status.get("confirmationStatus") in ("confirmed", "finalized"):
                local.saw_slot(status["slot"])
                break
            time.sleep(LOCAL_POLL_SECONDS)
        else:
            raise Failure("the local validator did not confirm the airdrop to its fee payer")
    return payer


def local_probe_errors(image: str, program: str, code: bytes, idl_address: str, idl_account: dict | None,
                       handlers: tuple[str, ...]) -> dict[str, object]:
    """anchor_idl_probe_errors for `code` at `program` on a local validator."""
    with LocalValidator(image, {program: code}, {idl_address: idl_account} if idl_account else {}) as local:
        return anchor_idl_probe_errors(local, program, idl_address, funded_payer(local).pubkey, handlers)


def missing_handlers(errors: dict[str, object], program: str, idl_address: str) -> list[str]:
    probes = anchor_idl_probes(program, idl_address)
    return [name for name, err in errors.items() if err != {"InstructionError": [0, {"Custom": probes[name][1]}]}]


def rehearse_anchor_idl(rpc: Rpc, onchain: dict, idl: dict, built: bytes, packed: bytes, image: str,
                        refund_to: str, abort: bool) -> str:
    """Runs the IDL proposal (or, with `abort`, idl-abort) against the build on a local validator, as the run
    will: the IDL buffers written by the write job's code, handed over and prefunded by the handoff's, then the
    exact instructions of the manifest, in its transactions.

    Two substitutions: the IDL account is mainnet's, with its authority replaced by a local key K, which signs
    the manifest's instructions directly where the governance would sign them through CPI; and the local
    validator charges its own rent (solana-test-validator keeps the genesis rent), so the IDL account and K
    start with mainnet's lamports (the IDL account's, the authority's) scaled by the ratio of the two rents.
    Rent is linear in the size, so the resize the plan computed from mainnet holds there unchanged, which is
    checked first."""
    program, address = onchain["program"], idl["address"]
    mainnet_idl = rpc.account(address)
    if mainnet_idl is None or mainnet_idl["owner"] != program:
        raise Failure(f"the Anchor IDL account {address} is gone")
    mainnet_rate = rpc.rent(1) - rpc.rent(0)
    authority_balance = rpc.balance(idl["authority"])
    k = Keypair.generate()
    data = bytearray(mainnet_idl["data"])
    data[8:40] = pubkey_bytes(k.pubkey)
    local_rate = LOCAL_RENT_PER_BYTE
    for _ in range(2):
        if local_rate < mainnet_rate:
            raise Failure(f"the local validator's rent ({local_rate} lamports per byte) is below mainnet's "
                          f"({mainnet_rate}): its accounts cannot be scaled to it")
        lamports = -(-mainnet_idl["lamports"] * local_rate // mainnet_rate)
        accounts = {address: {**mainnet_idl, "data": bytes(data), "lamports": lamports}}
        if authority_balance:
            accounts[k.pubkey] = {"lamports": -(-authority_balance * local_rate // mainnet_rate), "data": b"",
                                  "owner": SYSTEM_PROGRAM, "executable": False}
        with LocalValidator(image, {program: built}, accounts) as local:
            if local.rent(1) - local.rent(0) != local_rate:
                local_rate = local.rent(1) - local.rent(0)
                continue
            rehearse_on(local, program, idl, packed, k, lamports, refund_to or b58encode(os.urandom(32)), abort)
        return (f"{'idl-abort' if abort else 'IDL proposal'} executed on a local validator ({image}): signed by a "
                "local authority instead of the governance, at the local rent")
    raise Failure(f"the local validator's rent is still not {local_rate} lamports per byte on a second start")


def rehearse_on(local: Rpc, program: str, idl: dict, packed: bytes, k: Keypair, lamports: int, refund: str,
                abort: bool):
    """rehearse_anchor_idl on a started local validator, whose IDL account holds `lamports` for K."""
    address = idl["address"]
    entry = parse_anchor_idl(local.account(address), address)
    needed = ANCHOR_IDL_HEADER + len(packed)
    resize = anchor_idl_resize(local, entry["size"], lamports, needed)

    def shape(r: dict | None) -> dict | None:
        return r and {key: r[key] for key in ("from", "to", "steps")}

    if shape(resize) != shape(idl.get("resize")):
        raise Failure(f"the IDL account's resize differs on a local validator: {resize}, the plan's is "
                      f"{idl.get('resize')}")
    # what the write job's and the handoff's code pay here, and fees
    cost = local.rent(needed) + LAMPORTS_PER_SOL
    if resize:
        cost += local.rent(ANCHOR_IDL_HEADER) + resize["account_rent"] + resize["authority_rent"] + local.rent(0)
    payer = funded_payer(local, cost)
    if not abort:
        missing = missing_handlers(anchor_idl_probe_errors(local, program, address, payer.pubkey,
                                                           ANCHOR_IDL_HANDLERS_AFTER), program, address)
        if missing:
            raise Failure(f"idl-account = anchor: the build does not run Anchor's IDL instructions {missing} "
                          f"(simulated on a local validator), which the IDL proposal and its abort run after the "
                          "upgrade (Anchor 1.0 removed them; a no-idl build has none)")
    local_plan = {"program": program, "idl": {**idl, "authority": k.pubkey, "resize": resize}}
    buffer, empty = write_anchor_idl_buffers(local, payer, Keypair.generate(), program, packed, resize, 0,
                                             poll=LOCAL_POLL_SECONDS)
    send_and_confirm(local, payer, anchor_idl_handoff(local, payer.pubkey, local_plan, buffer),
                     label="hand the IDL buffers to K", poll=LOCAL_POLL_SECONDS)
    before = local.account(address)
    held = sum(local.account(b)["lamports"] for b in (buffer, empty) if b)
    refund_before = local.balance(refund)
    proposal, aborting = anchor_idl_transactions(local_plan, buffer, refund)
    what = "idl-abort" if abort else "the IDL proposal"
    for i, group in enumerate(aborting if abort else proposal, 1):
        send_and_confirm(local, payer, group, (k,), label=f"{what} transaction {i}, signed by K",
                         poll=LOCAL_POLL_SECONDS)
    after = local.account(address)
    problems = []
    if any(local.account(b) is not None for b in (buffer, empty) if b):
        problems.append("an IDL buffer is still open")
    if local.balance(refund) - refund_before != held:
        problems.append(f"refund-to received {local.balance(refund) - refund_before}, the buffers held {held}")
    if abort and (after["data"], after["lamports"]) != (before["data"], before["lamports"]):
        problems.append("the IDL account changed")
    if not abort:
        now = parse_anchor_idl(after, address)
        if now["data"] != packed or now["authority"] != k.pubkey:
            problems.append(f"the IDL account holds {now['data_length']} bytes for {now['authority']}, not the "
                            "build's IDL for K")
    if problems:
        raise Failure(f"idl-account = anchor: {what} executed on a local validator, but {'; '.join(problems)}")
    log(f"{what}: executed on a local validator")


def check_anchor_idl(rpc: Rpc, onchain: dict, idl: dict, built: bytes, packed: bytes, payers: list[str],
                     image: str, refund_to: str) -> dict:
    """The deployed program must run the write job's and the cleanup's IDL instructions: simulated on chain
    when an account can pay the simulation's fee, else on a local validator loaded with its code. The build,
    deployed by the time the IDL proposal executes, must run the proposal and its abort: probed, then both
    executed on local validators loaded with it, as it is not on chain yet."""
    if not image:
        raise Failure("idl-account = anchor: --probe-image is required, to run the build's IDL proposal on a local "
                      "validator")
    program, idl_address = onchain["program"], onchain["anchor_idl"]["address"]
    # the fee must leave the payer rent exempt, or the simulation fails before the program runs
    least = rpc.rent(0) + FEE_MARGIN_LAMPORTS // 100
    payer = next((p for p in payers if p and (a := rpc.account(p)) and a["owner"] == SYSTEM_PROGRAM
                  and not a["data"] and a["lamports"] >= least), None)
    if payer:
        how = f"simulated on chain, fee payer {payer}"
        missing = undispatched_anchor_idl_handlers(rpc, program, idl_address, payer, ANCHOR_IDL_HANDLERS_BEFORE)
    else:
        how = f"simulated on a local validator ({image})"
        deployed = rpc.account(onchain["programdata"])["data"][BPF_PROGRAMDATA_HEADER:]
        missing = missing_handlers(local_probe_errors(image, program, deployed, idl_address, rpc.account(idl_address),
                                                      ANCHOR_IDL_HANDLERS_BEFORE), program, idl_address)
    if missing:
        raise Failure(f"idl-account = anchor: the deployed program does not run Anchor's IDL instructions {missing} "
                      f"({how}), which write and close the IDL buffers")
    checks = {"deployed": how,
              "proposal": rehearse_anchor_idl(rpc, onchain, idl, built, packed, image, refund_to, abort=False),
              "abort": rehearse_anchor_idl(rpc, onchain, idl, built, packed, image, refund_to, abort=True)}
    log(f"Anchor IDL checks: {json.dumps(checks)}")
    return checks


def anchor_idl_plan(rpc: Rpc, onchain: dict, raw: bytes, packed: bytes) -> tuple[dict, dict]:
    """The IDL entry of the plan and its costs, for the program's Anchor IDL account."""
    anchor = onchain["anchor_idl"]
    idl = {"account": "anchor", "bytes": len(raw), "packed_bytes": len(packed),
           "sha256": hashlib.sha256(raw).hexdigest(), "canonical_json_sha256": canonical_json(raw),
           "address": anchor["address"], "authority": onchain["idl_authority"], "mode": "update"}
    if idl["canonical_json_sha256"] == anchor["canonical_json_sha256"]:
        idl["mode"] = "unchanged"
        return idl, {}
    costs = {"idl_buffer_rent": rpc.rent(ANCHOR_IDL_HEADER + len(packed))}
    idl["resize"] = anchor_idl_resize(rpc, anchor["size"], anchor["lamports"], ANCHOR_IDL_HEADER + len(packed))
    if idl["resize"]:
        costs["idl_empty_buffer_rent"] = rpc.rent(ANCHOR_IDL_HEADER)
        extra = idl["resize"]["account_rent"] + idl["resize"]["authority_rent"]
        if extra:
            costs["idl_account_extra_rent"] = extra
        reserve = max(0, rpc.rent(0) - rpc.balance(idl["authority"])) if idl["resize"]["authority_rent"] else 0
        if reserve:
            # the authority pays the later steps and must stay rent exempt: what it keeps after them
            costs["idl_authority_rent_reserve"] = reserve
    return idl, costs


def cmd_plan(args):
    """Funding needed by the write job, from the built artifacts and the chain."""
    onchain = read_json(args.onchain)
    settings = read_json(args.settings) if args.settings else {}
    # what the write job's proposal refuses, refused here first, so that a dry run fails rather than a funded write
    close_anchor_idl_ix(onchain, settings)
    if onchain.get("multisig") and args.executor:
        check_executor(onchain, args.executor)
    record = None
    if args.verified_build:
        if not args.settings:
            raise Failure("--verified-build needs --settings and --repository to build the record")
        record = verified_build_ix(onchain, settings, args.repository)
    rpc = Rpc(args.rpc)
    code = Path(args.so).read_bytes()
    built_hash = executable_hash(code)
    costs = {"program_buffer_rent": rpc.rent(BPF_BUFFER_HEADER + len(code))}
    priority = args.compute_unit_price * COMPUTE_UNIT_LIMIT // 1_000_000
    per_tx = LAMPORTS_PER_SIGNATURE + priority
    txs = -(-len(code) // BPF_WRITE_CHUNK) + 2
    extend = extension_plan(rpc, onchain, len(code), onchain.get("extend_program_checked", False))
    if extend:
        costs["program_extend_rent"] = extend["rent"]
        txs += 1
    idl = None
    if args.idl and Path(args.idl).is_file() and onchain.get("idl_account") == "anchor":
        raw = Path(args.idl).read_bytes()
        packed = pack_idl(raw)
        idl, idl_costs = anchor_idl_plan(rpc, onchain, raw, packed)
        costs.update(idl_costs)
        if idl["mode"] != "unchanged":
            idl["handler_check"] = check_anchor_idl(rpc, onchain, idl, code, packed, [
                onchain["idl_authority"], args.refund_to, args.proposer], args.probe_image, args.refund_to)
            txs += 1 + -(-len(packed) // ANCHOR_IDL_WRITE_CHUNK)
    elif args.idl and Path(args.idl).is_file():
        if onchain.get("multisig"):
            raise Failure("a multisig upgrade authority cannot sign the Program Metadata IDL's proposal, whose data "
                          "transaction holds several instructions: set idl-account = anchor, or idl = none")
        if onchain["idl"].get("blocked"):
            raise Failure(onchain["idl"]["blocked"])
        raw = Path(args.idl).read_bytes()
        packed = pack_idl(raw)
        idl = {"bytes": len(raw), "packed_bytes": len(packed), "sha256": hashlib.sha256(raw).hexdigest(),
               "canonical_json_sha256": canonical_json(raw), "metadata": onchain["idl"]["address"],
               "mode": "update" if onchain["idl"]["exists"] else "create"}
        if onchain["idl"]["exists"] and idl["canonical_json_sha256"] == onchain["idl"]["canonical_json_sha256"]:
            idl["mode"] = "unchanged"
        elif onchain["idl"]["exists"] and not onchain["idl"].get("mutable", True):
            raise Failure(f"the IDL at {onchain['idl']['address']} is immutable and differs from this build's; "
                          "it cannot be updated")
        if idl["mode"] != "unchanged":
            costs["idl_buffer_rent"] = rpc.rent(PM_HEADER + len(packed))
            held = onchain["idl"].get("lamports", 0) if idl["mode"] == "update" else rpc.balance(idl["metadata"])
            rent = max(0, rpc.rent(PM_HEADER + len(packed)) - held)
            if rent:
                costs["idl_metadata_rent" if idl["mode"] == "create" else "idl_metadata_extra_rent"] = rent
            txs += 3 + -(-len(packed) // PM_WRITE_CHUNK)
    if onchain.get("multisig") and record:
        funding = verified_build_funding(rpc, onchain, record)
        if funding:
            costs["verified_build_record_rent"] = funding
    txs += 1  # handoff
    costs["fees_estimate"] = txs * per_tx + FEE_MARGIN_LAMPORTS
    cli_messages = 1 + -(-len(code) // CLI_CHECK_WRITE_CHUNK)
    cli_check = costs["program_buffer_rent"] + cli_messages * (
        LAMPORTS_PER_SIGNATURE + args.compute_unit_price * CLI_CHECK_CU_LIMIT // 1_000_000)
    if cli_check > sum(costs.values()):
        # held, not spent: the sweep returns it
        costs["solana_cli_balance_check"] = cli_check - sum(costs.values())
    required = sum(costs.values())
    refundable = (costs["program_buffer_rent"] + costs.get("idl_buffer_rent", 0)
                  + costs.get("idl_empty_buffer_rent", 0) + costs.get("solana_cli_balance_check", 0))
    plan = {
        "program": onchain["program"],
        "built_hash": built_hash,
        "deployed_hash": onchain["hash"],
        "so_bytes": len(code),
        "capacity": onchain["capacity"],
        "costs": costs,
        "required_lamports": required,
        "refundable_lamports": refundable,
        "spent_lamports": required - refundable,
        "compute_unit_price": args.compute_unit_price,
        "extend": extend,
        "idl": idl,
        "proposer": args.proposer,
        "refund_to": args.refund_to,
    }
    if args.proposer:
        plan["proposer_balance"] = rpc.balance(args.proposer)
    write_json(args.out, plan)
    log(json.dumps(plan, indent=2))
    github_output(required_sol=sol(required), built_hash=built_hash,
                  upgrade_needed=str(built_hash != onchain["hash"]).lower())




def cmd_check_funds(args):
    rpc = Rpc(args.rpc)
    plan = read_json(args.plan)
    balance = rpc.balance(args.proposer)
    need = plan["required_lamports"]
    log(f"proposer {args.proposer}: balance {sol(balance)} SOL, needs {sol(need)} SOL")
    if balance < need:
        raise Failure(f"the proposer {args.proposer} holds {sol(balance)} SOL, the run needs {sol(need)} SOL. "
                      "This run now returns what the proposer holds to refund-to; fund the full amount "
                      "and start a new run")


def cmd_verify_buffer(args):
    rpc = Rpc(args.rpc)
    expected = executable_hash(Path(args.so).read_bytes())
    buffer = read_bpf_buffer(rpc, args.buffer)
    if buffer is None:
        raise Failure(f"buffer {args.buffer} does not exist")
    if buffer["hash"] != expected:
        raise Failure(f"buffer {args.buffer} hashes to {buffer['hash']}, the build to {expected}")
    if buffer["authority"] != args.authority:
        raise Failure(f"buffer {args.buffer} authority is {buffer['authority']}, expected {args.authority}")
    log(f"buffer {args.buffer}: hash {buffer['hash']} matches the build, authority {buffer['authority']}")


def write_anchor_idl_buffer(args, plan: dict):
    """An Anchor IDL buffer holding the packed IDL, plus, when the IDL account must grow, an empty one: IdlResize
    grows only an IDL account whose data_len is 0, so the proposal first sets the empty buffer on it."""
    rpc = Rpc(args.rpc)
    payer = Keypair.load(args.keypair)
    raw = Path(args.idl).read_bytes()
    if hashlib.sha256(raw).hexdigest() != plan["idl"]["sha256"]:
        raise Failure(f"{args.idl} is not the IDL of the plan")
    buffer = Keypair.generate()
    buffer.save(args.buffer_keypair)
    write_anchor_idl_buffers(rpc, payer, buffer, plan["program"], pack_idl(raw), plan["idl"].get("resize"),
                             args.compute_unit_price)
    Path(args.out).write_text(buffer.pubkey + "\n")
    github_output(idl_buffer=buffer.pubkey)


def write_anchor_idl_buffers(rpc: Rpc, payer: Keypair, buffer: Keypair, program: str, packed: bytes,
                             resize: dict | None, cu_price: int, poll: float = 1.5) -> tuple[str, str | None]:
    """The IDL buffer and, with a resize, the empty one, both held by the payer. Returns their addresses."""
    size = ANCHOR_IDL_HEADER + len(packed)
    rent = rpc.rent(size)
    log(f"Anchor IDL buffer {buffer.pubkey}: {len(packed)} bytes packed, rent {sol(rent)} SOL")
    ixs = [ix_create_account(payer.pubkey, buffer.pubkey, rent, size, program),
           ix_anchor_idl_create_buffer(program, buffer.pubkey, payer.pubkey)]
    empty = anchor_idl_empty_buffer(buffer.pubkey, program) if resize else None
    if empty:
        ixs += [ix_create_account_with_seed(payer.pubkey, buffer.pubkey, ANCHOR_IDL_EMPTY_SEED,
                                            rpc.rent(ANCHOR_IDL_HEADER), ANCHOR_IDL_HEADER, program),
                ix_anchor_idl_create_buffer(program, empty, payer.pubkey)]
    # sent again only when the account reads absent: a repeat would fail on the existing account
    for _ in range(ANCHOR_IDL_SEND_ATTEMPTS):
        if rpc.account(buffer.pubkey) is not None:
            break
        try:
            send_and_confirm(rpc, payer, ixs, (buffer,), cu_price, "create Anchor IDL buffer", resend=False,
                             poll=poll)
            break
        except ExpiredUnconfirmed as e:
            log(f"{e}; reading the buffer to decide")
    else:
        if rpc.account(buffer.pubkey) is None:
            raise Failure(f"Anchor IDL buffer {buffer.pubkey}: not created after {ANCHOR_IDL_SEND_ATTEMPTS} attempts")
    # IdlWrite appends, so the data_len on chain decides whether a chunk that expired unconfirmed is sent again
    sends: dict[int, int] = {}
    offset = None
    while True:
        if offset is None:
            entry = parse_anchor_idl(rpc.account(buffer.pubkey), buffer.pubkey)
            offset = entry["data_length"]
            if entry["data"] != packed[:offset]:
                raise Failure(f"Anchor IDL buffer {buffer.pubkey} holds {offset} bytes that are not the built IDL's")
        if offset == len(packed):
            break
        sends[offset] = sends.get(offset, 0) + 1
        if sends[offset] > ANCHOR_IDL_SEND_ATTEMPTS:
            raise Failure(f"Anchor IDL write at {offset}: not landed after {ANCHOR_IDL_SEND_ATTEMPTS} attempts")
        chunk = packed[offset:offset + ANCHOR_IDL_WRITE_CHUNK]
        try:
            send_and_confirm(rpc, payer, [ix_anchor_idl_write(program, buffer.pubkey, payer.pubkey, chunk)],
                             (), cu_price, f"Anchor IDL write at {offset}", resend=False, poll=poll)
            offset += len(chunk)
        except ExpiredUnconfirmed as e:
            log(f"{e}; reading the buffer to decide")
            offset = None
    check_anchor_idl_buffer(rpc, program, buffer.pubkey, packed, payer.pubkey)
    if empty:
        check_anchor_idl_buffer(rpc, program, empty, b"", payer.pubkey)
    return buffer.pubkey, empty


def check_anchor_idl_buffer(rpc: Rpc, program: str, address: str, packed: bytes, authority: str):
    account = rpc.account(address)
    if account is None or account["owner"] != program:
        raise Failure(f"Anchor IDL buffer {address} is missing or not owned by {program}")
    entry = parse_anchor_idl(account, address)
    if entry["data"] != packed:
        raise Failure(f"Anchor IDL buffer {address} content differs from the built IDL")
    if entry["authority"] != authority:
        raise Failure(f"Anchor IDL buffer {address} authority is {entry['authority']}, expected {authority}")
    log(f"Anchor IDL buffer {address}: {len(packed)} bytes match, authority {authority}")


def cmd_write_idl_buffer(args):
    plan = read_json(args.plan) if args.plan else {}
    if (plan.get("idl") or {}).get("account") == "anchor":
        write_anchor_idl_buffer(args, plan)
        return
    rpc = Rpc(args.rpc)
    payer = Keypair.load(args.keypair)
    packed = pack_idl(Path(args.idl).read_bytes())
    buffer = Keypair.generate()
    buffer.save(args.buffer_keypair)
    size = PM_HEADER + len(packed)
    rent = rpc.rent(size)
    log(f"IDL buffer {buffer.pubkey}: {len(packed)} bytes packed, rent {sol(rent)} SOL")
    send_and_confirm(rpc, payer, [
        ix_create_account(payer.pubkey, buffer.pubkey, rent, size, PROGRAM_METADATA),
        ix_pm_allocate(buffer.pubkey, buffer.pubkey),
        ix_pm_set_authority(buffer.pubkey, buffer.pubkey, payer.pubkey),
    ], (buffer,), args.compute_unit_price, "create IDL buffer")
    for offset in range(0, len(packed), PM_WRITE_CHUNK):
        send_and_confirm(rpc, payer, [ix_pm_write(buffer.pubkey, payer.pubkey, offset,
                                                  packed[offset:offset + PM_WRITE_CHUNK])],
                         (), args.compute_unit_price, f"IDL write at {offset}")
    check_idl_buffer(rpc, buffer.pubkey, packed, payer.pubkey)
    Path(args.out).write_text(buffer.pubkey + "\n")
    github_output(idl_buffer=buffer.pubkey)


def check_upgrade_authority(rpc: Rpc, program: str, authority: str) -> dict:
    """The program as it reads now, refused unless its upgrade authority is still the reviewed one."""
    current = read_program(rpc, program)
    if current["authority"] != authority:
        raise Failure(f"the upgrade authority of {program} is now {current['authority']}, the run proposes for "
                      f"{authority}: the buffer would go to a key that cannot upgrade; start a new run")
    return current


def cmd_extend(args):
    """Proposer mode: grows the program data with the permissionless ExtendProgram, before the vote. Before each
    send it checks that the upgrade authority is still the reviewed one, and sends nothing otherwise; the rent
    goes into the program data. ExtendProgram grows the account each time it runs, so it is sent again only
    when the program data, read past the expiry, still lacks room.

    The check is not a guarantee at execution: the permissionless instruction cannot bind the authority, and
    one that moves between the check and the extension landing leaves that rent spent on a program the run no
    longer proposes for."""
    rpc = Rpc(args.rpc)
    payer = Keypair.load(args.keypair)
    plan = read_json(args.plan)
    authority = read_json(args.onchain)["signer"]
    if not plan.get("extend") or plan["extend"]["mode"] != "proposer":
        log("the program data needs no extension by the proposer")
        return
    before = check_upgrade_authority(rpc, plan["program"], authority)
    signature, extended = None, None
    for _ in range(NO_RESEND_ATTEMPTS):
        current = check_upgrade_authority(rpc, plan["program"], authority)
        extend = extension_plan(rpc, current, plan["so_bytes"], checked=False)
        if extend is None:
            break
        extended = extended or extend
        ix = ix_bpf_extend(plan["program"], extend["bytes"], payer.pubkey)
        try:
            signature = send_and_confirm(rpc, payer, [ix], (), args.compute_unit_price,
                                         f"extend the program data by {extend['bytes']} bytes", resend=False)
            break
        except ExpiredUnconfirmed as e:
            log(f"{e}; reading the program data to decide")
    after = read_program(rpc, plan["program"])
    if after["capacity"] < plan["so_bytes"] or after["hash"] != before["hash"]:
        raise Failure(f"after the extension the program reads {after}")
    if extended is None:
        log(f"program data already holds {after['capacity']} bytes")
        return
    summary(f"Extended the program data of `{plan['program']}` by {after['capacity'] - before['capacity']} bytes "
            f"to {after['capacity']} ({signature or 'confirmed by the account'}); {sol(extended['rent'])} SOL of "
            "rent stays with the program.")


def check_idl_buffer(rpc: Rpc, address: str, packed: bytes, authority: str):
    entry = read_pm_account(rpc, address)
    if entry is None or entry["discriminator"] != PM_DISC_BUFFER:
        raise Failure(f"IDL buffer {address} is missing or not a Program Metadata buffer")
    if entry["data"] != packed:
        raise Failure(f"IDL buffer {address} content differs from the built IDL")
    if entry["authority"] != authority:
        raise Failure(f"IDL buffer {address} authority is {entry['authority']}, expected {authority}")
    log(f"IDL buffer {address}: content matches, authority {authority}")


def simulate_upgrade(rpc: Rpc, plan: dict, program: dict, buffer: str, holder: str, authority: str) -> str:
    """Upgrade from the buffer, simulated in one transaction with the handoff's SetAuthority, so that a build the
    loader refuses fails here, before anything moves, instead of at execution after the vote."""
    extend = plan.get("extend")
    if extend and extend["mode"] == "proposal":
        return ("not simulated: the proposal extends the program data first, and a program extended in a slot "
                "cannot be upgraded in it")
    ixs = [ix_bpf_set_buffer_authority(buffer, holder, authority),
           ix_bpf_upgrade(plan["program"], buffer, plan.get("refund_to") or holder, authority)]
    message, signers = compile_message(holder, ixs, SYSTEM_PROGRAM)
    tx = _compact_u16(len(signers)) + bytes(64 * len(signers)) + message
    # the loader refuses an upgrade in the slot of the program data's last change (a proposer extension)
    rpc.saw_slot(program["last_deploy_slot"] + 1)
    value = rpc.call("simulateTransaction", [base64.b64encode(tx).decode(), {
        "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True, "commitment": "confirmed"}])["value"]
    if value["err"] is not None:
        logs = "\n  ".join((value.get("logs") or [])[-12:])
        raise Failure(f"the upgrade of {plan['program']} from buffer {buffer}, simulated as {authority}, fails with "
                      f"{json.dumps(value['err'])}: the loader would refuse it at execution. Nothing was handed "
                      f"off.\n  {logs}")
    return f"simulated as `{authority}` with the buffer handed to it: the loader accepts it"


def check_pm_idl_unchanged(rpc: Rpc, plan: dict, onchain: dict, restart: str = "start a new run"):
    """The Program Metadata IDL as the plan sized the proposal's IDL transactions from it."""
    idl = plan["idl"]
    entry = read_pm_account(rpc, idl["metadata"], prefunded_ok=True)
    blocked = pm_idl_blocked(idl["metadata"], plan["program"], entry)
    if blocked:
        raise Failure(blocked)
    now = None if entry is None else {"size": entry["size"], "mutable": entry["mutable"]}
    was = None if idl["mode"] == "create" else {"size": onchain["idl"]["size"], "mutable": True}
    if now != was:
        raise Failure(f"the Program Metadata IDL {idl['metadata']} changed since the plan: it reads {now}, the "
                      f"proposal's IDL transactions are for {was}; {restart}")


def check_anchor_idl_size(rpc: Rpc, plan: dict, onchain: dict, restart: str):
    """The Anchor IDL account at the size the IDL proposal's resize was planned from."""
    idl = plan["idl"]
    account = rpc.account(idl["address"])
    if account is None or account["owner"] != plan["program"]:
        return  # the post-checks report it
    size = parse_anchor_idl(account, idl["address"])["size"]
    want = idl["resize"]["from"] if idl.get("resize") else onchain["anchor_idl"]["size"]
    if size != want:
        raise Failure(f"the Anchor IDL account {idl['address']} is {size} bytes, the IDL proposal was planned for "
                      f"{want}; {restart}")


def cmd_handoff(args):
    """One transaction: the buffers to the upgrade authority (an Anchor IDL buffer to the IDL authority), the
    rent the proposals' instructions need prefunded. A re-run after it landed only checks."""
    rpc = Rpc(args.rpc)
    payer = Keypair.load(args.keypair)
    plan = read_json(args.plan)
    onchain = read_json(args.onchain)
    authority = onchain["signer"]
    if payer.pubkey == authority:
        raise Failure(f"the proposer {payer.pubkey} is the upgrade authority: there is nothing to hand off")
    current = check_upgrade_authority(rpc, plan["program"], authority)
    idl = plan.get("idl")
    idl_changed = bool(args.idl_buffer and idl and idl["mode"] != "unchanged")
    anchor = idl_changed and idl.get("account") == "anchor"
    held = read_bpf_buffer(rpc, args.program_buffer)
    # the transaction is atomic: a buffer that reads handed over means all of it landed
    landed = bool(held and held["authority"] == authority and held["hash"] == plan["built_hash"])
    restart = ("close the buffers with the review artifact's aborts and start a new run" if landed
               else "start a new run")
    # what the proposal needs from the chain, checked on a re-run too
    extend = None
    if plan.get("extend") and plan["extend"]["mode"] == "proposal":
        extend = extension_plan(rpc, current, plan["so_bytes"], checked=True)
        if not extend or (extend["bytes"], extend["steps"]) != (plan["extend"]["bytes"], plan["extend"]["steps"]):
            raise Failure(f"the program data changed since the plan: it now needs extension {extend}, the plan and "
                          f"the proposal carry {plan['extend']}; {restart}")
    if idl_changed and not anchor:
        check_pm_idl_unchanged(rpc, plan, onchain, restart)
    if landed:
        log(f"buffer {args.program_buffer} already belongs to {authority}: the handoff landed before; checking only")
        if anchor:
            check_anchor_idl_size(rpc, plan, onchain, restart)
        if args.out:
            Path(args.out).write_text("not simulated in this attempt: the handoff had already landed, and an attempt "
                                      "simulates before it sends\n")
    else:
        ixs = [ix_bpf_set_buffer_authority(args.program_buffer, payer.pubkey, authority)]
        if extend and extend["rent"]:
            ixs.append(ix_transfer(payer.pubkey, current["programdata"], extend["rent"]))
        if anchor:
            ixs += anchor_idl_handoff(rpc, payer.pubkey, plan, args.idl_buffer)
        elif idl_changed:
            ixs.append(ix_pm_set_authority(args.idl_buffer, payer.pubkey, authority))
            prefund = max(0, rpc.rent(PM_HEADER + idl["packed_bytes"]) - rpc.balance(idl["metadata"]))
            if prefund:
                ixs.append(ix_transfer(payer.pubkey, idl["metadata"], prefund))
        if onchain.get("multisig") and args.verified_build:
            if not args.settings:
                raise Failure("--verified-build with a multisig needs --settings and --repository to size the record")
            record = verified_build_ix(onchain, read_json(args.settings), args.repository)
            funding = verified_build_funding(rpc, onchain, record)
            if funding:
                ixs.append(ix_transfer(payer.pubkey, authority, funding))
        simulated = simulate_upgrade(rpc, plan, current, args.program_buffer, payer.pubkey, authority)
        log(f"upgrade {simulated}")
        if args.out:
            Path(args.out).write_text(simulated + "\n")
        send_and_confirm(rpc, payer, ixs, (), args.compute_unit_price, "hand buffers to the upgrade authority")
    # an authority that moved while the transaction was in flight holds buffers it cannot use; only it can close them
    after = read_program(rpc, plan["program"])
    if after["authority"] != authority:
        raise Failure(f"the upgrade authority of {plan['program']} changed to {after['authority']} during the "
                      f"handoff: the buffer {args.program_buffer} is now held by {authority}, which can no longer "
                      f"upgrade; close it through {authority} (the abort) and restart the proposal with a new run")
    if anchor:
        account = rpc.account(idl["address"])
        if account is None or account["owner"] != plan["program"]:
            aborts = ("the abort entries of multisig.json" if onchain.get("multisig") else "abort.yaml")
            raise Failure(f"the Anchor IDL account {idl['address']} is gone or no longer the program's after the "
                          f"handoff: the IDL proposal cannot execute. Close the buffers with the review artifact's "
                          f"aborts, the program buffer with {aborts} and the IDL buffers with idl-abort.yaml, and "
                          "restart the proposal with a new run")
        idl_now = parse_anchor_idl(account, idl["address"])
        if idl_now["authority"] != idl["authority"]:
            raise Failure(f"the authority of the Anchor IDL account {idl['address']} changed to {idl_now['authority']} "
                          f"during the handoff: the IDL buffer {args.idl_buffer} is now held by {idl['authority']}, "
                          f"which can no longer set it; close it through {idl['authority']} (idl-abort.yaml) and "
                          "restart the proposal with a new run")
    buffer = read_bpf_buffer(rpc, args.program_buffer)
    if buffer is None or buffer["authority"] != authority or buffer["hash"] != plan["built_hash"]:
        raise Failure(f"after the handoff buffer {args.program_buffer} reads {buffer}")
    if anchor:
        packed = pack_idl(Path(args.idl).read_bytes())
        check_anchor_idl_buffer(rpc, plan["program"], args.idl_buffer, packed, idl["authority"])
        if idl.get("resize"):
            check_anchor_idl_buffer(rpc, plan["program"], anchor_idl_empty_buffer(args.idl_buffer, plan["program"]),
                                    b"", idl["authority"])
    elif idl_changed:
        check_idl_buffer(rpc, args.idl_buffer, pack_idl(Path(args.idl).read_bytes()), authority)
    log(f"handed off to {authority}")


def anchor_idl_handoff(rpc: Rpc, payer: str, plan: dict, idl_buffer: str) -> list[Ix]:
    """The IDL buffers to the IDL authority, and the rent the IDL proposal's IdlResize needs, prefunded."""
    program, idl = plan["program"], plan["idl"]
    account = rpc.account(idl["address"])
    if account is None or account["owner"] != program:
        raise Failure(f"the Anchor IDL account {idl['address']} is gone since the plan; start a new run")
    current = parse_anchor_idl(account, idl["address"])
    resize = anchor_idl_resize(rpc, current["size"], current["lamports"], ANCHOR_IDL_HEADER + idl["packed_bytes"])
    if current["authority"] != idl["authority"] or resize != idl.get("resize"):
        raise Failure(f"the Anchor IDL account changed since the plan: authority {current['authority']}, it now needs "
                      f"resize {resize}, the plan and the proposal carry {idl.get('resize')}; start a new run")
    ixs = [ix_anchor_idl_set_authority(program, idl_buffer, payer, idl["authority"])]
    if resize:
        ixs.append(ix_anchor_idl_set_authority(program, anchor_idl_empty_buffer(idl_buffer, program), payer,
                                               idl["authority"]))
        if resize["account_rent"]:
            ixs.append(ix_transfer(payer, idl["address"], resize["account_rent"]))
        if resize["authority_rent"]:
            reserve = max(0, rpc.rent(0) - rpc.balance(idl["authority"]))
            ixs.append(ix_transfer(payer, idl["authority"], resize["authority_rent"] + reserve))
    return ixs


def cmd_load_key(args):
    """Writes the KEYPAIR environment variable (the secret) to --out, refusing a key other than --proposer."""
    try:
        key = Keypair(bytes(json.loads(os.environ.get("KEYPAIR") or "null") or []))
    except (json.JSONDecodeError, TypeError, ValueError) as e:
        raise Failure(f"PROGRAM_BUFFER_KEYPAIR is not a keypair JSON array: {type(e).__name__}") from None
    except Failure:
        raise Failure("PROGRAM_BUFFER_KEYPAIR is empty or not a keypair: set it on the environment, and pass "
                      "`secrets: inherit` from the caller") from None
    if key.pubkey != args.proposer:
        raise Failure(f"PROGRAM_BUFFER_KEYPAIR is {key.pubkey}, the caller names proposer {args.proposer}")
    key.save(args.out)
    log(f"proposer key {key.pubkey} loaded")


def find_buffers(rpc: Rpc, authority: str) -> list[dict]:
    """BPF loader and Program Metadata buffers whose authority is `authority`."""
    auth = pubkey_bytes(authority)
    bpf = rpc.program_accounts(BPF_LOADER_UPGRADEABLE, [
        {"memcmp": {"offset": 0, "bytes": b58encode(struct.pack("<I", 1))}},
        {"memcmp": {"offset": 4, "bytes": b58encode(b"\x01" + auth)}},
    ])
    pm = rpc.program_accounts(PROGRAM_METADATA, [
        {"memcmp": {"offset": 0, "bytes": b58encode(bytes([PM_DISC_BUFFER]))}},
        {"memcmp": {"offset": 33, "bytes": authority}},
    ])
    return [{**a, "kind": "bpf"} for a in bpf] + [{**a, "kind": "program-metadata"} for a in pm]


def find_anchor_idl_buffers(rpc: Rpc, authority: str, program: str) -> list[dict]:
    """The program's Anchor IDL buffers whose authority is `authority`, never its IDL account."""
    found = rpc.program_accounts(program, [
        {"memcmp": {"offset": 0, "bytes": b58encode(ANCHOR_IDL_DISCRIMINATOR)}},
        {"memcmp": {"offset": 8, "bytes": authority}},
    ])
    return [{**a, "kind": "anchor-idl"} for a in found if a["pubkey"] != anchor_idl_address(program)]


def cmd_close_buffers(args):
    rpc = Rpc(args.rpc)
    payer = Keypair.load(args.keypair)
    buffers = find_buffers(rpc, payer.pubkey)
    listing_error = None
    if args.program:
        # after the others: a node refusing to scan the program must not keep them open
        try:
            buffers += find_anchor_idl_buffers(rpc, payer.pubkey, args.program)
        except Failure as e:
            listing_error = e
    if not buffers:
        log(f"no buffers with authority {payer.pubkey}")
    failed = []
    for b in buffers:
        if b["kind"] == "bpf":
            ix = ix_bpf_close_buffer(b["pubkey"], args.refund_to, payer.pubkey)
        elif b["kind"] == "anchor-idl":
            ix = ix_anchor_idl_close_buffer(args.program, b["pubkey"], payer.pubkey, args.refund_to)
        else:
            ix = ix_pm_close(b["pubkey"], payer.pubkey, args.refund_to)
        try:
            send_and_confirm(rpc, payer, [ix], (), args.compute_unit_price,
                             f"close {b['kind']} buffer {b['pubkey']} ({sol(b['lamports'])} SOL)")
        except Failure as e:
            log(f"close {b['pubkey']}: {e}")
            failed.append(b)
    closed = [b for b in buffers if b not in failed]
    summary(f"Closed {len(closed)} buffer(s) of `{payer.pubkey}`, rent to `{args.refund_to}`: "
            + (", ".join(f"`{b['pubkey']}` ({b['kind']}, {sol(b['lamports'])} SOL)" for b in closed) or "none"))
    if failed:
        raise Failure(f"{len(failed)} buffer(s) still open: {', '.join(b['pubkey'] for b in failed)}; "
                      "run Program buffer close")
    if listing_error:
        raise Failure(f"cannot list the Anchor IDL buffers of {args.program}: {listing_error}; "
                      "run Program buffer close with program-id")


def cmd_sweep(args):
    """Sends the proposer's whole balance to refund-to, so the key holds nothing at rest."""
    rpc = Rpc(args.rpc)
    payer = Keypair.load(args.keypair)
    balance = rpc.balance(payer.pubkey)
    open_buffers = find_buffers(rpc, payer.pubkey)
    unknown = False
    if args.program:
        try:
            open_buffers += find_anchor_idl_buffers(rpc, payer.pubkey, args.program)
        except Failure as e:
            log(f"cannot list the Anchor IDL buffers of {args.program}, so one may be open: {e}")
            unknown = True
    # while a buffer may be open, keep a rent-exempt balance for the fees of the Program buffer close that closes it
    reserve = rpc.rent(0) + CLOSE_FEE_RESERVE if open_buffers or unknown else 0
    if reserve:
        log(f"{len(open_buffers)} buffer(s) still open; keeping {sol(reserve)} SOL for Program buffer close")
    amount = balance - LAMPORTS_PER_SIGNATURE - reserve
    if amount <= 0:
        log(f"proposer {payer.pubkey} holds {sol(balance)} SOL, nothing to sweep")
        return
    # without compute budget instructions the fee is exactly one signature
    signature = send_and_confirm(rpc, payer, [ix_transfer(payer.pubkey, args.refund_to, amount)],
                                 label="sweep", compute_budget=False)
    summary(f"Swept {sol(amount)} SOL from proposer `{payer.pubkey}` to `{args.refund_to}` ({signature})")


def summary(markdown: str):
    log(markdown)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a") as f:
            f.write(markdown + "\n\n")




def proposal_transactions(plan: dict, onchain: dict, program_buffer: str, idl_buffer: str | None,
                          refund_to: str, verified_build: Ix | None = None,
                          close_anchor_idl: Ix | None = None) -> tuple[list[list[Ix]], list[list[Ix]]]:
    """The proposal's transactions, and the abort proposal that closes the buffers instead."""
    # in execution order, each growing an account by at most CPI_GROWTH_LIMIT
    program = onchain["program"]
    programdata = onchain["programdata"]
    authority = onchain["signer"]
    transactions: list[list[Ix]] = []
    if close_anchor_idl:
        # before the upgrade, so the deployed program, which still has Anchor's IDL instructions, runs it
        transactions.append([close_anchor_idl])
    extend = plan.get("extend")
    if extend and extend["mode"] == "proposal":
        transactions += [[ix_bpf_extend_checked(program, authority, n)] for n in extend["steps"]]
    transactions.append([ix_bpf_upgrade(program, program_buffer, refund_to, authority)])
    if verified_build:
        transactions.append([verified_build])
    abort = [ix_bpf_close_buffer(program_buffer, refund_to, authority)]
    idl = plan.get("idl")
    if idl_buffer and idl and idl["mode"] != "unchanged":
        metadata = idl["metadata"]
        target = PM_HEADER + idl["packed_bytes"]
        if idl["mode"] == "create":
            first = min(target, CPI_GROWTH_LIMIT) - PM_HEADER
            sizing = [[ix_pm_allocate(metadata, authority, program, programdata, PM_IDL_SEED)]
                      + ([ix_pm_extend(metadata, authority, first, program, programdata)] if first else [])]
            sizing += [[ix_pm_extend(metadata, authority, n, program, programdata)]
                       for n in pm_extend_chunks(target - PM_HEADER - first)]
            # initialize must never run before its write: one transaction
            data = [ix_pm_write(metadata, authority, 0, source_buffer=idl_buffer),
                    ix_pm_initialize(metadata, authority, program, programdata, PM_IDL_SEED),
                    ix_pm_close(idl_buffer, authority, refund_to)]
        else:
            grow = target - onchain["idl"]["size"]
            sizing = ([[ix_pm_extend(metadata, authority, n, program, programdata)] for n in pm_extend_chunks(grow)]
                      if grow > CPI_GROWTH_LIMIT else [])
            data = [ix_pm_set_data(metadata, authority, idl_buffer, program, programdata),
                    ix_pm_close(idl_buffer, authority, refund_to)]
            if grow < 0:
                data.append(ix_pm_trim(metadata, authority, program, programdata, refund_to))
        transactions += sizing + [data]
        abort.append(ix_pm_close(idl_buffer, authority, refund_to))
    return transactions, [abort]


def yaml_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def manifest(governance: str, name: str, description: str, transactions: list[list[Ix]]) -> str:
    lines = [
        "# spl-governance-cli proposal create-batch <this file>",
        "proposals:",
        f"  - governance: {governance}",
        f"    name: {yaml_quote(name)}",
        f"    description: {yaml_quote(description)}",
        "    side: council",
        "    # check the inserted transactions on Realms, then sign off to start the vote",
        "    signOff: false",
        "    transactions:",
    ]
    for group in transactions:
        lines.append("      - instructions:")
        for ix in group:
            lines.append(f"          # {ix.label}")
            lines.append(f"          - {yaml_quote(encode_instruction_data(ix))}")
    return "\n".join(lines) + "\n"


# a multi-step resize leaves the IDL account empty from the first transaction until the content is set
IDL_ABORT_ONLY_UNEXECUTED = ("Only for an IDL proposal none of whose transactions executed: after a partial execution, "
                             "execute (or re-propose) its remaining transactions; the IDL buffer still belongs to the "
                             "treasury.")


def anchor_idl_transactions(plan: dict, idl_buffer: str, refund_to: str) -> tuple[list[list[Ix]], list[list[Ix]]]:
    """The IDL authority's proposal for the Anchor IDL account, and its abort.

    IdlResize grows only an IDL account whose data_len is 0 (IdlAccountNotEmpty), by at most
    ANCHOR_IDL_RESIZE_LIMIT bytes per call: the first transaction sets the empty buffer on the account, each one
    grows it by a step, the last step's also sets the IDL buffer on it, and a final one closes both buffers (in
    a transaction of its own, so that none nears the size limit once the governance inserts it). With one step
    the account never reads empty between transactions; with more, it does until the last step executes."""
    program, idl = plan["program"], plan["idl"]
    authority = idl["authority"]
    close = [ix_anchor_idl_close_buffer(program, idl_buffer, authority, refund_to)]
    resize = idl.get("resize")
    if not resize:
        return [[ix_anchor_idl_set_buffer(program, idl_buffer, authority), *close]], [close]
    empty = anchor_idl_empty_buffer(idl_buffer, program)
    close.append(ix_anchor_idl_close_buffer(program, empty, authority, refund_to))
    groups = [[ix_anchor_idl_resize(program, authority, n)] for n in resize["steps"]]
    set_empty = ix_anchor_idl_set_buffer(program, empty, authority)
    groups[0].insert(0, replace(set_empty, label=f"{set_empty.label}, the empty one: data_len 0, so IdlResize grows it"))
    groups[-1].append(ix_anchor_idl_set_buffer(program, idl_buffer, authority))
    return [*groups, close], [close]


def multisig_entry(name: str, ix: Ix) -> dict:
    return {"name": name, "label": ix.label, "program_id": ix.program,
            "accounts": [{"pubkey": m.pubkey, "is_signer": m.signer, "is_writable": m.writable} for m in ix.accounts],
            "data": base64.b64encode(ix.data).decode()}


def multisig_entry_ix(entry: dict) -> Ix:
    return Ix(entry["program_id"], tuple(Meta(a["pubkey"], a["is_signer"], a["is_writable"]) for a in entry["accounts"]),
              base64.b64decode(entry["data"]), entry.get("label", ""))


def executor_bound(ix: Ix, executor: str) -> Ix:
    """`ix` with the executor E appended as a read-only signer. The inner programs leave it unread: the loader's
    Upgrade, Close of a buffer and ExtendProgramChecked without a payer read only their leading accounts, and
    otter-verify, an Anchor program, keeps it among the remaining accounts. The multisig program passes the stored
    signer flags on, so the multisig transaction executes only in a transaction E signs."""
    return Ix(ix.program, (*ix.accounts, signer(executor)), ix.data, f"{ix.label}; executor {executor} co-signs")


def check_executor(onchain: dict, executor: str):
    if not is_pubkey(executor) or executor in (onchain["signer"], onchain["multisig"]["multisig"]):
        raise Failure(f"executor {executor!r} must be a public key other than the multisig and its signer")


def close_anchor_idl_ix(onchain: dict, settings: dict) -> Ix | None:
    """With close-anchor-idl: the close of the program's legacy Anchor IDL account, None when it has none."""
    if settings.get("close-anchor-idl") != "true":
        return None
    anchor = onchain.get("anchor_idl") or {}
    if onchain.get("multisig"):
        raise Failure("close-anchor-idl is not supported with a multisig upgrade authority")
    if not anchor.get("exists"):
        log(f"close-anchor-idl: {onchain['program']} has no Anchor IDL account; nothing to close")
        return None
    if anchor.get("authority") != onchain["signer"]:
        raise Failure(f"close-anchor-idl: the Anchor IDL account {anchor['address']} belongs to "
                      f"{anchor.get('authority')}, not the upgrade authority {onchain['signer']}")
    return ix_anchor_idl_close(onchain["program"], onchain["signer"], onchain["signer"])


def multisig_artifact(plan: dict, onchain: dict, program_buffer: str, refund_to: str, executor: str,
                      verified_build: Ix | None) -> dict:
    """multisig.json: one instruction per multisig transaction, in execution order, as the repository's multisig
    tool proposes them. Every entry, the abort's too, is bound to the executor E: once the owners approve, nothing
    in it executes without E's signature."""
    ms = onchain["multisig"]
    program, authority = onchain["program"], onchain["signer"]
    check_executor(onchain, executor)

    def entry(name: str, ix: Ix) -> dict:
        return multisig_entry(name, executor_bound(ix, executor))

    transactions = []
    extend = plan.get("extend")
    if extend and extend["mode"] == "proposal":
        transactions += [entry(f"extend-{i}", ix_bpf_extend_checked(program, authority, n))
                         for i, n in enumerate(extend["steps"], 1)]
    transactions.append(entry("upgrade", ix_bpf_upgrade(program, program_buffer, refund_to, authority)))
    if verified_build:
        transactions.append(entry("verified-build", verified_build))
    return {"multisig": ms["multisig"], "multisig_program": ms["program"], "signer": authority,
            "threshold": ms["threshold"], "owner_set_seqno": ms["owner_set_seqno"], "executor": executor,
            "transactions": transactions,
            "abort": [entry("close-buffer", ix_bpf_close_buffer(program_buffer, refund_to, authority))]}


def payloads_of(groups: list[list[Ix]]) -> list[list[dict]]:
    return [[{"label": ix.label, "base64": encode_instruction_data(ix)} for ix in g] for g in groups]


def cmd_proposal(args):
    plan = read_json(args.plan)
    onchain = read_json(args.onchain)
    settings = read_json(args.settings)
    if not is_pubkey(args.refund_to):
        raise Failure(f"refund-to {args.refund_to!r} is not a public key")
    multisig = onchain.get("multisig")
    record = verified_build_ix(onchain, settings, args.repository) if args.verified_build else None
    close_idl = close_anchor_idl_ix(onchain, settings)
    idl = plan.get("idl") or {}
    anchor_idl = idl.get("account") == "anchor" and idl.get("mode") != "unchanged" and args.idl_buffer
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    short = settings["commit"][:7]
    written = []
    if multisig:
        if not args.executor:
            raise Failure("--executor is required with a multisig upgrade authority")
        write_json(str(out / "multisig.json"), multisig_artifact(plan, onchain, args.program_buffer, args.refund_to,
                                                                 args.executor, record))
        written.append("multisig.json")
    else:
        # the Anchor IDL goes to its own proposal, below
        upgrade, abort = proposal_transactions(plan, onchain, args.program_buffer,
                                               None if idl.get("account") == "anchor" else args.idl_buffer,
                                               args.refund_to, record, close_idl)
        governance = onchain.get("governance", {}).get("governance", args.governance or onchain["signer"])
        name = f"Upgrade {settings['library-name']} to {args.repository}@{short}"
        description = (f"{args.repository} commit {settings['commit']}, executable hash {plan['built_hash']}, "
                       f"buffer {args.program_buffer}. Verification: {args.run_url}")
        (out / "proposal.yaml").write_text(manifest(governance, name, description, upgrade))
        (out / "abort.yaml").write_text(manifest(governance, f"Close the {settings['library-name']} buffers of {short}",
                                                 f"Returns the rent of the buffers proposed by {args.run_url}", abort))
        write_json(str(out / "payloads.json"), {"upgrade": payloads_of(upgrade), "abort": payloads_of(abort)})
        written += ["proposal.yaml", "abort.yaml", "payloads.json"]
    if anchor_idl:
        groups, abort = anchor_idl_transactions(plan, args.idl_buffer, args.refund_to)
        governance = onchain.get("idl_governance", {}).get("governance", idl["authority"])
        name = f"Update the {settings['library-name']} IDL to {args.repository}@{short}"
        description = (f"Execute after the upgrade. {args.repository} commit {settings['commit']}, IDL buffer "
                       f"{args.idl_buffer}, canonical JSON sha256 {idl['canonical_json_sha256']}. "
                       f"Verification: {args.run_url}")
        (out / "idl-proposal.yaml").write_text(manifest(governance, name, description, groups))
        (out / "idl-abort.yaml").write_text(manifest(governance, f"Close the {settings['library-name']} IDL buffers "
                                                     f"of {short}", f"Returns the rent of the IDL buffers proposed by "
                                                     f"{args.run_url}. {IDL_ABORT_ONLY_UNEXECUTED}", abort))
        write_json(str(out / "idl-payloads.json"), {"idl": payloads_of(groups), "abort": payloads_of(abort)})
        written += ["idl-proposal.yaml", "idl-abort.yaml", "idl-payloads.json"]
    log(f"wrote {out}/{', '.join(written)}")




def verification_section(settings: dict, plan: dict, args, program_buffer: str | None,
                         idl_buffer: str | None, authority: str, holder: str | None = None) -> list[str]:
    repo_url = f"https://github.com/{args.repository}"
    name = settings["library-name"]
    build_cmd = shlex.join(pinned_build_argv(settings))
    rpc = MAINNET_RPC
    lines = [
        "## Verify it yourself",
        "",
        "macOS (zsh):",
        "",
        "```zsh",
        "# Docker Desktop: https://docs.docker.com/desktop/setup/install/mac-install/",
        "# Rust: curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh",
        f"cargo install solana-verify --version {settings['solana-verify-version']} --locked",
        "# Apple Silicon: the build image is linux/amd64, emulated (slower, same bytes)",
        "export DOCKER_DEFAULT_PLATFORM=linux/amd64",
        "```",
        "",
        "Ubuntu/Debian (bash):",
        "",
        "```bash",
        "sudo apt-get install -y docker.io git pkg-config libudev-dev build-essential",
        "sudo usermod -aG docker \"$USER\"   # then log in again",
        "curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh",
        f"cargo install solana-verify --version {settings['solana-verify-version']} --locked",
        "```",
        "",
        "Build and compare (zsh or bash):",
        "",
        "```bash",
        f"git clone {repo_url} && cd {args.repository.split('/')[-1]}",
        f"git checkout {settings['commit']}",
        build_cmd,
        f"solana-verify get-executable-hash target/deploy/{name}.so",
        f"# expect {plan['built_hash']}",
    ]
    if program_buffer:
        lines += [
            f"solana-verify get-buffer-hash -u {rpc} {program_buffer}",
            f"# expect {plan['built_hash']}",
        ]
    lines += [
        f"solana-verify get-program-hash -u {rpc} {plan['program']}",
        f"# currently deployed: {plan['deployed_hash']}",
        "```",
    ]
    if program_buffer:
        lines += [
            "",
            "Buffer authority ([Solana CLI](https://docs.anza.xyz/cli/install)):",
            "",
            "```bash",
            f"solana program show -u {rpc} {program_buffer}",
            f"# Authority: {authority}" + (f"   (before the handoff: {holder})" if holder else ""),
            "```",
        ]
    idl = plan.get("idl")
    if idl:
        if settings["idl"] == "anchor":
            regen = shlex.join(anchor_idl_argv(settings, "WORKDIR", "/work/idl.json")).replace(
                "WORKDIR:/work", '"$PWD":/work')
        else:
            regen = shlex.join(["cp", "--", settings["idl"], "idl.json"])
        lines += [
            "",
            "IDL (sha256 of the key-sorted compact JSON):",
            "",
            "```bash",
            regen,
            "python3 -c 'import hashlib,json; print(hashlib.sha256(json.dumps(json.load(open(\"idl.json\")),"
            "sort_keys=True,separators=(\",\",\":\")).encode()).hexdigest())'",
        ]
        if idl_buffer and idl.get("account") == "anchor":
            lines += [
                f"solana account -u {rpc} {idl_buffer} --output-file idl-buffer.bin",
                "python3 -c 'import hashlib,json,zlib; b=open(\"idl-buffer.bin\",\"rb\").read(); "
                "d=json.loads(zlib.decompress(b[44:44+int.from_bytes(b[40:44],\"little\")])); "
                "print(hashlib.sha256(json.dumps(d,sort_keys=True,separators=(\",\",\":\")).encode()).hexdigest())'",
            ]
        elif idl_buffer:
            lines += [
                f"solana account -u {rpc} {idl_buffer} --output-file idl-buffer.bin",
                "python3 -c 'import hashlib,json,zlib; d=json.loads(zlib.decompress(open(\"idl-buffer.bin\",\"rb\")"
                ".read()[96:])); print(hashlib.sha256(json.dumps(d,sort_keys=True,separators=(\",\",\":\"))"
                ".encode()).hexdigest())'",
            ]
        lines += [f"# expect {idl['canonical_json_sha256']}", "```"]
    if program_buffer:
        lines += after_execution_lines(plan, program_buffer, idl_buffer)
    return lines


def after_execution_lines(plan: dict, program_buffer: str, idl_buffer: str | None) -> list[str]:
    """What the chain reads once the proposal (and the IDL proposal) executed."""
    rpc = MAINNET_RPC
    lines = ["", "### After execution", "", "```bash",
             f"solana-verify get-program-hash -u {rpc} {plan['program']}",
             f"# expect {plan['built_hash']}, the build (before: {plan['deployed_hash']})",
             f"solana account -u {rpc} {program_buffer}",
             "# expect an AccountNotFound error: the upgrade consumed the buffer"]
    idl = plan.get("idl")
    if idl and idl_buffer and idl["mode"] != "unchanged":
        if idl.get("account") == "anchor":
            address, start, length = idl["address"], "44", "b[40:44]"
        else:
            address, start, length = idl["metadata"], "96", "b[87:91]"
        lines += [
            f"solana account -u {rpc} {address} --output-file idl-onchain.bin",
            ("python3 -c 'import hashlib,json,zlib; b=open(\"idl-onchain.bin\",\"rb\").read(); "
             f"d=json.loads(zlib.decompress(b[{start}:{start}+int.from_bytes({length},\"little\")])); "
             "print(hashlib.sha256(json.dumps(d,sort_keys=True,separators=(\",\",\":\")).encode()).hexdigest())'"),
            f"# expect {idl['canonical_json_sha256']}, the IDL above"
            + (" (once the IDL proposal executed)" if idl.get("account") == "anchor" else ""),
        ]
    return lines + ["```"]


def pinned_script_line() -> str:
    """Downloads this script from the commit the caller pins, as the workflow runs it."""
    sha = next((part for part in Path(__file__).resolve().parts if re.fullmatch(r"[0-9a-f]{40}", part)), None)
    return (f"curl -sSfLO https://raw.githubusercontent.com/marinade-finance/.github/{sha or 'main'}/actions/"
            "program-buffer/program_buffer.py" + ("" if sha else "   # UNPINNED: the caller does not pin a commit"))


def proposal_section(payloads: dict, gov: dict, refund_to: str, review: bool, program: str = "",
                     uploader: str = "", title: str = "Proposal", manifest_name: str = "proposal.yaml",
                     abort_name: str = "abort.yaml", key: str = "upgrade", note: str = "",
                     abort_note: str = "") -> list[str]:
    artifact = "program-buffer-review" if review else "program-buffer-proposal"
    cli = f"pnpm cli -u {MAINNET_RPC} --program-id {gov.get('governance_program') or SPL_GOVERNANCE}"
    lines = [
        f"## {title}" + (" (create it only after the handoff)" if review else ""),
        "",
        note + f"Governance `{gov.get('governance', '')}` (council). Manifests: `{artifact}` artifact. "
        "[spl-governance-cli](https://github.com/marinade-finance/spl-governance-cli) 2.x "
        "(`main`; `pnpm install && pnpm build`). `<WALLET>` must own, or be the delegate of, a council token "
        "owner record with a deposit; a hardware wallet is `usb://ledger` or `'usb://trezor?key=0/0'` "
        "(`44'/501'/0'/0'`, the path wallets use; bare `usb://trezor` derives another address):",
        "",
        "```bash",
        f"{cli} -k <WALLET> --simulate proposal create-batch {manifest_name}",
        f"{cli} -k <WALLET> proposal create-batch {manifest_name}",
        f"{cli} proposal show <PROPOSAL>",
        f"{cli} -k <WALLET> proposal sign-off <PROPOSAL>",
        "```",
        "",
        "Execute the transactions in order. A single-instruction one also fits [Realms]"
        "(https://app.realms.today/dao/" + gov.get("realm", "") + ") *Execute Custom Instruction*; "
        "add multi-instruction ones with the CLI.",
        "",
    ]
    for i, group in enumerate(payloads[key], 1):
        lines.append(f"Transaction {i}:")
        lines.append("")
        for entry in group:
            lines += [f"- {entry['label']}", "", f"  ```text\n  {entry['base64']}\n  ```", ""]
    lines += [
        "### If the vote fails",
        "",
        f"`{abort_name}` (same artifact) closes the buffers; rent to `" + refund_to + "`" + (
            f". {abort_note}" if abort_note else ":"),
        "",
    ]
    for group in payloads["abort"]:
        for entry in group:
            lines += [f"- {entry['label']}", "", f"  ```text\n  {entry['base64']}\n  ```", ""]
    realm = gov.get("realm", "")
    txs = " ".join(f"--tx '{','.join(e['base64'] for e in group)}'" for group in payloads[key])
    lines += [
        "### Voters (Realms)",
        "",
        f"Open the proposal in [Realms](https://app.realms.today/dao/{realm}); its address is the last part of "
        "the URL. Check it is exactly this run's before voting:",
        "",
        "```bash",
        pinned_script_line(),
        f"python3 -I program_buffer.py check-proposal --proposal <PROPOSAL> --governance {gov.get('governance', '')} "
        + (f"--governance-program {gov['governance_program']} " if gov.get("governance_program") else "") + txs,
        "```",
        "",
        f"After the vote: *Execute* transactions 1 to {len(payloads[key])} in order.",
        "",
    ]
    if any(e["label"].startswith("otter-verify") for g in payloads[key] for e in g):
        lines += [
            "Then queue the explorer's verification of the record (anyone can):",
            "",
            "```bash",
            f"solana-verify remote submit-job --program-id {program} --uploader {uploader}",
            "```",
            "",
        ]
    return lines


def multisig_entry_lines(title: str, entry: dict, roles: dict) -> list[str]:
    lines = [f"{title}: {entry['label']}", "", f"Program `{entry['program_id']}`, data (base64):", "",
             f"```text\n{entry['data']}\n```", "", "| # | Account | Signer | Writable |", "| --- | --- | --- | --- |"]
    for i, a in enumerate(entry["accounts"]):
        role = f" ({roles[a['pubkey']]})" if a["pubkey"] in roles else ""
        lines.append(f"| {i} | `{a['pubkey']}`{role} | {'yes' if a['is_signer'] else ''} | "
                     f"{'yes' if a['is_writable'] else ''} |")
    return lines + [""]


def multisig_owner_lines(artifact: dict) -> list[str]:
    """The owners' commands of spl-governance-cli's multisig group. They take multisig.json from the proposal
    artifact even in the review: the CLI checks that the multisig signer holds the buffer, which holds only after
    the handoff, and by then it has funded the transaction account."""
    cli = f"pnpm cli -u {MAINNET_RPC}"
    art = "multisig.json"
    lines = [
        "### Owners",
        "",
        ("With the `multisig` commands of [spl-governance-cli](https://github.com/marinade-finance/spl-governance-cli) "
         "2.x (`main`; `pnpm install && pnpm build`), and `multisig.json` of the run's `program-buffer-proposal` "
         "artifact, which the handoff publishes; the `program-buffer-review` artifact carries the same file for "
         "checking before the handoff. Propose only after a successful handoff: until then the proposer holds the "
         "buffer, and the CLI's buffer check fails after it has funded the transaction account. Every command first "
         "checks the multisig and the transaction against the file, and simulates before the Ledger signs."),
        "",
        ("One owner proposes the entries in order; their addresses go to `multisig-proposed.json`, and the proposal "
         "counts as that owner's approval:"),
        "",
        "```bash",
        f"{cli} -k usb://ledger multisig propose {art}",
        "```",
        "",
        ("Every approver checks each transaction (it also prints the approvals and the buffer's executable hash), "
         "then approves it:"),
        "",
        "```bash",
    ]
    for entry in artifact["transactions"]:
        tx = f"<{entry['name'].upper()} TRANSACTION>"
        lines += [f"{cli} multisig check {art} {tx}", f"{cli} -k usb://ledger multisig approve {art} {tx}"]
    lines += ["```", "", (f"Once approved, execute them in this order. Each needs the executor "
                          f"`{artifact['executor']}`, which signs and pays:"), "", "```bash"]

    def execute(entry: dict) -> str:
        others = [a["pubkey"] for a in entry["accounts"] if a["is_signer"] and a["pubkey"] != artifact["signer"]]
        tx = f"<{entry['name'].upper()} TRANSACTION>"
        if artifact["executor"] in others:
            extra = [key for key in others if key != artifact["executor"]]
            return (f"{cli} -k <EXECUTOR KEYPAIR or usb://ledger> multisig execute {art} {tx}"
                    + "".join(f" --signer <{key} KEYPAIR>" for key in extra))
        if others:
            return f"{cli} -k usb://ledger multisig execute {art} {tx} " + " ".join(
                f"--signer <{key} KEYPAIR>" for key in others)
        return f"{cli} -k usb://ledger multisig execute {art} {tx}"

    lines += [execute(entry) for entry in artifact["transactions"]]
    lines += ["```", "", "To abandon the upgrade instead, the abort entries take the same steps:", "", "```bash",
              f"{cli} -k usb://ledger multisig propose {art} --abort"]
    for entry in artifact["abort"]:
        tx = f"<{entry['name'].upper()} TRANSACTION>"
        lines += [f"{cli} multisig check {art} {tx}", f"{cli} -k usb://ledger multisig approve {art} {tx}",
                  execute(entry)]
    return lines + ["```", ""]


def multisig_section(artifact: dict, refund_to: str, review: bool, program: str) -> list[str]:
    name = "program-buffer-review" if review else "program-buffer-proposal"
    ms, executor, signer_key = artifact["multisig"], artifact["executor"], artifact["signer"]
    roles = {signer_key: "multisig signer", executor: "**executor**"}
    lines = [
        "## Multisig transactions" + (" (propose them only after the handoff)" if review else ""),
        "",
        f"Multisig `{ms}` (program `{artifact['multisig_program']}`, threshold {artifact['threshold']}, "
        f"ownerSetSeqno {artifact['owner_set_seqno']}), signer `{signer_key}`: `multisig.json` of the `{name}` "
        "artifact, one instruction per multisig transaction.",
        "",
        "A multisig owner proposes each entry of multisig.json in order with spl-governance-cli's `multisig` "
        "commands, using a Ledger. The owners check and approve each one, then execute them in the same order; the "
        "commands are under Owners, below.",
        "",
        f"The executor `{executor}` co-signs every transaction, the abort's too: it is the last account of each "
        "instruction, a signer the inner program leaves unread, and the multisig program passes the stored signer "
        "flags on, so once approved, none executes without the executor's signature. Keep the executor's key until "
        "every transaction has executed, or the abort has: without it, an approved entry cannot execute, and "
        "recovery takes a new multisig transaction proposed outside this artifact.",
        "",
    ]
    for i, entry in enumerate(artifact["transactions"], 1):
        lines += multisig_entry_lines(f"Transaction {i}, `{entry['name']}`", entry, roles)
    lines += ["### If the upgrade is abandoned", "", f"Propose the `abort` entries instead; they close the program "
              f"buffer, rent to `{refund_to}`:", ""]
    for entry in artifact["abort"]:
        lines += multisig_entry_lines(f"`{entry['name']}`", entry, roles)
    lines += multisig_owner_lines(artifact)
    lines += [
        "### Approvers",
        "",
        "Before approving, check that the multisig transaction is exactly this run's entry; the check also lists "
        "the approvals so far:",
        "",
        "```bash",
        pinned_script_line(),
    ]
    for entry in artifact["transactions"] + artifact["abort"]:
        lines.append(f"python3 -I program_buffer.py check-multisig --transaction <{entry['name'].upper()} TRANSACTION> "
                     f"--multisig {ms} --instruction {encode_instruction_data(multisig_entry_ix(entry))}")
    lines += ["```", ""]
    if any(e["name"] == "verified-build" for e in artifact["transactions"]):
        lines += [
            "After `verified-build` executes, queue the explorer's verification of the record (anyone can):",
            "",
            "```bash",
            f"solana-verify remote submit-job --program-id {program} --uploader {signer_key}",
            "```",
            "",
        ]
    return lines


def anchor_idl_lines(idl: dict) -> list[str]:
    text = (f"IDL: {idl['mode']} of the Anchor IDL account `{idl['address']}` ({idl['bytes']} bytes, "
            f"{idl['packed_bytes']} packed), authority `{idl['authority']}`.")
    resize = idl.get("resize")
    if resize:
        extra = resize["account_rent"] + resize["authority_rent"]
        text += (f" The account grows from {resize['from']} to {resize['to']} bytes in {len(resize['steps'])} IdlResize "
                 f"transaction(s) of the IDL proposal" + (f"; {sol(extra)} SOL of rent stays with it." if extra else "."))
        if len(resize["steps"]) > 1:
            text += " The account reads empty from the first of them until the last one sets the new IDL."
    if (idl.get("handler_check") or {}).get("proposal"):
        text += (" The plan executed the IDL proposal and idl-abort against this build on local validators, with "
                 "a local key signing as the IDL authority instead of the governance through CPI, and amounts at the "
                 "local validator's rent.")
    return [text, ""]


def cmd_report(args):
    settings = read_json(args.settings)
    plan = read_json(args.plan)
    onchain = read_json(args.onchain)
    program_buffer = args.program_buffer or None
    idl_buffer = args.idl_buffer or None
    authority = onchain["signer"]
    gov = onchain.get("governance", {})
    built, deployed = plan["built_hash"], plan["deployed_hash"]
    lines = [
        f"# {settings['library-name']} at `{settings['commit'][:7]}`",
        "",
        f"Program `{plan['program']}` from [{args.repository}@{settings['commit'][:7]}]"
        f"(https://github.com/{args.repository}/commit/{settings['commit']}).",
        "",
        "| | Executable hash |",
        "| --- | --- |",
        f"| Built here | `{built}` |",
    ]
    if program_buffer:
        lines.append(f"| Buffer `{program_buffer}` | `{built}` |")
    lines += [
        f"| Deployed (slot {onchain['last_deploy_slot']}) | `{deployed}` |",
        "",
        ("**The built commit is what is deployed.**" if built == deployed
         else "The built commit differs from what is deployed."),
        "",
        "| Setting | Value | From |",
        "| --- | --- | --- |",
    ]
    for key in SETTING_KEYS:
        if settings.get(key):
            lines.append(f"| {key} | `{settings[key]}` | {settings.get('source', {}).get(key, '')} |")
        if settings.get(f"{key}-digest"):
            lines.append(f"| {key} digest | `{settings[f'{key}-digest']}` | pulled |")
    multisig = onchain.get("multisig")
    if multisig:
        lines += ["", f"Upgrade authority `{authority}`, the signer of multisig `{multisig['multisig']}` "
                  f"({multisig['threshold']} of {len(multisig['owners'])} owners)"
                  + (f"; executor `{args.executor}` co-signs every multisig transaction" if args.executor else "")
                  + ".", ""]
    else:
        lines += ["", f"Upgrade authority `{authority}`"
                  + (f" (treasury of governance `{gov['governance']}`)" if gov else "") + ".", ""]
    extend = plan.get("extend")
    if extend:
        grows = (f"Program data: {plan['capacity']} bytes, build {plan['so_bytes']}; grows by {extend['bytes']}"
                 + (f" (rent {sol(extend['rent'])} SOL stays with the program)." if extend["rent"] else "."))
        if extend["mode"] == "proposer":
            lines += [grows + " The proposer extends it at the handoff (irreversible, code unchanged).", ""]
        else:
            lines += [grows + f" The proposal extends it in {len(extend['steps'])} ExtendProgramChecked "
                      "transactions before the upgrade.", ""]
    if plan.get("idl") and plan["idl"].get("account") == "anchor":
        lines += anchor_idl_lines(plan["idl"])
    elif plan.get("idl"):
        idl = plan["idl"]
        lines += [f"IDL: {idl['mode']} `{idl['metadata']}` ({idl['bytes']} bytes).", ""]
    anchor = onchain.get("anchor_idl") or {}
    if settings.get("close-anchor-idl") == "true" and anchor.get("exists"):
        lines += [f"Anchor IDL account `{anchor['address']}` ({sol(anchor.get('lamports', 0))} SOL): closed first "
                  "in the proposal, by the deployed program, rent to the upgrade authority. From then on "
                  "`anchor idl fetch` finds nothing; the IDL is read with "
                  f"`npx @solana-program/program-metadata fetch idl {plan['program']}`.", ""]
    if args.upgrade_check and Path(args.upgrade_check).is_file():
        lines += [f"Upgrade {Path(args.upgrade_check).read_text().strip()}.", ""]
    if args.idl_compare and Path(args.idl_compare).is_file():
        lines += idl_comparison_section(read_json(args.idl_compare), Path(args.idl_compare).parent)
    if args.source_diff and Path(args.source_diff).is_file():
        lines += source_changes_lines(read_json(args.source_diff), args.repository)
    top = lines.index("| Setting | Value | From |")
    action: list[str] = []
    if args.stage == "build":
        if args.dry_run:
            action += ["**Dry run**: nothing written.", ""]
        elif plan.get("proposer"):
            costs = plan["costs"]
            balance = plan.get("proposer_balance", 0)
            short = plan["required_lamports"] - balance
            rows = "\n".join(f"| {k.replace('_', ' ')} | {sol(v)} |" for k, v in costs.items())
            action += [
                "## Funding",
                "",
                (f"`{plan['proposer']}` holds {sol(balance)} SOL, enough: approve `write`." if short <= 0 else
                 f"Send **{sol(short)} SOL** to `{plan['proposer']}` (holds {sol(balance)} of "
                 f"{sol(plan['required_lamports'])} SOL), then approve `write`."),
                "",
                "| Cost | SOL |",
                "| --- | --- |",
                rows,
                "",
                f"Refunds go to `{plan['refund_to']}`: all but fees on `refund`, "
                f"{sol(plan['refundable_lamports'])} SOL after an upgrade. Cancel: reject `write`, then run "
                "*Program buffer close*, which returns what the proposer holds.",
                "",
            ]
    if args.stage == "review":
        action += [
            "## Decide",
            "",
            f"Buffers written and verified, still held by the proposer `{plan['proposer']}`.",
            "",
            "- **Proceed**: approve `handoff`: "
            + ("extends the program data (irreversible, and, being permissionless, bound to no authority: should "
               "the upgrade authority move while it lands, its rent is spent), "
               if extend and extend["mode"] == "proposer" else "extends the program data (irreversible), "
               if extend else "")
            + (f"program buffer to `{authority}`, IDL buffers to `{plan['idl']['authority']}`."
               if (plan.get("idl") or {}).get("account") == "anchor" and idl_buffer else f"buffers to `{authority}`."),
            f"- **Stop**: reject `handoff`, approve `refund`: all but fees back to `{args.refund_to}`.",
            "",
            "Run gone? *Program buffer close* refunds the same.",
            "",
        ]
    if args.stage in ("review", "proposal"):
        out_dir, review = Path(args.out_dir), args.stage == "review"
        if multisig:
            lines += multisig_section(read_json(str(out_dir / "multisig.json")), args.refund_to, review, plan["program"])
        else:
            lines += proposal_section(read_json(str(out_dir / "payloads.json")), gov, args.refund_to,
                                      review=review, program=plan["program"], uploader=authority)
        if (out_dir / "idl-payloads.json").is_file():
            idl_gov = onchain.get("idl_governance") or {"governance": plan["idl"]["authority"]}
            lines += proposal_section(read_json(str(out_dir / "idl-payloads.json")), idl_gov, args.refund_to,
                                      review=review, title="IDL proposal", manifest_name="idl-proposal.yaml",
                                      abort_name="idl-abort.yaml", key="idl",
                                      note="Execute it after the upgrade: it writes the new IDL to the Anchor IDL "
                                           "account. ", abort_note=IDL_ABORT_ONLY_UNEXECUTED)
    if action and action[0].startswith("## "):
        action += ["## Build", ""]
    lines[top:top] = action
    holder = plan.get("proposer") if args.stage == "review" else None
    lines += verification_section(settings, plan, args, program_buffer, idl_buffer, authority, holder)
    text = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(text)
    summary(text)




def cmd_decode(args):
    """Prints the instructions of InstructionData base64 values or a proposal transaction account."""
    if args.account:
        account = Rpc(args.rpc).account(args.account)
        if account is None:
            raise Failure(f"account {args.account} does not exist")
        if account["data"][:1] != bytes([GOV_PROPOSAL_TRANSACTION_V2]):
            raise Failure(f"{args.account} is not a governance proposal transaction")
        ixs = decode_proposal_transaction(account["data"])
    else:
        ixs = [decode_instruction_data(base64.b64decode(v))[0] for v in args.base64]
    for ix in ixs:
        print(json.dumps({"program": ix.program, "data": ix.data.hex(),
                          "accounts": [[m.pubkey, "s" if m.signer else "-", "w" if m.writable else "-"]
                                       for m in ix.accounts]}))


GOV_PROPOSAL_TRANSACTION_V2 = 13
GOV_PROPOSAL_V2 = 14


def cmd_check_proposal(args):
    """Compares a proposal's on-chain transactions with the expected InstructionData base64s."""
    rpc = Rpc(args.rpc)
    proposal = rpc.account(args.proposal)
    if proposal is None or proposal["owner"] != args.governance_program or proposal["data"][0] != GOV_PROPOSAL_V2:
        raise Failure(f"{args.proposal} is not a proposal of the governance program {args.governance_program}")
    governance = b58encode(proposal["data"][1:33])
    governance_account = rpc.account(governance)
    if governance_account is None or governance_account["owner"] != args.governance_program:
        raise Failure(f"governance {governance} is not owned by {args.governance_program}")
    print(f"proposal {args.proposal}, governance {governance}")
    ok = not args.governance or governance == args.governance
    if not ok:
        print(f"MISMATCH: expected governance {args.governance}")
    result = rpc.call("getProgramAccounts", [args.governance_program, {"encoding": "base64", "filters": [
        {"memcmp": {"offset": 0, "bytes": b58encode(bytes([GOV_PROPOSAL_TRANSACTION_V2]))}},
        {"memcmp": {"offset": 1, "bytes": args.proposal}}]}])
    onchain = sorted((base64.b64decode(a["account"]["data"][0]) for a in result),
                     key=lambda raw: (raw[33], int.from_bytes(raw[34:36], "little")))
    positions = [(raw[33], int.from_bytes(raw[34:36], "little")) for raw in onchain]
    if positions != [(0, i) for i in range(len(onchain))]:
        ok = False
        print(f"MISMATCH: transactions sit at (option, index) {positions}, expected option 0 with indices "
              f"0 to {len(onchain) - 1}")
    expected = [group.split(",") for group in args.tx]
    if len(onchain) != len(expected):
        ok = False
        print(f"MISMATCH: {len(onchain)} transactions on chain, {len(expected)} expected")
    for i, (raw, want) in enumerate(zip(onchain, expected, strict=False), 1):
        got = [encode_instruction_data(ix) for ix in decode_proposal_transaction(raw)]
        if got == want:
            print(f"transaction {i}: matches ({len(got)} instructions)")
        else:
            ok = False
            print(f"transaction {i}: MISMATCH")
            for ix in decode_proposal_transaction(raw):
                print("  on chain:", json.dumps({"program": ix.program, "data": ix.data.hex(),
                                                 "accounts": [m.pubkey for m in ix.accounts]}))
    if not ok:
        raise Failure("the proposal differs from this run's")
    print("OK: the proposal is exactly this run's")


def account_flags(metas: tuple[Meta, ...]) -> str:
    return json.dumps([[m.pubkey, "s" if m.signer else "-", "w" if m.writable else "-"] for m in metas])


def cmd_check_multisig(args):
    """Compares a multisig transaction account with the entry of this run it is meant to be."""
    if args.multisig_json:
        artifact = read_json(args.multisig_json)
        entries = {e["name"]: e for e in artifact["transactions"] + artifact["abort"]}
        if args.name not in entries:
            raise Failure(f"{args.multisig_json} has no entry {args.name!r}, only {sorted(entries)}")
        multisig, expected = artifact["multisig"], multisig_entry_ix(entries[args.name])
    elif args.multisig and args.instruction:
        multisig, expected = args.multisig, decode_instruction_data(base64.b64decode(args.instruction))[0]
    else:
        raise Failure("give --multisig-json and --name, or --multisig and --instruction")
    rpc = Rpc(args.rpc)
    ms = read_multisig(rpc, multisig)
    tx = read_multisig_transaction(rpc, args.transaction)
    print(f"transaction {args.transaction} of multisig {tx['multisig']}")
    problems = []
    if tx["owner"] != ms["program"]:
        problems.append(f"the account is owned by {tx['owner']}, not the multisig program {ms['program']}")
    if tx["multisig"] != multisig:
        problems.append(f"it belongs to multisig {tx['multisig']}, expected {multisig}")
    got = tx["ix"]
    if got.program != expected.program:
        problems.append(f"program {got.program}, expected {expected.program}")
    if got.accounts != expected.accounts:
        problems.append(f"accounts {account_flags(got.accounts)}, expected {account_flags(expected.accounts)}")
    if got.data != expected.data:
        problems.append(f"data {got.data.hex()}, expected {expected.data.hex()}")
    if tx["did_execute"]:
        problems.append("it has executed already")
    if tx["owner_set_seqno"] != ms["owner_set_seqno"]:
        problems.append(f"ownerSetSeqno {tx['owner_set_seqno']}, the multisig's is {ms['owner_set_seqno']}: "
                        "the owners changed since it was proposed, it can never execute")
    approved = [owner for owner, did in zip(ms["owners"], tx["signers"], strict=False) if did]
    print(f"approvals: {len(approved)} of threshold {ms['threshold']}" + "".join(f"\n  {o}" for o in approved))
    for problem in problems:
        print(f"MISMATCH: {problem}")
    if problems:
        raise Failure("the multisig transaction differs from this run's")
    print("OK: the multisig transaction is exactly this run's")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)

    def command(name, fn, *, rpc=False, keypair=False):
        c = sub.add_parser(name)
        c.set_defaults(fn=fn)
        if rpc:
            c.add_argument("--rpc", required=True)
        if keypair:
            c.add_argument("--keypair", required=True)
        return c

    c = command("settings", cmd_settings)
    c.add_argument("--workspace", required=True)
    c.add_argument("--file", required=True)
    c.add_argument("--out", required=True)
    for key in SETTING_KEYS:
        c.add_argument(f"--{key}", default="")

    c = command("record-digest", cmd_record_digest)
    c.add_argument("--settings", required=True)
    c.add_argument("--key", choices=("base-image", "anchor-image"))
    c.add_argument("--image")
    c.add_argument("--merge")

    c = command("build", cmd_build)
    c.add_argument("--workspace", required=True)
    c.add_argument("--settings", required=True)

    c = command("idl", cmd_idl)
    c.add_argument("--workspace", required=True)
    c.add_argument("--settings", required=True)
    c.add_argument("--program", required=True)
    c.add_argument("--out", required=True)

    c = command("idl-compare", cmd_idl_compare, rpc=True)
    c.add_argument("--workspace", required=True)
    c.add_argument("--settings", required=True)
    c.add_argument("--program", required=True)
    c.add_argument("--idl", required=True)
    c.add_argument("--out-dir", required=True)

    c = command("source-diff", cmd_source_diff)
    c.add_argument("--workspace", required=True)
    c.add_argument("--onchain", required=True, help="its verified-build record's commit, when --base is empty")
    c.add_argument("--base", default="", help="deployed-ref: the commit or tag of the deployed release")
    c.add_argument("--repository", required=True)
    c.add_argument("--github-api", default="https://api.github.com", help="the PRs of the deployed commit")
    c.add_argument("--out", required=True)

    c = command("onchain", cmd_onchain, rpc=True)
    c.add_argument("--program", required=True)
    c.add_argument("--governance", default="")
    c.add_argument("--multisig", default="", help="instead of --governance: a Serum multisig whose signer upgrades")
    c.add_argument("--upgrade-authority", default="", help="instead of --governance, for a local validator")
    c.add_argument("--idl-account", choices=("", "program-metadata", "anchor"), default="")
    c.add_argument("--idl-governance", default="", help="its native treasury is the Anchor IDL authority; "
                                                        "default --governance")
    c.add_argument("--idl-authority", default="", help="instead of --idl-governance, for a local validator")
    c.add_argument("--out", required=True)

    c = command("plan", cmd_plan, rpc=True)
    c.add_argument("--onchain", required=True)
    c.add_argument("--so", required=True)
    c.add_argument("--idl", default="")
    c.add_argument("--proposer", default="")
    c.add_argument("--refund-to", default="")
    c.add_argument("--compute-unit-price", type=int, default=0)
    c.add_argument("--verified-build", action="store_true", help="with a multisig: fund the record's rent")
    c.add_argument("--settings", default="")
    c.add_argument("--repository", default="")
    c.add_argument("--probe-image", default="", help="with idl-account anchor: the image of the local validator "
                                                     "that checks the build's IDL instructions")
    c.add_argument("--executor", default="", help="with a multisig: refused when it is the multisig or its signer")
    c.add_argument("--out", required=True)

    c = command("check-funds", cmd_check_funds, rpc=True)
    c.add_argument("--plan", required=True)
    c.add_argument("--proposer", required=True)

    c = command("verify-buffer", cmd_verify_buffer, rpc=True)
    c.add_argument("--buffer", required=True)
    c.add_argument("--so", required=True)
    c.add_argument("--authority", required=True)

    c = command("write-idl-buffer", cmd_write_idl_buffer, rpc=True, keypair=True)
    c.add_argument("--idl", required=True)
    c.add_argument("--plan", default="", help="writes the Anchor IDL buffer(s) when its IDL account is anchor")
    c.add_argument("--buffer-keypair", required=True)
    c.add_argument("--compute-unit-price", type=int, default=0)
    c.add_argument("--out", required=True)

    c = command("extend", cmd_extend, rpc=True, keypair=True)
    c.add_argument("--plan", required=True)
    c.add_argument("--onchain", required=True, help="its signer is the reviewed upgrade authority")
    c.add_argument("--compute-unit-price", type=int, default=0)

    c = command("handoff", cmd_handoff, rpc=True, keypair=True)
    c.add_argument("--plan", required=True)
    c.add_argument("--onchain", required=True)
    c.add_argument("--program-buffer", required=True)
    c.add_argument("--idl-buffer", default="")
    c.add_argument("--idl", default="")
    c.add_argument("--compute-unit-price", type=int, default=0)
    c.add_argument("--verified-build", action="store_true", help="with a multisig: fund the record's rent")
    c.add_argument("--settings", default="")
    c.add_argument("--repository", default="")
    c.add_argument("--out", default="", help="where the upgrade simulation's result goes")

    c = command("load-key", cmd_load_key)
    c.add_argument("--proposer", required=True)
    c.add_argument("--out", required=True)

    c = command("close-buffers", cmd_close_buffers, rpc=True, keypair=True)
    c.add_argument("--refund-to", required=True)
    c.add_argument("--program", default="", help="also close its Anchor IDL buffers")
    c.add_argument("--compute-unit-price", type=int, default=0)

    c = command("sweep", cmd_sweep, rpc=True, keypair=True)
    c.add_argument("--refund-to", required=True)
    c.add_argument("--program", default="", help="also count its Anchor IDL buffers as open")

    c = command("proposal", cmd_proposal)
    c.add_argument("--plan", required=True)
    c.add_argument("--onchain", required=True)
    c.add_argument("--settings", required=True)
    c.add_argument("--program-buffer", required=True)
    c.add_argument("--idl-buffer", default="")
    c.add_argument("--refund-to", required=True)
    c.add_argument("--governance", default="")
    c.add_argument("--repository", required=True)
    c.add_argument("--run-url", required=True)
    c.add_argument("--out-dir", required=True)
    c.add_argument("--verified-build", action="store_true",
                   help="add the explorer's verified-build record, signed by the upgrade authority")
    c.add_argument("--executor", default="", help="with a multisig: the key that co-signs every multisig transaction")

    c = command("report", cmd_report)
    c.add_argument("--stage", choices=("build", "review", "proposal"), required=True)
    c.add_argument("--idl-compare", default="")
    c.add_argument("--source-diff", default="")
    c.add_argument("--upgrade-check", default="", help="the handoff's upgrade simulation result")
    c.add_argument("--dry-run", action="store_true")
    c.add_argument("--settings", required=True)
    c.add_argument("--plan", required=True)
    c.add_argument("--onchain", required=True)
    c.add_argument("--program-buffer", default="")
    c.add_argument("--idl-buffer", default="")
    c.add_argument("--refund-to", default="")
    c.add_argument("--repository", required=True)
    c.add_argument("--executor", default="")
    c.add_argument("--out-dir", default="")
    c.add_argument("--out", default="")

    c = command("check-proposal", cmd_check_proposal)
    c.add_argument("--rpc", default=MAINNET_RPC)
    c.add_argument("--proposal", required=True)
    c.add_argument("--governance", default="")
    c.add_argument("--governance-program", default=SPL_GOVERNANCE,
                   help="default: Marinade's SPL Governance deployment; the generic one is "
                        "GovER5Lthms3bLBqWub97yVrMmEogzX7xNjdXpPPCVZw")
    c.add_argument("--tx", action="append", default=[], help="one transaction: its base64s, comma-separated")

    c = command("check-multisig", cmd_check_multisig)
    c.add_argument("--rpc", default=MAINNET_RPC)
    c.add_argument("--transaction", required=True, help="the multisig transaction account")
    c.add_argument("--multisig-json", default="", help="this run's multisig.json, with --name")
    c.add_argument("--name", default="", help="the entry, e.g. upgrade")
    c.add_argument("--multisig", default="", help="instead of --multisig-json: the multisig, with --instruction")
    c.add_argument("--instruction", default="", help="the expected instruction, InstructionData base64")

    c = command("decode", cmd_decode)
    c.add_argument("--rpc", default=MAINNET_RPC)
    c.add_argument("--account", default="", help="a ProposalTransaction account to decode")
    c.add_argument("base64", nargs="*")

    args = p.parse_args(argv)
    for key in ("refund_to", "executor"):
        value = getattr(args, key, "")
        if value and not is_pubkey(value):
            p.error(f"--{key.replace('_', '-')} {value!r} is not a public key")
    try:
        args.fn(args)
    except Failure as e:
        print(f"::error::{e}" if os.environ.get("GITHUB_ACTIONS") else f"error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
