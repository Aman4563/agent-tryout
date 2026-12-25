"""The spike: run one agent once on the toy repo in the sandbox and record what it did.

Raw output lands in ``STAGING/<run_id>/``. It is redacted (every injected credential, the
secret fields of the credential file read back after the run, the account identifiers found
in those credentials and in the session files, plus token patterns) and scanned before
anything else reads it; meta.json is written last. With ``record``, the redacted copy is
written as a CLI fixture.

An agent whose model is reached through the run's relay gets no credential. Its run is booked
against the day's free allowance before it starts, and settled with the relay's own counts.

Everything derived from a file the agent can write (the read-back credential file, the
session files) is untrusted: allow-listed, capped, matched in linear time and processed inside
the redaction budget. A failure agent input can cause ends as a void run with meta.json kept;
only a known secret form of the injected credentials left after redaction (a redactor bug)
deletes the run.

A campaign's runs go the same way, from ``run_once`` on, with a task in the toy repo's place.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal

from tryout import config
from tryout.agents import opencode
from tryout.agents.base import AgentAdapter, AgentDecision, SessionIdRejected, get_adapter
from tryout.sandbox import allowance, collect, docker, leftovers, toy
from tryout.sandbox.container import WORKSPACE, AgentSandbox, ExecResult, RelaySetup
from tryout.sandbox.relay import RelayLog, read_relay_log
from tryout.sandbox.workspace import populate
from tryout.schema import AgentConfig
from tryout.secrets import cloudflare, keychain
from tryout.secrets.redact import (
    ACCOUNT_ID_HARVEST_CAPPED,
    ID_KINDS,
    KNOWN_KINDS,
    READBACK_KINDS,
    AccountIdHarvest,
    Finding,
    ReadBack,
    RedactionBudgetError,
    RedactionLimitError,
    Redactor,
    harvest_account_ids,
    log_holds_secret,
    readback_secret_values,
    redact_id_names,
    redact_secret_names,
    scrub_tree,
    secret_values,
)

Prompt = Literal["trivial", "web", "curl"]
EgressMode = Literal["log-only", "enforce"]
PROMPTS_DIR = Path("spike") / "prompts"
FIXTURES = Path("tests") / "fixtures" / "cli"
AGENT_TIMEOUT_S = 1800
# Nothing: a spike shows all that an agent leaves behind. A change that is to be graded has to be
# packed without the recipe's ``ignore_globs``, both times, as the grader does.
IGNORE_GLOBS: list[str] = []
# Wall-clock budget for redacting and scanning one run (the diff scan included). Past it the
# run keeps meta.json only: redaction can no longer be shown complete.
REDACTION_BUDGET_S = 300
EXPORT_TIMEOUT_S = 120.0
DEFAULT_MODELS = {
    "claude_code": ("sonnet", "high"),
    "opencode": (opencode.MODEL, None),
    "fake": ("noop", None),
}
RECORDED = (
    "native.ndjson",
    "stderr.log",
    "proxy.jsonl",
    "relay.jsonl",
    "meta.json",
    "agent.diff",
)


class SpikeError(RuntimeError):
    """The spike could not run, or its output failed the secret scan."""


class KeyLeftError(SpikeError):
    """A known secret was left after redaction, so all of the output is deleted. A bug of ours."""


@dataclass(frozen=True)
class Plan:
    """All that one run is made of. A spike runs on the toy repository, a campaign on a task; what
    happens between the start and the redacted output is the same."""

    run_id: str
    adapter: AgentAdapter
    cfg: AgentConfig
    prompt: str
    egress_mode: EgressMode
    image: str
    fill: Callable[[str], object]  # puts the code to work on into the volume with this name
    ignore_globs: list[str]  # not packed with the workspace, neither before the run nor after it
    timeout_s: int  # for the agent
    env: dict[str, str]
    secret_env: dict[str, str] = field(repr=False)
    cred_file: bytes | None = field(repr=False)
    relay: RelaySetup | None


def _config(cli: str, model: str | None) -> AgentConfig:
    default_model, effort = DEFAULT_MODELS.get(cli, (None, None))
    chosen = model or default_model
    if chosen is None:
        raise SpikeError(f"{cli} needs --model (take it from the CLI's own model list)")
    relayed = cli == "opencode"
    return AgentConfig(
        id=f"spike-{cli}",
        agent=cli,  # type: ignore[arg-type]
        model=chosen,
        effort=effort,
        max_budget_usd=None,
        max_turns=None,
        extra_args=[],
        limits=opencode.LIMITS["small"] if relayed else None,
        endpoint=opencode.ENDPOINT if relayed else None,
    )


def _relay(cfg: AgentConfig, override: dict[str, str] | None) -> RelaySetup | None:
    """What the run's relay needs, or None if the agent reaches its model without one."""
    if cfg.endpoint is None or cfg.limits is None:
        return None
    if cfg.model != opencode.MODEL:
        # A run is booked at this model's price, and the relay's budget is counted for it.
        raise SpikeError(f"only {opencode.MODEL} is run through the relay, not another model")
    try:
        found = cloudflare.load() if override is None else cloudflare.Credential(**override)
    except KeyError:
        raise SpikeError(
            f"no key for {cfg.endpoint} is stored yet: run `uv run tryout secrets cloudflare`"
        ) from None
    return RelaySetup(found, cfg.model, cfg.limits, AGENT_TIMEOUT_S)


def _credentials(
    d: AgentDecision, override: dict[str, str] | None
) -> tuple[dict[str, str], bytes | None]:
    """(secret env, credential file bytes) per the decision record, or the test override."""
    auth = d.auth
    if auth.kind == "none":
        return {}, None
    if auth.kind == "env":
        if auth.env_name is None:
            raise SpikeError(f"{d.cli}: auth.env_name is not recorded yet")
        if override is not None:
            return {auth.env_name: override[auth.env_name]}, None
        if auth.keychain is None:
            raise SpikeError(f"{d.cli}: auth.keychain is not recorded yet")
        return {auth.env_name: keychain.get(auth.keychain).decode("utf-8")}, None
    if auth.file_rel is None:
        raise SpikeError(f"{d.cli}: auth.file_rel is not recorded yet")
    if override is not None:
        return {}, override[auth.file_rel].encode("utf-8")
    if auth.keychain is None:
        raise SpikeError(f"{d.cli}: auth.keychain is not recorded yet")
    return {}, keychain.get(auth.keychain)


