"""The spike: run one agent once on the toy repo in the sandbox and record what it did.

Raw output lands in ``STAGING/<run_id>/``. It is redacted (every injected credential,
read before and after the run, the account identifiers found in those credentials and in the
session files, plus token patterns) and scanned before anything else reads it. With
``record``, the redacted copy is written as a CLI fixture.
"""

from __future__ import annotations

import json
import secrets
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from tryout import config
from tryout.agents.base import AgentAdapter, AgentDecision, get_adapter
from tryout.sandbox import collect, docker, toy
from tryout.sandbox.container import AgentSandbox
from tryout.sandbox.workspace import populate
from tryout.schema import AgentConfig
from tryout.secrets import keychain
from tryout.secrets.redact import (
    ACCOUNT_ID_HARVEST_CAPPED,
    ID_KINDS,
    AccountIdHarvest,
    Finding,
    RedactionBudgetError,
    Redactor,
    harvest_account_ids,
    redact_id_names,
    scrub_tree,
    secret_values,
)

Prompt = Literal["trivial", "web", "curl"]
EgressMode = Literal["log-only", "enforce"]
PROMPTS_DIR = Path("spike") / "prompts"
FIXTURES = Path("tests") / "fixtures" / "cli"
AGENT_TIMEOUT_S = 1800
# Wall-clock budget for redacting and scanning one run (the diff scan included). Past it the
# run keeps meta.json only: redaction can no longer be shown complete.
REDACTION_BUDGET_S = 300
EXPORT_TIMEOUT_S = 120.0
DEFAULT_MODELS = {
    "claude_code": ("sonnet", "high"),
    "opencode": ("opencode/deepseek-v4.1-flash-free", None),
    "fake": ("noop", None),
}
RECORDED = ("native.ndjson", "stderr.log", "proxy.jsonl", "meta.json", "agent.diff")


class SpikeError(RuntimeError):
    """The spike could not run, or its output failed the secret scan."""


def _config(cli: str, model: str | None) -> AgentConfig:
    default_model, effort = DEFAULT_MODELS.get(cli, (None, None))
    chosen = model or default_model
    if chosen is None:
        raise SpikeError(f"{cli} needs --model (take it from the CLI's own model list)")
    return AgentConfig(
        id=f"spike-{cli}",
        agent=cli,  # type: ignore[arg-type]
        model=chosen,
        effort=effort,
        max_budget_usd=None,
        max_turns=None,
        extra_args=[],
    )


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
    docker.run(["exec", "-i", box.agent, "sh", "-c", script, "_", path], input=data)


def _read_home_file(box: AgentSandbox, rel: str) -> bytes:
    """A HOME file after the run, capped at ``config.MAX_CREDENTIAL_BYTES`` (CollectError over
    the cap: a credential that can't be read whole can't be redacted, so the run is void)."""
    path = f"/home/agent/{rel}"
    if docker.run(["exec", box.agent, "test", "-f", path], check=False).returncode != 0:
        return b""
    with tempfile.TemporaryDirectory() as tmp:
        argv = ["docker", "exec", box.agent, "cat", path]
        dest = collect.stream_to_file(
            argv,
            Path(tmp) / "file",
            max_bytes=config.MAX_CREDENTIAL_BYTES,
            timeout_s=config.DOCKER_TIMEOUT_S,
        )
        return dest.read_bytes()


def _known(blobs: list[bytes], cli: str) -> list[bytes]:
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
) -> AccountIdHarvest:
    """The account's identifiers, read before anything is redacted: from the injected
    credentials, the credential file read back after the run (``read_back``) and the declared
    session files read back from HOME. Only exact declared files are read: a declared folder
    is not walked, and links and paths that leave the session tree are skipped. Capped
    (``harvest_account_ids``: the read-back file and session files are agent-writable)."""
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
    return harvest_account_ids(injected, files, read_back=read_back)


def _redacted_failure(
    exc: BaseException, known: list[bytes], *, ids: list[bytes] | None = None
) -> SpikeError:
    """A SpikeError whose text is redacted: tree and tar errors quote agent-chosen names."""
    text = Redactor(known, ids=ids or []).redact_text(f"{type(exc).__name__}: {exc}")[0]
    return SpikeError(f"spike run failed: {text}")


DIFF = "agent.diff"


META_ONLY = "the evidence is deleted, only meta.json is kept"
PROXY = "proxy.jsonl"
META = "meta.json"


def _cap_reason(capped: str) -> str:
    """The void reason for an identifier harvest that went over a cap: which cap, never a
    value."""
    return f"{ACCOUNT_ID_HARVEST_CAPPED}: {capped} in the credential and session files; {META_ONLY}"


def _budget_reason() -> str:
    return (
        f"redaction_budget_exceeded: redaction and scanning took over {REDACTION_BUDGET_S} s; "
        f"{META_ONLY}"
    )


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
    return reasons


