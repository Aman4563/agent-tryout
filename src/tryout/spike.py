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
    AccountIdHarvest,
    Finding,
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
    blobs: list[bytes], session: Path | None = None, declared: Sequence[str] = ()
) -> AccountIdHarvest:
    """The account's identifiers, read before anything is redacted: from the injected
    credentials (as read before and after the run) and from the declared session files read
    back from HOME. Only exact declared files are read: a declared folder is not walked, and
    links and paths that leave the session tree are skipped. Capped (``harvest_account_ids``)."""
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
    return harvest_account_ids(blobs, files)


def _redacted_failure(
    exc: BaseException, known: list[bytes], *, ids: list[bytes] | None = None
) -> SpikeError:
    """A SpikeError whose text is redacted: tree and tar errors quote agent-chosen names."""
    text = Redactor(known, ids=ids or []).redact_text(f"{type(exc).__name__}: {exc}")[0]
    return SpikeError(f"spike run failed: {text}")


DIFF = "agent.diff"


def _cap_reason(capped: str) -> str:
    """The void reason for an identifier harvest that went over a cap: which cap, never a
    value."""
    return (
        f"{ACCOUNT_ID_HARVEST_CAPPED}: {capped} in the credential and session files; "
        "the evidence is deleted, only meta.json is kept"
    )


def _record_diff(
    staging: Path,
    base_tar: Path | bytes,
    final_tar: Path | bytes,
    known: list[bytes],
    ids: list[bytes],
) -> list[str]:
    """Write agent.diff, or write none and return why the run is void: a changed file holds a
    known secret form, a token-shaped value or an account identifier the base did not
    (``account_id_in_diff``: the diff is dropped, since redacting it would break the patch),
    or the diff failed. Reasons are redacted (they may quote file names)."""
    redact = Redactor(known, ids=ids).redact_text
    try:
        diff = collect.diff_trees(base_tar, final_tar, secrets=known, ids=ids)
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
    capped: str | None,
) -> None:
    """Write meta.json, then redact and scan the staging folder (``_redact_and_scan``) and add
    its void reasons to meta.json.

    A capped identifier harvest (``capped``) keeps meta.json only: every other entry is
    deleted first (links unlinked, never followed), like a known form that survives
    redaction, since identifiers crowded out past the cap cannot be redacted. meta.json then
    holds fixed reasons and counts, and is redacted and scanned like any kept file."""
    if capped is not None:
        for entry in list(staging.iterdir()):
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
    (staging / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    _add_void_reasons(staging / "meta.json", _redact_and_scan(staging, known, ids=ids))


def _redact_and_scan(
    staging: Path, known: list[bytes], *, ids: list[bytes] | None = None
) -> list[str]:
    """Redact the staging folder, scan it, and return void reasons for meta.json.

    A known secret form (an injected credential, its encodings or prefix) or an account
    identifier (``ids``) that survives redaction deletes the folder and raises. Identifiers
    are redacted in contents and in file names and link targets first, like the known forms,
    which do not void a run either. Other hits (gitleaks rules, token patterns) are redacted
    in place and reported as a void reason, so the evidence is kept.

    ``agent.diff`` gets the known secret forms only: ``diff_trees`` already compared every
    token-shaped value and account identifier in the changed files with the base, so a repo
    fixture, or an identifier the public base holds, in a context or moved line stays byte for
    byte and the diff still applies.
    """
    ids = ids or []
    diff = staging / DIFF
    exempt = frozenset({DIFF})
    Redactor(known, ids=ids).redact_tree(staging, skip=frozenset({diff}))
    redact_id_names(staging, ids, exempt=exempt)
    reasons: list[str] = []
    is_diff = diff.is_file() and not diff.is_symlink()
    if is_diff and Redactor(known, patterns=False).redact_file(diff):
        reasons.append(f"{DIFF} held a known secret form, redacted (it may no longer apply)")
    found, left = scrub_tree(staging, known, ids=ids, exempt=exempt)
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
        harvest = _harvest_ids([*before, *after], session, d.session_paths)
        ids = harvest.ids
        # Every reason a run is void, in the order found: a later one never hides an earlier.
        reasons: list[str] = []
        if result.capped:
            reasons.append(f"agent {result.capped} went over its cap, agent killed")
        if proxy_capped:
            limit = config.MAX_PROXY_LOG_BYTES
            reasons.append(f"proxy log went over its cap of {limit} bytes, first part kept")
        try:
            if harvest.capped is not None:
                # No diff is trusted and the final tree is not read: the reasons stay fixed
                # text, since an identifier past the cap could not be redacted from them.
                reasons.append(_cap_reason(harvest.capped))
            else:
                final_tar = collect.tar_workspace(volume, image, [], staging / "final.tar")
                reasons += _record_diff(staging, base_tar, final_tar, known, ids)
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
        _finish(staging, meta, known, ids, capped=harvest.capped)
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