def _write_tmp_file(box: AgentSandbox, path: str, data: bytes) -> None:
    script = 'umask 077; cat > "$1"'
    argv = [*docker.EXEC_AS_AGENT, "-i", box.agent, "sh", "-c", script, "_", path]
    docker.run(argv, input=data)


# Prints "file" for a regular file and "absent" only if nothing can be there: the nearest
# existing parent is a folder this user may search. Anything else (a folder closed to the user, a
# pipe, a dangling link) prints nothing.
_LOOK_SCRIPT = """
[ -f "$1" ] && { echo file; exit 0; }
[ -e "$1" ] || [ -L "$1" ] && exit 3
dir=${1%/*}
while [ -n "$dir" ] && [ ! -e "$dir" ] && [ ! -L "$dir" ]; do dir=${dir%/*}; done
[ -d "$dir" ] && [ -x "$dir" ] && { echo absent; exit 0; }
exit 3
"""


def _read_home_file(box: AgentSandbox, rel: str) -> bytes:
    """A HOME file after the run, empty if there is none, capped at
    ``config.MAX_CREDENTIAL_BYTES`` (CollectError over the cap: a credential that can't be read
    whole can't be redacted, so the run is void). CollectError too unless the container itself
    says the file is there or absent: ``docker exec`` also exits 1 when the container is gone."""
    path = f"/home/agent/{rel}"
    argv = [*docker.EXEC_AS_AGENT, box.agent, "sh", "-c", _LOOK_SCRIPT, "_", path]
    look = docker.run(argv, check=False)
    found = look.stdout.strip() if look.returncode == 0 else b""
    if found == b"absent":
        return b""
    if found != b"file":
        raise collect.CollectError(f"could not look for a HOME file: exit {look.returncode}")
    with tempfile.TemporaryDirectory() as tmp:
        argv = ["docker", *docker.EXEC_AS_AGENT, box.agent, "cat", path]
        dest = collect.stream_to_file(
            argv,
            Path(tmp) / "file",
            max_bytes=config.MAX_CREDENTIAL_BYTES,
            timeout_s=config.DOCKER_TIMEOUT_S,
        )
        return dest.read_bytes()


def _known(blobs: list[bytes], cli: str) -> list[bytes]:
    """The trusted secret values: every form of the injected credentials (never a file the
    agent could write: see ``readback_secret_values``)."""
    known: list[bytes] = []
    for blob in blobs:
        if blob:
            known += secret_values(blob, cli)
    return known


def _harvest_ids(
    injected: list[bytes],
    session: Path | None = None,
    declared: Sequence[str] = (),
    *,
    read_back: Sequence[bytes] = (),
    deadline: float | None = None,
) -> AccountIdHarvest:
    """The account's identifiers, read before anything is redacted: from the injected
    credentials, the credential file read back after the run (``read_back``) and the declared
    session files read back from HOME. Only exact declared files are read: a declared folder
    is not walked, and links and paths that leave the session tree are skipped. Capped
    (``harvest_account_ids``: the read-back file and session files are agent-writable) and
    inside the redaction budget (``deadline``)."""
    files: list[Path] = []
    if session is not None and session.is_dir():
        root = session.resolve()
        for rel in declared:
            path = session / rel
            try:
                inside = path.resolve().is_relative_to(root)
            except (OSError, RuntimeError):
                continue
            if inside and not path.is_symlink() and path.is_file() and path not in files:
                files.append(path)
    return harvest_account_ids(injected, files, read_back=read_back, deadline=deadline)


def _redacted_failure(
    exc: BaseException, known: list[bytes], *, ids: list[bytes] | None = None
) -> SpikeError:
    """A SpikeError whose text is redacted: tree and tar errors quote agent-chosen names."""
    text = Redactor(known, ids=ids or []).redact_text(f"{type(exc).__name__}: {exc}")[0]
    return SpikeError(f"spike run failed: {text}")


DIFF = "agent.diff"


META_ONLY = "the evidence is deleted, only meta.json is kept"
PROXY = "proxy.jsonl"
RELAY = "relay.jsonl"
META = "meta.json"
# The staging folder's top-level entries, all named by the spike: never renamed by redaction
# (a planted value could otherwise move the proxy log or the trajectory out of the record).
FIXED_NAMES = frozenset(
    {"native.ndjson", "stderr.log", PROXY, RELAY, META, DIFF, "session", "exports"}
)

# Every void reason is a fixed code, then fixed text with kinds, counts and fixed limits only:
# never a value, a path or other agent-chosen text, so none can be planted or erased.


def _tally(counts: Counter[str] | dict[str, int]) -> str:
    """``kind xN, ...`` (kinds are the redactor's fixed names: secret, pattern:bearer,
    gitleaks:<rule>, ...), at most 8, sorted."""
    return ", ".join(f"{kind} x{n}" for kind, n in sorted(counts.items())[:8])


def _cap_reason(capped: str) -> str:
    """The void reason for an identifier harvest that went over a cap: which cap, never a
    value."""
    return f"{ACCOUNT_ID_HARVEST_CAPPED}: {capped} in the credential and session files; {META_ONLY}"


def _budget_reason() -> str:
    return (
        f"redaction_budget_exceeded: redaction and scanning took over {REDACTION_BUDGET_S} s; "
        f"{META_ONLY}"
    )


def _limit_reason(exc: RedactionLimitError) -> str:
    """A redaction limit (budget, streaming window, scrub or scan cap): its fixed code and
    message (the limit, never agent text)."""
    if isinstance(exc, RedactionBudgetError):
        return _budget_reason()
    return f"{exc.code}: {exc}; {META_ONLY}"


def _failure_reason(exc: BaseException) -> str:
    """Any other failure while redacting or scanning (an unreadable file, a crashed scanner):
    the exception's class only, since its message may quote agent-chosen names."""
    return f"redaction_failed: {type(exc).__name__} while redacting or scanning; {META_ONLY}"