class _MetaOnly(Exception):
    """Redaction cannot be shown complete: keep meta.json only, with this fixed reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _record_diff(
    staging: Path,
    base_tar: Path | bytes,
    final_tar: Path | bytes,
    known: list[bytes],
    ids: list[bytes],
    *,
    deadline: float | None = None,
) -> list[str]:
    """Write agent.diff, or write none and return why the run is void: a changed file holds a
    known secret form, a token-shaped value or an account identifier the base did not
    (``account_id_in_diff``: the diff is dropped, since redacting it would break the patch),
    or the diff failed. Reasons are redacted (they may quote file names). The scan of the
    changed files raises RedactionBudgetError past ``deadline``."""
    redact = Redactor(known, ids=ids).redact_text
    try:
        diff = collect.diff_trees(base_tar, final_tar, secrets=known, ids=ids, deadline=deadline)
    except RedactionBudgetError:
        raise
    except (collect.UnsafeTreeError, collect.CollectError) as exc:
        return [redact(f"{exc}")[0]]
    except Exception as exc:
        # Any other failure (gitleaks, git) voids the run too: no diff, the redacted evidence
        # is kept. A broken scanner fails the staging scan as well, and then the run is
        # deleted (nothing unscanned is kept).
        return [f"tree diff failed: {redact(f'{type(exc).__name__}: {exc}')[0]}"]
    (staging / DIFF).write_bytes(diff.encode("utf-8", "surrogateescape"))
    return []


def _finish(
    staging: Path,
    meta: dict[str, object],
    known: list[bytes],
    ids: list[bytes],
    *,
    meta_only: bool = False,
    deadline: float | None = None,
) -> None:
    """Write meta.json, then redact and scan the staging folder (``_redact_and_scan``) and add
    its void reasons to meta.json.

    With ``meta_only`` (a capped identifier harvest, or a diff scan past the budget), and when
    redaction cannot be shown complete (past ``deadline``, an identifier left after
    redaction, a rename that failed), only meta.json is kept: every other entry is deleted
    (links unlinked, never followed), then meta.json is written with its fixed reasons and
    counts and redacted and scanned on its own, with no deadline."""
    if not meta_only:
        _write_meta(staging, meta)
        try:
            _add_void_reasons(
                staging / META, _redact_and_scan(staging, known, ids=ids, deadline=deadline)
            )
            return
        except RedactionBudgetError:
            reason = _budget_reason()
        except _MetaOnly as exc:
            reason = exc.reason
        earlier = meta.get("void_reason")
        meta = {**meta, "void_reason": f"{earlier}; {reason}" if earlier else reason}
    for entry in list(staging.iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    _write_meta(staging, meta)
    try:
        _add_void_reasons(staging / META, _redact_and_scan(staging, known, ids=ids))
    except _MetaOnly as exc:
        shutil.rmtree(staging)
        raise SpikeError(f"meta.json could not be kept: {exc.reason}; output deleted") from None


def _write_meta(staging: Path, meta: dict[str, object]) -> None:
    (staging / META).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def _redact_meta(path: Path, redactor: Redactor) -> None:
    """Redact meta.json value by value (keys are fixed), so a planted value cannot break its
    JSON or empty its void reason; a file that does not parse is redacted as text."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        redactor.redact_file(path)
        return

    def clean(node: object) -> object:
        if isinstance(node, str):
            return redactor.redact_text(node)[0]
        if isinstance(node, list):
            return [clean(item) for item in node]
        if isinstance(node, dict):
            return {key: clean(value) for key, value in node.items()}
        return node

    path.write_text(json.dumps(clean(doc), indent=2) + "\n", encoding="utf-8")


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _redact_and_scan(
    staging: Path,
    known: list[bytes],
    *,
    ids: list[bytes] | None = None,
    deadline: float | None = None,
) -> list[str]:
    """Redact the staging folder, scan it, and return void reasons for meta.json.

    A known secret form (an injected credential, its encodings or prefix) that survives
    redaction deletes the folder and raises SpikeError. Identifiers (``ids``) are redacted in
    contents and in file names and link targets, like the known forms, which do not void a
    run either. Other hits (gitleaks rules, token patterns) are redacted in place and
    reported as a void reason, so the evidence is kept.

    Raises _MetaOnly (the caller keeps meta.json only) when an identifier survives redaction
    or an entry holding one cannot be renamed, and RedactionBudgetError past ``deadline``.
    Void reasons: redaction changed proxy.jsonl (a host-written log no real identifier or
    credential belongs in, so a change means planted values), or a name or link target was
    too long once redacted and became the bare placeholder. meta.json is redacted value by
    value.

    ``agent.diff`` gets the known secret forms only: ``diff_trees`` already compared every
    token-shaped value and account identifier in the changed files with the base, so a repo
    fixture, or an identifier the public base holds, in a context or moved line stays byte for
    byte and the diff still applies.
    """
    ids = ids or []
    diff, proxy, meta = staging / DIFF, staging / PROXY, staging / META
    exempt = frozenset({DIFF})
    redactor = Redactor(known, ids=ids, deadline=deadline)
    redactor.redact_tree(staging, skip=frozenset({diff, proxy, meta}))
    reasons: list[str] = []
    if _regular(proxy) and (n := redactor.redact_file(proxy)):
        reasons.append(f"redaction_touched_proxy_log: redaction changed the proxy log ({n} "
                       f"replacement{'s' if n > 1 else ''})")  # fmt: skip
    if _regular(meta):
        _redact_meta(meta, redactor)
    try:
        shortened = redact_id_names(staging, ids, exempt=exempt, deadline=deadline)
    except OSError:
        raise _MetaOnly(
            "account_id_rename_failed: an entry holding an account identifier could not be "
            f"renamed; {META_ONLY}"
        ) from None
    if shortened:
        many = shortened > 1
        reasons.append(
            f"account_id_name_shortened: {shortened} name{'s' if many else ''} or link "
            f"target{'s' if many else ''} too long once redacted {'were' if many else 'was'} "
            "replaced by the bare placeholder"
        )
    if _regular(diff) and Redactor(known, patterns=False, deadline=deadline).redact_file(diff):
        reasons.append(f"{DIFF} held a known secret form, redacted (it may no longer apply)")
    found, left = scrub_tree(
        staging, known, ids=ids, exempt=exempt, ids_exempt=frozenset({META}), deadline=deadline
    )
    if left and all(f.kind in ID_KINDS for f in left):
        counts = Counter(f.kind for f in left)
        tally = ", ".join(f"{kind} x{n}" for kind, n in sorted(counts.items()))
        raise _MetaOnly(
            f"account_id_survived_redaction: an account identifier was left after redaction "
            f"({tally}); {META_ONLY}"
        )
    if left:
        shutil.rmtree(staging)
        where = ", ".join(f"{f.path}:{f.line}:{f.kind}" for f in left[:5])
        raise SpikeError(f"secret scan failed after redaction ({where}); output deleted")
    if found:
        reasons.append(_residue_reason(found))
    return reasons


