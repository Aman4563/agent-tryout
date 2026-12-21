"""The M1 spike: run one agent once on the toy repo in the sandbox and record what it did.

Raw output lands in ``STAGING/<run_id>/``. It is redacted (every injected credential,
read before and after the run, plus token patterns) and scanned before anything else
reads it. With ``record``, the redacted copy is written as a CLI fixture.
"""

from __future__ import annotations

import json
import secrets
import shutil
from pathlib import Path
from typing import Literal

from tryout import config
from tryout.agents.base import AgentAdapter, AgentDecision, get_adapter
from tryout.sandbox import collect, docker, toy
from tryout.sandbox.container import AgentSandbox
from tryout.sandbox.workspace import populate
from tryout.schema import AgentConfig
from tryout.secrets import keychain
from tryout.secrets.redact import Redactor, scan_tree, secret_values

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
    out = docker.run(["exec", box.agent, "cat", f"/home/agent/{rel}"], check=False)
    return out.stdout if out.returncode == 0 else b""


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
        for index, command in enumerate(adapter.export_cmds(staging / "native.ndjson")):
            done = docker.run(["exec", box.agent, *command], check=False, timeout=EXPORT_TIMEOUT_S)
            (exports / f"{index}.out").write_bytes(done.stdout)
            (exports / f"{index}.err").write_bytes(done.stderr)
        session = staging / "session"
        session.mkdir()
        collect.extract_tree(collect.home_tar(box.agent, d.session_paths), session)
        if d.auth.file_rel is not None:
            after.append(_read_home_file(box, d.auth.file_rel))
        (staging / "proxy.jsonl").write_text(box.proxy_log(), encoding="utf-8")
        box.stop()
        final_tar = collect.tar_workspace(volume, image, [], staging / "final.tar")
        diff = collect.diff_trees(base_tar, final_tar)
        (staging / "agent.diff").write_bytes(diff.encode("utf-8", "surrogateescape"))
        base_tar.unlink()
        final_tar.unlink()
        shown = [a for a in argv if not (adapter.prompt_via == "arg" and a == prompt_text)]
        meta: dict[str, object] = {
            "argv_without_prompt": shown,
            "exit": result.exit_code,
            "wall_s": result.wall_s,
            "timed_out": result.timed_out,
            "oom": result.oom,
            "model": cfg.model,
        }
        (staging / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    except BaseException:
        # Unredacted output never outlives a failed run.
        shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        box.stop()
        docker.rm_by_label(run_id)

    known: list[bytes] = []
    for blob in [*before, *after]:
        if blob:
            known += secret_values(blob)
    Redactor(known).redact_tree(staging)
    findings = scan_tree(staging, known)
    if findings:
        shutil.rmtree(staging)
        where = ", ".join(f"{f.path}:{f.line}:{f.kind}" for f in findings[:5])
        raise SpikeError(f"secret scan failed after redaction ({where}); output deleted")
    if not record:
        return staging
    version = d.version
    root = fixtures_root if fixtures_root is not None else config.REPO_ROOT / FIXTURES
    target = root / cli / version / prompt
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for name in RECORDED:
        shutil.copy2(staging / name, target / name)
    shutil.copytree(staging / "session", target / "session")
    shutil.copytree(staging / "exports", target / "exports")
    shutil.rmtree(staging)
    return target