def _harvest_reasons(harvest: AccountIdHarvest) -> list[str]:
    """Void reasons from the identifier harvest: a cap (then only meta.json is kept) and
    values refused because they could form part of a placeholder (counts only)."""
    reasons = [_cap_reason(harvest.capped)] if harvest.capped is not None else []
    if harvest.rejected:
        n = harvest.rejected
        reasons.append(
            f"account_id_rejected: {n} harvested value{'s' if n > 1 else ''} could form part of "
            f"a redaction placeholder and {'were' if n > 1 else 'was'} ignored"
        )
    if harvest.unmatchable:
        n = harvest.unmatchable
        reasons.append(
            f"account_id_rejected: {n} harvested value{'s' if n > 1 else ''} held U+FFFF or a "
            f"lone surrogate, which cannot be matched safely, and {'were' if n > 1 else 'was'} "
            "ignored"
        )
    return reasons


def _readback_reasons(found: ReadBack) -> list[str]:
    """Void reasons from the credential file read back after the run: a cap (then only
    meta.json is kept) and values ignored because they could not be matched safely."""
    reasons: list[str] = []
    if found.capped is not None:
        reasons.append(
            "readback_secret_capped: the credential file read back after the run went over a "
            f"cap ({found.capped}); {META_ONLY}"
        )
    if found.rejected:
        n = sum(found.rejected.values())
        reasons.append(
            f"readback_secret_rejected: {n} value{'s' if n > 1 else ''} of the credential file "
            f"read back after the run could not be matched safely and "
            f"{'were' if n > 1 else 'was'} ignored ({_tally(found.rejected)})"
        )
    return reasons


def _readback_unreadable_reason() -> str:
    return (
        "readback_unreadable: the credential file read back after the run could not be read "
        f"whole; {META_ONLY}"
    )


def _readback_missing_reason() -> str:
    """The spike wrote the file, so the agent removed or emptied it, and what it held last (a
    rotated credential) is not known. An agent that rotates the credential and then writes
    other content (the original bytes, or anything not empty) is not noticed (a known limit)."""
    return (
        "readback_missing: the credential file written before the run was absent or empty "
        f"after it; {META_ONLY}"
    )


def _proxy_leak_reason(proxy: Path, known: list[bytes]) -> str | None:
    """Why the run keeps meta.json only if the proxy log holds a form of an injected
    credential in any case, separators ignored (``log_holds_secret``): the proxy lower-cases
    and clips the host names an agent chooses, so the redactor cannot match them, and a
    lower-cased hex or base32 form gives the whole credential."""
    if not _regular(proxy):
        return None
    try:
        leak = log_holds_secret(proxy, known, max_bytes=config.MAX_PROXY_LOG_BYTES)
    except Exception as exc:
        name = type(exc).__name__
        return f"proxy_log_unchecked: the proxy log could not be checked ({name}); {META_ONLY}"
    if not leak:
        return None
    return (
        "proxy_log_holds_secret: the proxy log holds a form of an injected credential "
        f"(any case, separators ignored); {META_ONLY}"
    )


def _leftovers_reason(*, meta_only: bool) -> str:
    reason = "agent_cleanup_failed: stopping every agent process could not be confirmed"
    if not meta_only:
        return reason
    return f"{reason}, so the credential file could still change after it was read; {META_ONLY}"


def _proxy_capped_reason(capped: collect.OutputCapped) -> str:
    """Which cap ended the proxy log early: its own, or the one on the proxy's stderr."""
    if capped.stream == "stderr":
        return (
            f"proxy stderr went over its cap of {capped.limit} bytes, so the proxy log may be "
            "cut short, first part kept"
        )
    return f"proxy log went over its cap of {capped.limit} bytes, first part kept"


def _session_reason(code: str) -> str:
    return (
        f"session_tree_refused: the session files could not be collected safely ({code}); "
        f"{META_ONLY}"
    )


def _stopped_reason(result: ExecResult) -> str | None:
    """Why the agent was stopped before its time, if it was."""
    if result.capped == "workspace":
        size, files = config.MAX_WORKSPACE_BYTES / 2**30, config.MAX_WORKSPACE_ENTRIES
        return (
            f"workspace_over_cap: the workspace held more than {size:g} GiB or {files:,} files "
            "while the agent worked, so the agent was stopped, and its change is not kept"
        )
    if result.capped is not None:
        return f"agent {result.capped} went over its cap, agent killed"
    if result.unwritten:
        return (
            "output_not_saved: the agent's output could not be written to this computer's disk, "
            "so the agent was stopped"
        )
    return None


def _refused_reason(exc: collect.UnsafeTreeError) -> str:
    return f"tree_refused: a collected tree was refused ({exc.code})"