def _residue_reason(found: list[Finding]) -> str:
    """One reason for every hit redacted in place: per top-level entry of the staging folder
    (names the spike chose), each kind and its count. Never a value or an agent-chosen name."""
    per: dict[str, Counter[str]] = {}
    for f in found:
        per.setdefault(f.path.split("/", 1)[0], Counter())[f.kind] += 1
    parts = [
        f"{top} ({', '.join(f'{kind} x{n}' for kind, n in sorted(kinds.items())[:5])})"
        for top, kinds in sorted(per.items())
    ]
    return f"token-shaped text left after redaction was redacted in place: {'; '.join(parts)}"


def _add_void_reasons(meta_path: Path, extra: list[str]) -> None:
    """Append reasons to the redacted meta.json (rewritten from disk, not from memory)."""
    if not extra or not meta_path.is_file():
        return
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except ValueError:
        # A line the scrub replaced whole: keep the run, say so, keep these reasons.
        meta = {"void_reason": None, "meta": "unreadable after redaction"}
    meta["void_reason"] = "; ".join([r for r in [meta.get("void_reason")] if r] + extra)
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def _run_exports(box: AgentSandbox, commands: list[list[str]], exports: Path) -> None:
    for index, command in enumerate(commands):
        try:
            collect.stream_to_file(
                ["docker", "exec", box.agent, *command],
                exports / f"{index}.out",
                max_bytes=config.MAX_EXPORT_BYTES,
                timeout_s=EXPORT_TIMEOUT_S,
            )
        except collect.CollectError as exc:
            (exports / f"{index}.err").write_text(f"{exc}\n", encoding="utf-8")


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
    redacted staging folder."""
    adapter: AgentAdapter = get_adapter(cli)
    d = adapter.decision()
    if d.mode == "excluded":
        raise SpikeError(f"{cli} is excluded: {d.reason}")
    cfg = _config(cli, model)
    prompt_text = (config.REPO_ROOT / PROMPTS_DIR / f"{prompt}.md").read_text(encoding="utf-8")
    secret_env, cred_file = _credentials(d, secret_override)
    before = [v.encode() for v in secret_env.values()] + ([cred_file] if cred_file else [])
    harvest = _harvest_ids(before)
    ids = harvest.ids

    run_id = f"spike-{cli.replace('_', '-')}-{prompt}-{secrets.token_hex(3)}"
    staging = config.STAGING / run_id
    staging.mkdir(parents=True)
    volume = f"tryout-ws-{run_id}"
    image = toy.toy_image()
    box = AgentSandbox(
        run_id=run_id,
        image=image,
        cli_path=adapter.cli_path(),
        cli_mount=adapter.cli_mount,
        volume=volume,
        allow=frozenset(d.allow_hosts),
        egress_mode=egress_mode,
        egress=d.egress,
        env=dict(d.env),
        secret_env=secret_env,
    )
    after: list[bytes] = []
    try:
        docker.volume_create(volume, labels={"tryout.run": run_id})
        populate(volume, toy.TOY_REPO, toy.toy_mirror(), [], image, {})
        base_tar = collect.tar_workspace(volume, image, [], staging / "base.tar")
        box.start()
        for rel, data in adapter.home_files(cfg).items():
            box.write_home_file(rel, data)
        if cred_file is not None and d.auth.file_rel is not None:
            box.write_home_file(d.auth.file_rel, cred_file)
        argv = adapter.argv(cfg, prompt_text)
        stdin = prompt_text.encode() if adapter.prompt_via == "stdin" else None
        if adapter.prompt_via == "file":
            _write_tmp_file(box, "/tmp/prompt.md", prompt_text.encode())  # noqa: S108
        with (
            open(staging / "native.ndjson", "wb") as out,
            open(staging / "stderr.log", "wb") as err,
        ):
            result = box.exec_agent(argv, out, err, stdin, timeout_s=AGENT_TIMEOUT_S)
        exports = staging / "exports"
        exports.mkdir()
        _run_exports(box, adapter.export_cmds(staging / "native.ndjson"), exports)
        session = staging / "session"
        session.mkdir()
        collect.extract_tree(collect.home_tar(box.agent, d.session_paths), session)
        if d.auth.file_rel is not None:
            after.append(_read_home_file(box, d.auth.file_rel))
        proxy_capped = box.save_proxy_log(staging / "proxy.jsonl")
        box.stop()
        known = _known([*before, *after], cli)
        harvest = _harvest_ids(before, session, d.session_paths, read_back=after)
        ids = harvest.ids
        # Every reason a run is void, in the order found: a later one never hides an earlier.
        reasons: list[str] = []
        if result.capped:
            reasons.append(f"agent {result.capped} went over its cap, agent killed")
        if proxy_capped:
            limit = config.MAX_PROXY_LOG_BYTES
            reasons.append(f"proxy log went over its cap of {limit} bytes, first part kept")
        reasons += _harvest_reasons(harvest)
        # A capped harvest makes no diff and reads no final tree: the reasons stay fixed text,
        # since an identifier past the cap could not be redacted from them.
        meta_only = harvest.capped is not None
        deadline = time.monotonic() + REDACTION_BUDGET_S
        try:
            if not meta_only:
                final_tar = collect.tar_workspace(volume, image, [], staging / "final.tar")
                reasons += _record_diff(staging, base_tar, final_tar, known, ids, deadline=deadline)
        except RedactionBudgetError:
            reasons.append(_budget_reason())
            meta_only = True
        except (collect.UnsafeTreeError, collect.CollectError) as exc:
            # The reason is kept, redacted (it may quote file names).
            reasons.append(Redactor(known, ids=ids).redact_text(f"{exc}")[0])
        except Exception as exc:
            # Collecting the final tree or writing the diff failed: void, no partial diff.
            (staging / DIFF).unlink(missing_ok=True)
            text = Redactor(known, ids=ids).redact_text(f"{type(exc).__name__}: {exc}")[0]
            reasons.append(f"tree diff failed: {text}")
        finally:
            base_tar.unlink(missing_ok=True)
            (staging / "final.tar").unlink(missing_ok=True)
        shown = [a for a in argv if not (adapter.prompt_via == "arg" and a == prompt_text)]
        meta: dict[str, object] = {
            "argv_without_prompt": shown,
            "exit": result.exit_code,
            "wall_s": result.wall_s,
            "timed_out": result.timed_out,
            "oom": result.oom,
            "capped": result.capped,
            "proxy_log_capped": proxy_capped,
            "void_reason": "; ".join(reasons) or None,
            "model": cfg.model,
            "account_ids": len(ids),  # how many were known (a count only, never a value)
        }
        # Inside the try: a crash while redacting or scanning purges staging too.
        _finish(staging, meta, known, ids, meta_only=meta_only, deadline=deadline)
    except SpikeError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    except Exception as exc:
        # Unredacted output never outlives a failed run, and the error text is redacted.
        shutil.rmtree(staging, ignore_errors=True)
        raise _redacted_failure(exc, _known([*before, *after], cli), ids=ids) from None
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        box.stop()
        docker.rm_by_label(run_id)

    if not record:
        return staging
    version = d.version
    root = fixtures_root if fixtures_root is not None else config.REPO_ROOT / FIXTURES
    target = root / cli / version / prompt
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