class _MetaOnly(Exception):
    """Redaction cannot be shown complete: keep meta.json only, with this fixed reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _read_back(box: AgentSandbox, rel: str) -> bytes | None:
    """The credential file after the run (empty if there is none), or None if it could not be
    read whole: over ``config.MAX_CREDENTIAL_BYTES``, a docker call that failed or stalled, a
    path the agent closed. The agent can cause each, so the run keeps meta.json only."""
    try:
        return _read_home_file(box, rel)
    except (collect.CollectError, subprocess.SubprocessError, OSError):
        return None


def empty(folder: Path) -> None:
    """Delete all that is in it. A link is removed and never followed."""
    for entry in list(folder.iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def _collect_session(container: str, paths: Sequence[str], session: Path) -> str | None:
    """Extract the declared session files into ``session``. Returns None, or the fixed code
    of why the agent-made tree was refused (``UnsafeTreeError.code``, or the collect error):
    then ``session`` is emptied and the run keeps meta.json only."""
    try:
        # The archive (up to MAX_HOME_TAR_BYTES) stays in its file, removed on every path.
        with tempfile.TemporaryDirectory() as tmp:
            archive = collect.home_tar(container, list(paths), Path(tmp) / "home.tar")
            collect.extract_tree(archive, session)
        return None
    except collect.UnsafeTreeError as exc:
        code = exc.code
    except collect.OutputCapped:
        code = "output_capped"
    except collect.CollectError:
        code = "collect_failed"
    except OSError:
        code = "extract_failed"
    except Exception:
        # Defence in depth: any other failure on the agent-made tree keeps meta.json only too.
        code = "unexpected_error"
    empty(session)
    return code


def _record_diff(
    staging: Path,
    base_tar: Path | bytes,
    final_tar: Path | bytes,
    known: list[bytes],
    ids: list[bytes],
    *,
    untrusted: Sequence[bytes] = (),
    deadline: float | None = None,
) -> list[str]:
    """Write agent.diff (streamed from git, never held in memory), or write none and return
    why the run is void: a changed file holds a known secret form, a read-back secret, a
    token-shaped value or an account identifier the base did not (``account_id_in_diff``: the
    diff is dropped, since redacting it would break the patch), the diff or git's memory went
    over its cap, a tree was refused, or the diff failed. Reasons are fixed codes with kinds,
    counts and caps (the exceptions' messages quote agent-chosen names and are not used). The
    scan of the changed files raises RedactionLimitError past ``deadline`` or a cap."""
    try:
        collect.write_diff(
            base_tar, final_tar, staging / DIFF,
            secrets=known, ids=ids, untrusted=untrusted, deadline=deadline,
        )  # fmt: skip
    except RedactionLimitError:
        raise
    except collect.DiffTooLargeError as exc:
        if exc.code == "git_memory_capped":
            return [
                f"git_memory_capped: git went over {collect.GIT_DIFF_MAX_BYTES} bytes of memory "
                "making the diff, which is not kept"
            ]
        return [f"diff_too_large: the diff was over {config.MAX_DIFF_BYTES} bytes and is not kept"]
    except collect.SecretInTreeError as exc:
        reasons = [f"secret_in_diff: changed files hold a secret ({_tally(exc.kinds)})"]
        if exc.id_kinds:
            reasons.append(
                f"{collect.ACCOUNT_ID_IN_DIFF}: changed files hold an account identifier "
                f"({_tally(exc.id_kinds)})"
            )
        return reasons
    except collect.AccountIdInTreeError as exc:
        return [
            f"{collect.ACCOUNT_ID_IN_DIFF}: changed files hold an account identifier "
            f"({_tally(exc.id_kinds)})"
        ]
    except collect.UnsafeTreeError as exc:
        return [_refused_reason(exc)]
    except Exception as exc:
        # Any other failure (gitleaks, git) voids the run too: no diff, the redacted evidence
        # is kept.
        return [f"tree_diff_failed: the tree diff failed ({type(exc).__name__})"]
    return []


def _conclude(
    staging: Path,
    *,
    cli: str,
    fields: frozenset[str],
    before: list[bytes],
    after: bytes | None,
    session_paths: Sequence[str],
    base_tar: Path | bytes | None,
    final_tar: Path | bytes | None,
    meta: dict[str, object],
    reasons: list[str],
    meta_only: bool,
) -> None:
    """Everything after the agent has exited and its output is collected, inside the
    redaction budget (it starts here): the read-back secrets, the identifier harvest, the
    diff, then redaction, the scan and meta.json (``_finish``).

    ``before`` are the injected credentials (trusted); ``after`` is the credential file read
    back after the run (agent-writable: only its ``fields`` are read, within caps; None if it
    could not be read whole). Every failure here that agent input can cause ends with
    meta.json kept and a fixed reason; ``meta_only`` keeps nothing else."""
    deadline = time.monotonic() + REDACTION_BUDGET_S
    reasons = list(reasons)
    known = _known(before, cli)
    untrusted: list[bytes] = []
    ids: list[bytes] = []
    try:
        if after is None:
            reasons.append(_readback_unreadable_reason())
            meta_only = True
        else:
            found = readback_secret_values(after, fields, known)
            untrusted = found.values
            reasons += _readback_reasons(found)
            meta_only = meta_only or found.capped is not None
        harvest = _harvest_ids(
            before, staging / "session", session_paths,
            read_back=[after] if after else [], deadline=deadline,
        )  # fmt: skip
        ids = harvest.ids
        reasons += _harvest_reasons(harvest)
        # A capped harvest makes no diff: an identifier past the cap could not be redacted.
        meta_only = meta_only or harvest.capped is not None
        if not meta_only and base_tar is not None and final_tar is not None:
            reasons += _record_diff(
                staging, base_tar, final_tar, known, ids, untrusted=untrusted, deadline=deadline
            )
    except RedactionLimitError as exc:
        reasons.append(_limit_reason(exc))
        meta_only = True
    except Exception as exc:
        reasons.append(_failure_reason(exc))
        meta_only = True
    finally:
        for tar in (base_tar, final_tar):  # never redacted, scanned or kept
            if isinstance(tar, Path):
                tar.unlink(missing_ok=True)
    meta = {**meta, "void_reason": "; ".join(reasons) or None, "account_ids": len(ids)}
    _finish(staging, meta, known, ids, untrusted=untrusted, meta_only=meta_only, deadline=deadline)


def _finish(
    staging: Path,
    meta: dict[str, object],
    known: list[bytes],
    ids: list[bytes],
    *,
    untrusted: Sequence[bytes] = (),
    meta_only: bool = False,
    deadline: float | None = None,
) -> None:
    """Redact and scan the staging folder (``_redact_and_scan``), then write meta.json, last.

    meta.json is written once, after redaction, and is never redacted by the identifiers or
    read-back values (the agent could plant one to erase a value) and never scanned: its void
    reason is fixed codes, kinds and counts, added as is, and its other values (argv, model:
    the spike's own) pass through a redactor of the injected credentials only.

    With ``meta_only``, and when redaction cannot be shown complete (a limit such as the
    deadline, a value left after redaction, a rename that failed, any other failure while
    redacting), every entry but meta.json is deleted (links unlinked, never followed). Only a
    known secret form of the injected credentials left after redaction (a redactor bug, since
    redaction and the scan share one matcher) deletes the folder and raises SpikeError.

    First, on every path (before anything is redacted or deleted), proxy.jsonl is checked for
    the injected credentials in any case (``_proxy_leak_reason``): a hit keeps meta.json only."""
    reasons: list[str] = []
    leak = _proxy_leak_reason(staging / PROXY, known)
    if leak is not None:
        reasons, meta_only = [leak], True
    if not meta_only:
        try:
            reasons = _redact_and_scan(
                staging, known, ids=ids, untrusted=untrusted, deadline=deadline
            )
        except SpikeError:
            raise
        except RedactionLimitError as exc:
            reasons, meta_only = [_limit_reason(exc)], True
        except _MetaOnly as exc:
            reasons, meta_only = [exc.reason], True
        except Exception as exc:
            reasons, meta_only = [_failure_reason(exc)], True
    if meta_only:
        empty(staging)
    earlier = meta.get("void_reason")
    void = "; ".join([str(earlier)] * bool(earlier) + reasons) or None
    _write_meta(staging, {**_trusted_values(meta, known), "void_reason": void})


def _write_meta(staging: Path, meta: dict[str, object]) -> None:
    (staging / META).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def _trusted_values(meta: dict[str, object], known: list[bytes]) -> dict[str, object]:
    """meta.json's values (the spike's own: argv, model, counts) redacted with the injected
    credentials only, in case one was passed on the command line."""
    redactor = Redactor(known)

    def clean(node: object) -> object:
        if isinstance(node, str):
            return redactor.redact_text(node)[0]
        if isinstance(node, list):
            return [clean(item) for item in node]
        if isinstance(node, dict):
            return {key: clean(value) for key, value in node.items()}
        return node

    return {key: clean(value) for key, value in meta.items() if key != "void_reason"}


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _digest(path: Path) -> str | None:
    """SHA-256 of a regular file (streamed), None if there is none."""
    if not _regular(path):
        return None
    sha = hashlib.sha256()
    with open(path, "rb") as source:
        while chunk := source.read(1 << 20):
            sha.update(chunk)
    return sha.hexdigest()


def _redact_and_scan(
    staging: Path,
    known: list[bytes],
    *,
    ids: list[bytes] | None = None,
    untrusted: Sequence[bytes] = (),
    deadline: float | None = None,
) -> list[str]:
    """Redact the staging folder, scan it, and return void reasons for meta.json.

    Known secret forms (``known``, the injected credentials), read-back secrets
    (``untrusted``) and identifiers (``ids``) are redacted in contents and in file names and
    link targets; none of that voids a run. Other hits (gitleaks rules, token patterns) are
    redacted in place by the scrub and reported as a void reason, so the evidence is kept.

    Any pass that changes proxy.jsonl (the main redaction or the scrub) is told
    (``redaction_touched_proxy_log``): the proxy writes it on the host, and no credential or
    identifier belongs in it, so a change means planted values. The agent picks the hosts that
    it asks for, so a campaign makes nothing of that alone (``campaign/ending.py``). A name or
    link target too long once redacted becomes the bare placeholder (told too).

    Raises _MetaOnly (the caller keeps meta.json only) when anything but a known secret form
    is left after the scrub or an entry cannot be renamed, RedactionLimitError past
    ``deadline`` or a cap, and SpikeError (after deleting the folder) when a known secret form
    is left: redaction and the scan share one matcher, so that is a redactor bug.

    ``agent.diff`` gets the known secret forms only: ``write_diff`` already compared every
    token-shaped value and account identifier in the changed files with the base, so a repo
    fixture, or an identifier the public base holds, in a context or moved line stays byte for
    byte and the diff still applies.
    """
    ids = ids or []
    diff, proxy = staging / DIFF, staging / PROXY
    exempt = frozenset({DIFF})
    proxy_before = _digest(proxy)
    redactor = Redactor(known, ids=ids, untrusted=untrusted, deadline=deadline)
    redactor.redact_tree(staging, skip=frozenset({diff, proxy}))
    touched = redactor.redact_file(proxy) if _regular(proxy) else 0
    reasons: list[str] = []
    keep = exempt | FIXED_NAMES
    try:
        secret_names = redact_secret_names(
            staging, known, untrusted=untrusted, exempt=keep, deadline=deadline
        )
    except OSError:
        raise _MetaOnly(_rename_failed("secret", "a secret")) from None
    try:
        id_names = redact_id_names(staging, ids, exempt=keep, deadline=deadline)
    except OSError:
        raise _MetaOnly(_rename_failed("account_id", "an account identifier")) from None
    reasons += _shortened("secret", secret_names) + _shortened("account_id", id_names)
    patch = Redactor(known, patterns=False, untrusted=untrusted, deadline=deadline)
    if _regular(diff) and patch.redact_file(diff):
        reasons.append(f"{DIFF} held a known secret form, redacted (it may no longer apply)")
    found, left = scrub_tree(
        staging, known, ids=ids, untrusted=untrusted, exempt=exempt, keep_names=FIXED_NAMES,
        deadline=deadline,
    )  # fmt: skip
    if any(f.kind in KNOWN_KINDS for f in left):
        shutil.rmtree(staging)
        counts = Counter(f.kind for f in left if f.kind in KNOWN_KINDS)
        what = f"secret scan failed after redaction ({_tally(counts)}); output deleted"
        raise KeyLeftError(what)
    # Compared before anything left can end the run, so a meta-only reason never hides it.
    proxy_reasons: list[str] = []
    if _digest(proxy) != proxy_before:
        what = f"{touched} replacement{'s' if touched > 1 else ''}" if touched else "the scrub"
        proxy_reasons = [f"redaction_touched_proxy_log: redaction changed the proxy log ({what})"]
    if left:
        raise _MetaOnly("; ".join([*proxy_reasons, _left_reason(left)]))
    reasons[:0] = proxy_reasons
    if found:
        reasons.append(_residue_reason(found))
    return reasons


def _rename_failed(what: str, noun: str) -> str:
    return f"{what}_rename_failed: an entry holding {noun} could not be renamed; {META_ONLY}"


def _shortened(what: str, n: int) -> list[str]:
    if not n:
        return []
    many = n > 1
    return [
        f"{what}_name_shortened: {n} name{'s' if many else ''} or link "
        f"target{'s' if many else ''} too long once redacted {'were' if many else 'was'} "
        "replaced by the bare placeholder"
    ]


def _left_reason(left: list[Finding]) -> str:
    """Why the run keeps meta.json only: what was left after the scrub, kinds and counts."""
    counts = Counter(f.kind for f in left)
    if any(kind in READBACK_KINDS for kind in counts):
        code, what = "readback_secret_survived_redaction", "a read-back secret was left"
    elif any(kind in ID_KINDS for kind in counts):
        code, what = "account_id_survived_redaction", "an account identifier was left"
    else:
        code, what = "scrub_incomplete", "token-shaped text could not be redacted"
    if code != "scrub_incomplete":
        what += " after redaction"
    return f"{code}: {what} ({_tally(counts)}); {META_ONLY}"


def _residue_reason(found: list[Finding]) -> str:
    """One reason for every hit redacted in place: per top-level entry of the staging folder
    (names the spike chose; anything else is "other"), each kind and its count. Never a value
    or an agent-chosen name."""
    per: dict[str, Counter[str]] = {}
    for f in found:
        top = f.path.split("/", 1)[0]
        per.setdefault(top if top in FIXED_NAMES else "other", Counter())[f.kind] += 1
    parts = [f"{top} ({_tally(kinds)})" for top, kinds in sorted(per.items())]
    return f"token-shaped text left after redaction was redacted in place: {'; '.join(parts)}"


# Why no export ran, for meta.json ("exports_skipped"): fixed text, never the agent's.
SESSION_ID_REJECTED = (
    "session_id_rejected: the first session id in the agent's output is not 1-128 characters "
    "of [A-Za-z0-9._:-] starting with no '-', so no export ran"
)


def _exports(box: AgentSandbox, adapter: AgentAdapter, native: Path, exports: Path) -> str | None:
    """Run the adapter's export commands into ``exports``. They are read from agent stdout, so
    nothing that stdout holds ends the run here: returns None, or why no export ran (fixed
    text, for meta.json)."""
    try:
        commands = adapter.export_cmds(native)
    except SessionIdRejected:
        return SESSION_ID_REJECTED
    except Exception as exc:
        # Defence in depth, as for the session files: any other failure on agent stdout.
        return (
            "export_cmds_failed: the export commands could not be read from the agent's output "
            f"({type(exc).__name__})"
        )
    _run_exports(box, commands, exports)
    return None


def _run_exports(box: AgentSandbox, commands: list[list[str]], exports: Path) -> None:
    """Run each command in the agent container. It runs with the HOME the agent left, so what
    it leaves running is killed before anything else is collected, as after the agent."""
    for index, command in enumerate(commands):
        try:
            collect.stream_to_file(
                ["docker", *docker.EXEC_AS_AGENT, "-w", WORKSPACE, box.agent, *command],
                exports / f"{index}.out",
                max_bytes=config.MAX_EXPORT_BYTES,
                timeout_s=EXPORT_TIMEOUT_S,
            )
        except collect.CollectError as exc:
            (exports / f"{index}.err").write_text(f"{exc}\n", encoding="utf-8")
        except (OSError, ValueError) as exc:
            # An argument the system cannot pass (a NUL, or one over its size limit) fails
            # before the command runs: recorded like any failed export, in fixed text.
            errno = f", errno {exc.errno}" if isinstance(exc, OSError) and exc.errno else ""
            (exports / f"{index}.err").write_text(
                "export_failed: the export command could not be started "
                f"({type(exc).__name__}{errno})\n",
                encoding="utf-8",
            )
        box.kill_leftovers()


@dataclass
class _Collected:
    """What was collected after the agent exited. ``reasons`` are every reason the run is void,
    in the order found: a later one never hides an earlier."""

    reasons: list[str] = field(default_factory=list)
    meta_only: bool = False
    after: bytes | None = b""
    final_tar: Path | None = None
    exports_skipped: str | None = None
    proxy_log_capped: bool = False
    relay: RelayLog | None = None  # None too if it is not whole


def _collect(
    box: AgentSandbox,
    plan: Plan,
    d: AgentDecision,
    staging: Path,
    *,
    credential_written: bool,
    workspace: bool,
) -> _Collected:
    """Collect everything the run left, once the agent has exited, and remove the sandbox.
    ``credential_written``: the harness put the credential file there, so it must still be.
    ``workspace``: False if it is over its cap. Then it is removed.
    Never raises: the agent can make any step here fail or stall, so a failure is a void
    reason and the run is kept."""
    got = _Collected()
    try:
        _collect_into(got, box, plan, d, staging, credential_written, workspace)
    except Exception as exc:
        # Defence in depth: each step handles the failures it is known to have.
        got.reasons.append(
            f"collection_failed: {type(exc).__name__} while collecting the run; {META_ONLY}"
        )
        got.meta_only = True
    return got


def _collect_into(
    got: _Collected,
    box: AgentSandbox,
    plan: Plan,
    d: AgentDecision,
    staging: Path,
    credential_written: bool,
    workspace: bool,
) -> None:
    # Before all else. The relay ends by itself soon after the run's time is over, and that is a
    # fault of ours: an agent must not get there by making its files slow to collect.
    if box.relay is not None:
        got.relay = _relay_log(box, staging / RELAY)
    exports = staging / "exports"
    exports.mkdir()
    got.exports_skipped = _exports(box, plan.adapter, staging / "native.ndjson", exports)
    if box.leftovers:
        # What still runs could rotate a credential file after it is read back.
        got.meta_only = d.auth.file_rel is not None
        got.reasons.append(_leftovers_reason(meta_only=got.meta_only))
    session = staging / "session"
    session.mkdir()
    refused = _collect_session(box.agent, d.session_paths, session)
    if d.auth.file_rel is not None:
        got.after = _read_back(box, d.auth.file_rel)
        if credential_written and got.after is not None and not got.after.strip():
            got.reasons.append(_readback_missing_reason())
            got.meta_only = True
    # The agent container goes first, so that nothing can reach the proxy any more. Then the
    # proxy is stopped: it logs a connection when it closes, which the far end may never do.
    if not box.remove_agent():
        got.reasons.append(
            "sandbox_not_removed: the agent container could not be removed, so the workspace and "
            "the proxy log may have changed while they were collected"
        )
    if not box.stop_proxy():
        got.reasons.append(
            "proxy_not_stopped: the proxy did not stop cleanly, so connections may be missing "
            "from its log"
        )
    try:
        capped = box.save_proxy_log(staging / PROXY)
    except (collect.CollectError, OSError) as exc:
        # Unread, the log cannot be checked for the injected credentials (``_finish``).
        got.reasons.append(
            f"proxy_log_unreadable: the proxy log could not be read ({type(exc).__name__}); "
            f"{META_ONLY}"
        )
        got.meta_only = True
    else:
        if capped is not None:
            got.proxy_log_capped = capped.stream == "stdout"
            got.reasons.append(_proxy_capped_reason(capped))
    if got.relay is not None and got.relay.by_itself:
        got.reasons.append(
            "relay_ended: the relay reached the end of its time before the run did, as after "
            "a long sleep of the computer, so the agent lost its model"
        )
    elif box.relay is not None and got.relay is None:
        got.reasons.append(
            "relay_log_incomplete: the relay did not stop cleanly or a line of its log is "
            "damaged, so requests may be missing from it"
        )
    box.stop()
    if not workspace:  # what is written from here on may need the room
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            docker.volume_rm(box.volume)
    if refused is not None:
        got.reasons.append(_session_reason(refused))
        got.meta_only = True
        return
    if not workspace:
        return
    try:
        got.final_tar = collect.tar_workspace(
            box.volume, box.image, plan.ignore_globs, staging / "final.tar"
        )
    except collect.OutputCapped as capped:
        # A limit that the agent ran into, and no fault of ours. There is no diff either way.
        got.reasons.append(
            f"workspace_too_large: the final workspace was over {capped.limit} bytes and is not "
            "kept"
        )
    except collect.UnsafeTreeError as exc:
        got.reasons.append(_refused_reason(exc))
    except (collect.CollectError, OSError) as exc:
        got.reasons.append(
            f"tree_unreadable: the final workspace could not be collected ({type(exc).__name__})"
        )


def _relay_log(box: AgentSandbox, dest: Path) -> RelayLog | None:
    """Stop the relay and read its log, if it is whole. What there is of it is kept anyway."""
    stopped = box.stop_relay()
    try:
        capped = box.save_relay_log(dest)
        log = read_relay_log(dest.read_text("utf-8", "replace"))
    except (collect.CollectError, OSError):
        return None
    return log if stopped and capped is None and log.whole else None


def _relay_summary(log: RelayLog | None) -> dict[str, object] | None:
    if log is None:
        return None
    input_tokens, output_tokens = log.used
    return {
        "requests": len(log.entries),
        "unlogged": log.unlogged,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "estimated": log.estimated,
        "held_ms": log.held_ms,
        "ended_by": log.ended_by,
    }


@contextmanager
def _undisturbed() -> Iterator[None]:
    """Ignore the signals that end the program for the block. Only the main thread can set
    them, and only there are they delivered: elsewhere the block runs as it is."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    signals = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
    before = {each: signal.signal(each, signal.SIG_IGN) for each in signals}
    try:
        yield
    finally:
        for each, handler in before.items():
            signal.signal(each, handler)


def _remove(box: AgentSandbox, *, ended: bool) -> None:
    """Remove everything the run started. A failure is printed, not raised: it would hide a run
    already kept, or the error that ended it. What is still there is named: a container may hold
    the run's credentials in its environment, the workspace volume unredacted output."""
    problems: list[str] = []
    try:
        box.stop()
    except Exception as exc:
        problems.append(f"stopping the sandbox failed ({type(exc).__name__})")
    try:
        left = docker.rm_by_label(box.run_id)
        if left:
            problems.append(f"still there: {', '.join(left)}")
    except Exception as exc:
        problems.append(f"removal by label failed ({type(exc).__name__})")
    if not problems:
        # A run that did not get to its end may have left docker still creating what it was
        # asked for, so the next start looks once more.
        if ended:
            leftovers.forget(box.run_id)
        return
    with contextlib.suppress(OSError):  # the terminal may be closed
        print(
            f"warning: could not remove everything of {box.run_id}: {'; '.join(problems)}. "
            "A container may hold its credentials, a volume unredacted output. Find them with "
            f"docker ps -a, docker network ls and docker volume ls, each with "
            f"--filter label=tryout.run={box.run_id}, and remove them.",
            file=sys.stderr,
        )


def _record_interrupted(staging: Path, meta: dict[str, object], known: list[bytes]) -> None:
    """Ctrl-C while a run is collected: nothing in ``staging`` is known to be redacted, so only
    meta.json is kept, void."""
    empty(staging)
    reason = f"interrupted: collecting the run was interrupted before it finished; {META_ONLY}"
    _write_meta(staging, {**_trusted_values(meta, known), "void_reason": reason})


def run_spike(
    cli: str,
    prompt: Prompt,
    egress_mode: EgressMode,
    record: bool,
    model: str | None = None,
    secret_override: dict[str, str] | None = None,
    *,
    fixtures_root: Path | None = None,
) -> Path:
    """Run ``cli`` once on the toy repo. Returns the fixture folder (``record``) or the
    redacted staging folder. Refuses to start without gitleaks: every run is scanned with it,
    so without it every run would end void."""
    if shutil.which("gitleaks") is None:
        raise SpikeError("gitleaks is not installed: every run is scanned with it, so none starts")
    adapter: AgentAdapter = get_adapter(cli)
    d = adapter.decision()
    if d.mode == "excluded":
        raise SpikeError(f"{cli} is excluded: {d.reason}")
    if d.auth.kind == "file" and not adapter.secret_fields:
        # The credential file is read back after the run, agent-writable: without the list of
        # its secret fields no value of it could be taken safely.
        raise SpikeError(f"{cli} reads a credential file back but declares no secret fields")
    cfg = _config(cli, model)
    setup = _relay(cfg, secret_override)
    run_id = f"spike-{cli.replace('_', '-')}-{prompt}-{secrets.token_hex(3)}"
    plan = partial(_plan, adapter, cfg, prompt, egress_mode, secret_override, run_id, setup)
    leftovers.sweep()
    with leftovers.held(run_id):
        if setup is None or secret_override is not None:  # a test's credential: not booked
            staging = run_once(plan(), allowance.Use())
        else:
            try:
                with allowance.booked(run_id, setup.limits) as use:
                    staging = run_once(plan(), use)
            except allowance.NoRoom as exc:
                leftovers.forget(run_id)
                raise SpikeError(str(exc)) from None
    if not record:
        return staging
    root = fixtures_root if fixtures_root is not None else config.REPO_ROOT / FIXTURES
    return _to_fixture(staging, root / cli / d.version / prompt)


def _to_fixture(staging: Path, target: Path) -> Path:
    """Move what is kept of a run to the place of its fixture."""
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    # agent.diff is absent when the tree is void; a capped harvest leaves meta.json only.
    for name in RECORDED:
        if (staging / name).exists():
            shutil.copy2(staging / name, target / name)
    for name in ("session", "exports"):
        if (staging / name).is_dir():
            shutil.copytree(staging / name, target / name)
    shutil.rmtree(staging)
    return target


def _plan(
    adapter: AgentAdapter,
    cfg: AgentConfig,
    prompt: Prompt,
    egress_mode: EgressMode,
    secret_override: dict[str, str] | None,
    run_id: str,
    setup: RelaySetup | None,
) -> Plan:
    """A run on the toy repository."""
    d = adapter.decision()
    text = (config.REPO_ROOT / PROMPTS_DIR / f"{prompt}.md").read_text(encoding="utf-8")
    secret_env, cred_file = _credentials(d, secret_override)
    image = toy.toy_image()
    return Plan(
        run_id=run_id,
        adapter=adapter,
        cfg=cfg,
        prompt=text,
        egress_mode=egress_mode,
        image=image,
        fill=lambda volume: populate(volume, toy.TOY_REPO, toy.toy_mirror(), [], image, {}),
        ignore_globs=IGNORE_GLOBS,
        timeout_s=AGENT_TIMEOUT_S,
        env=dict(d.env),
        secret_env=secret_env,
        cred_file=cred_file,
        relay=setup,
    )


def run_once(plan: Plan, use: allowance.Use) -> Path:
    """One run, from its sandbox to its redacted staging folder, which is returned. ``use`` is
    told what the run used of the allowance, once that is known."""
    adapter, cfg, run_id, prompt_text = plan.adapter, plan.cfg, plan.run_id, plan.prompt
    cred_file, setup = plan.cred_file, plan.relay
    d = adapter.decision()
    cli = adapter.name
    before = [v.encode() for v in plan.secret_env.values()] + ([cred_file] if cred_file else [])
    if setup is not None:  # the agent never has it: should it get out all the same, it is redacted
        before.append(json.dumps(asdict(setup.credential)).encode())
    harvest = _harvest_ids(before)
    ids = harvest.ids

    staging = config.STAGING / run_id
    staging.mkdir(parents=True)
    volume = f"tryout-ws-{run_id}"
    box = AgentSandbox(
        run_id=run_id,
        image=plan.image,
        cli_path=adapter.cli_path(),
        cli_mount=adapter.cli_mount,
        volume=volume,
        allow=frozenset(d.allow_hosts),
        egress_mode=plan.egress_mode,
        egress=d.egress,
        env=plan.env,
        secret_env=plan.secret_env,
        mounts=adapter.mounts(),
        relay=setup,
    )
    recorded = False  # an interrupted run whose void meta.json is written
    ended = False
    try:
        docker.volume_create(volume, labels={"tryout.run": run_id})
        plan.fill(volume)
        base_tar = collect.tar_workspace(
            volume, plan.image, plan.ignore_globs, staging / "base.tar"
        )
        box.start()
        for rel, data in adapter.home_files(cfg).items():
            box.write_home_file(rel, data)
        if cred_file is not None and d.auth.file_rel is not None:
            box.write_home_file(d.auth.file_rel, cred_file)
        argv = adapter.argv(cfg, prompt_text)
        stdin = prompt_text.encode() if adapter.prompt_via == "stdin" else None
        if adapter.prompt_via == "file":
            _write_tmp_file(box, "/tmp/prompt.md", prompt_text.encode())  # noqa: S108
        with (  # no buffer: a write that fails is known at once, and not only when a file is closed
            open(staging / "native.ndjson", "wb", buffering=0) as out,
            open(staging / "stderr.log", "wb", buffering=0) as err,
        ):
            use.unknown()
            result = box.exec_agent(argv, out, err, stdin, timeout_s=plan.timeout_s)
        shown = [a for a in argv if not (adapter.prompt_via == "arg" and a == prompt_text)]
        meta: dict[str, object] = {
            "argv_without_prompt": shown,
            "exit": result.exit_code,
            "wall_s": result.wall_s,
            "timed_out": result.timed_out,
            "oom": result.oom,
            "capped": result.capped,
            "unwritten": result.unwritten,
            "disk_full": result.disk_full,
            "proxy_log_capped": None,  # both known once collected
            "exports_skipped": None,
            "model": cfg.model,
            "relay": None,
        }
        # Inside the try: a harness failure while concluding purges staging too. Failures that
        # agent input can cause end inside _conclude, with meta.json kept.
        try:
            written = cred_file is not None and d.auth.file_rel is not None
            got = _collect(
                box, plan, d, staging, credential_written=written,
                workspace=result.capped != "workspace",
            )  # fmt: skip
            meta["proxy_log_capped"] = got.proxy_log_capped
            meta["exports_skipped"] = got.exports_skipped
            meta["relay"] = _relay_summary(got.relay)
            if got.relay is not None:
                use.tokens = got.relay.used
            reasons = got.reasons
            if (stopped := _stopped_reason(result)) is not None:
                reasons.insert(0, stopped)
            _conclude(
                staging, cli=cli, fields=adapter.secret_fields, before=before, after=got.after,
                session_paths=d.session_paths, base_tar=base_tar, final_tar=got.final_tar,
                meta=meta, reasons=reasons, meta_only=got.meta_only,
            )  # fmt: skip
        except KeyboardInterrupt:
            _record_interrupted(staging, meta, _known(before, cli))
            recorded = True
            raise
        finally:
            base_tar.unlink(missing_ok=True)
            (staging / "final.tar").unlink(missing_ok=True)
        ended = True
    except SpikeError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    except Exception as exc:
        # Unredacted output never outlives a failed run, and the error text is redacted.
        shutil.rmtree(staging, ignore_errors=True)
        raise _redacted_failure(exc, _known(before, cli), ids=ids) from None
    except BaseException:
        if not recorded:
            shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        # Another signal to end must not cut the removal short.
        with _undisturbed():
            _remove(box, ended=ended)

    return staging
