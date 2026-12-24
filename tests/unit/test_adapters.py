import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tryout.agents import base
from tryout.agents.base import (
    AgentDecision,
    get_adapter,
    load_configs,
    load_decisions,
    prompt_text,
    runnable,
)
from tryout.agents.claude_code import ClaudeCodeAdapter
from tryout.agents.fake import FakeAdapter
from tryout.agents.grok import GrokAdapter
from tryout.agents.opencode import OpenCodeAdapter
from tryout.schema import AgentConfig, TokenLimits

ROOT = Path(__file__).resolve().parents[2]


def decision(**overrides: Any) -> AgentDecision:
    data: dict[str, Any] = {
        "cli": "grok",
        "version": "1.0.116",
        "artifact": {"url": "", "sha256": "", "filename": ""},
        "mode": "untested",
        "launch": "headless",
        "egress": "connect",
        "auth": {
            "kind": "file",
            "env_name": None,
            "file_rel": ".grok/auth.json",
            "keychain": "grok-credentials",
            "rotates": None,
            "login_argv": [],
            "login_port": None,
        },
        "allow_hosts": [],
        "noise_hosts": [],
        "env": {},
        "deny_tools": [],
        "extra_args": [],
        "session_paths": [],
        "terms": "unchecked",
        "terms_notes": "",
        "reason": "",
    }
    data.update(overrides)
    return AgentDecision.model_validate(data)


def cfg(agent: str, model: str, effort: str | None = None, **extra: Any) -> AgentConfig:
    fields: dict[str, Any] = {
        "id": f"{agent}-test",
        "agent": agent,
        "model": model,
        "effort": effort,
        "max_budget_usd": None,
        "max_turns": None,
        "extra_args": [],
    }
    fields.update(extra)
    return AgentConfig.model_validate(fields)


def test_claude_argv_matches_design_flags() -> None:
    adapter = ClaudeCodeAdapter(decision(cli="claude_code"))
    assert adapter.prompt_via == "stdin"
    assert adapter.argv(cfg("claude_code", "sonnet", "high"), "fix it") == [
        "/opt/cli/claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        "sonnet",
        "--effort",
        "high",
        "--permission-mode",
        "bypassPermissions",
        "--strict-mcp-config",
        "--disallowedTools",
        "WebFetch",
        "WebSearch",
        "--max-budget-usd",
        "4",
    ]


def test_grok_argv() -> None:
    adapter = GrokAdapter(decision())
    assert adapter.prompt_via == "file"
    assert adapter.argv(cfg("grok", "grok-x"), "fix it") == [
        "/opt/cli/grok",
        "--prompt-file",
        "/tmp/prompt.md",
        "--output-format",
        "stream-json",
        "-m",
        "grok-x",
        "--always-approve",
        "--no-memory",
        "--disable-web-search",
        "--max-turns",
        "150",
        "--cwd",
        "/workspace",
    ]
    with_effort = adapter.argv(cfg("grok", "grok-x", "high"), "fix it")
    assert with_effort[-2:] == ["--effort", "high"]


def test_opencode_argv() -> None:
    adapter = OpenCodeAdapter(decision(cli="opencode"))
    assert adapter.prompt_via == "stdin"
    assert adapter.argv(cfg("opencode", "@cf/maker/model"), "fix it") == [
        "/opt/cli/opencode",
        "run",
        "--format",
        "json",
        "-m",
        "relay/@cf/maker/model",
        "--auto",
        "--dir",
        "/workspace",
    ]


def test_extra_args_come_from_decision_and_config() -> None:
    adapter = OpenCodeAdapter(decision(cli="opencode", extra_args=["--pure"]))
    argv = adapter.argv(cfg("opencode", "m", extra_args=["--x"]), "the prompt")
    assert argv[-2:] == ["--pure", "--x"] and "the prompt" not in argv
    claude = ClaudeCodeAdapter(decision(cli="claude_code", extra_args=["--debug-to-stderr"]))
    argv = claude.argv(cfg("claude_code", "sonnet", "high", max_budget_usd=2.5), "p")
    assert argv[-3:] == ["--max-budget-usd", "2.5", "--debug-to-stderr"]
    assert "p" not in argv


def opencode_files(**overrides: Any) -> dict[str, bytes]:
    limits = TokenLimits(budget_input=9, budget_output=8, context=7, output=6)
    config = cfg("opencode", "@cf/maker/model", limits=limits, endpoint="A service")
    decided = decision(cli="opencode", version="1.2.3", **overrides)
    return OpenCodeAdapter(decided).home_files(config)


def test_opencode_reaches_its_model_through_the_relay_and_holds_no_key() -> None:
    settings = json.loads(opencode_files()[".config/opencode/opencode.json"])
    assert settings["enabled_providers"] == ["relay"] == list(settings["provider"])
    provider = settings["provider"]["relay"]
    assert provider["options"] == {"baseURL": "http://relay:8080/v1", "headerTimeout": False}
    assert list(provider["models"]) == ["@cf/maker/model"]
    model = provider["models"]["@cf/maker/model"]
    assert model["limit"] == {"context": 7, "output": 6}, "the model's sizes, not the budget"


@pytest.mark.parametrize("listed", [[], ["webfetch"], ["codesearch"]])
def test_opencode_settings_switch_off_the_web_and_all_that_calls_home(listed: list[str]) -> None:
    settings = json.loads(opencode_files(deny_tools=listed)[".config/opencode/opencode.json"])
    denied = dict.fromkeys([*listed, "webfetch", "websearch"], "deny")
    assert settings["permission"] == denied
    assert (settings["share"], settings["autoupdate"]) == ("disabled", False)
    assert settings["agent"] == {"title": {"disable": True}}


def test_opencode_finds_its_plugin_package_installed() -> None:
    """Otherwise it would run an installation in the background."""
    files = opencode_files()
    assert files[".config/opencode/node_modules/.keep"] == b""
    assert json.loads(files[".config/opencode/package.json"]) == {}
    lock = json.loads(files[".config/opencode/package-lock.json"])
    assert lock["packages"][""]["dependencies"] == {"@opencode-ai/plugin": "1.2.3"}


def test_opencode_needs_the_limits_of_its_model() -> None:
    with pytest.raises(ValueError, match="limits"):
        OpenCodeAdapter(decision(cli="opencode")).home_files(cfg("opencode", "m"))


def test_opencode_brings_its_search_program(monkeypatch: pytest.MonkeyPatch) -> None:
    from tryout.agents import pins

    monkeypatch.setattr(pins, "fetch", lambda name: Path("/pinned") / name)
    adapter = OpenCodeAdapter(decision(cli="opencode"))
    assert adapter.mounts() == {"/usr/local/bin/rg": Path("/pinned/ripgrep")}
    assert GrokAdapter(decision()).mounts() == FakeAdapter().mounts() == {}


def test_the_agents_of_this_release() -> None:
    """The others need a paid subscription."""
    decisions = load_decisions(ROOT / "spike" / "decisions.json")
    for name in ("claude_code", "grok"):
        assert decisions[name].mode == "excluded" and "subscription" in decisions[name].reason
    agent = decisions["opencode"]
    assert agent.terms == "clear" and agent.auth.kind == "none"
    assert agent.allow_hosts == [], "its container needs no way out"
    for switch in ("DISABLE_AUTOUPDATE", "DISABLE_MODELS_FETCH", "DISABLE_LSP_DOWNLOAD",
                   "DISABLE_DEFAULT_PLUGINS", "DISABLE_PROJECT_CONFIG", "PURE"):  # fmt: skip
        assert agent.env[f"OPENCODE_{switch}"] == "1"


def test_fake_adapter() -> None:
    adapter = FakeAdapter()
    assert adapter.synthetic is True
    assert adapter.argv(cfg("fake", "print-token"), "p") == [
        "python3",
        "/opt/cli/fake_agent.py",
        "--mode",
        "print-token",
    ]
    d = adapter.decision()
    assert runnable(d)
    assert d.allow_hosts == ["example.com"]
    assert d.auth.kind == "env" and d.auth.env_name == "TRYOUT_FAKE_TOKEN"
    assert d.auth.keychain is None
    assert adapter.cli_path().is_dir() and (adapter.cli_path() / "fake_agent.py").is_file()
    assert (adapter.cli_path() / "gold.patch").is_file()
    assert adapter.cli_mount == "/opt/cli"


def test_real_adapters_are_not_synthetic() -> None:
    for name in ("claude_code", "grok", "opencode"):
        assert get_adapter(name).synthetic is False
        assert get_adapter(name).name == name
    assert get_adapter("fake").synthetic is True
    with pytest.raises(KeyError):
        get_adapter("other")


def test_opencode_exports_every_session_whatever_its_output_says(tmp_path: Path) -> None:
    """Those of subagents are in no other log. The ids come from its database, as one word each."""
    native = tmp_path / "native.ndjson"
    native.write_text('{"sessionID": "--help"}\n')
    ((shell, flag, script, cli),) = OpenCodeAdapter(decision(cli="opencode")).export_cmds(native)
    assert (shell, flag, cli) == ("sh", "-c", "/opt/cli/opencode")
    assert 'db "SELECT id FROM session ORDER BY time_created"' in script, "no session is left out"
    stub = tmp_path / "opencode"
    stub.write_text(
        '#!/bin/sh\n[ "$1" = db ] && printf "id\\nses_main\\n--help\\nses_a b\\n" && exit\n'
        'cat >/dev/null; echo "$#:$*"\n'
    )
    stub.chmod(0o755)
    done = subprocess.run([shell, flag, script, str(stub)], capture_output=True, text=True)
    assert done.stdout.splitlines() == ["2:export ses_main", "2:export ses_a b"]


def test_grok_export_cmds_are_local_only(tmp_path: Path) -> None:
    native = tmp_path / "native.ndjson"
    native.write_text('{"type":"system","session_id":"abc-123"}\n{"type":"result"}\n')
    cmds = GrokAdapter(decision()).export_cmds(native)
    assert cmds == [["/opt/cli/grok", "trace", "abc-123", "--local"]]
    native.write_text('{"type":"result"}\n')
    assert GrokAdapter(decision()).export_cmds(native) == []


def test_prompt_text_exact() -> None:
    with_names = prompt_text("Fix add.\n", ["resolve_envvar", "Option.flag"], "pytest -q")
    assert with_names == (
        "Fix add.\n"
        "\n"
        "The tests will use: `resolve_envvar`, `Option.flag`.\n"
        "\n"
        "Notes:\n"
        "- There is no internet access. Dependencies are already installed.\n"
        "- Run tests with: pytest -q\n"
        "- Leave your changes in the working tree.\n"
    )
    assert prompt_text("Fix add.", [], "pytest -q") == (
        "Fix add.\n"
        "\n"
        "Notes:\n"
        "- There is no internet access. Dependencies are already installed.\n"
        "- Run tests with: pytest -q\n"
        "- Leave your changes in the working tree.\n"
    )


def test_untested_decision_not_runnable() -> None:
    assert not runnable(decision())
    ready = decision(mode="container", terms="clear")
    assert not runnable(ready), "no sha256 pinned yet"
    pinned = {"url": "https://example.com/grok", "sha256": "a" * 64, "filename": "grok"}
    assert runnable(decision(mode="container", terms="clear", artifact=pinned))
    assert not runnable(decision(mode="container", terms="doubt", artifact=pinned))
    assert not runnable(decision(mode="excluded", terms="clear", artifact=pinned))


def _write_decisions(path: Path, agents: dict[str, Any]) -> Path:
    path.write_text(json.dumps({"agents": agents, "configs": []}))
    return path


@pytest.mark.parametrize("session", [".grok", ".grok/", "./.grok", ".grok/auth.json", ".", ""])
def test_session_paths_covering_credential_refused(tmp_path: Path, session: str) -> None:
    data = decision().model_dump()
    data["session_paths"] = [session]
    path = _write_decisions(tmp_path / "d.json", {"grok": data})
    with pytest.raises(ValueError):
        load_decisions(path)
    with pytest.raises(ValueError):
        decision(session_paths=[session])


def test_session_paths_beside_credential_allowed(tmp_path: Path) -> None:
    data = decision().model_dump()
    data["session_paths"] = [".grok/sessions", ".grokx"]
    path = _write_decisions(tmp_path / "d.json", {"grok": data})
    assert load_decisions(path)["grok"].session_paths == [".grok/sessions", ".grokx"]


def test_committed_decision_record_is_valid() -> None:
    path = ROOT / "spike" / "decisions.json"
    decisions = load_decisions(path)
    assert set(decisions) == {"claude_code", "grok", "opencode"}
    assert all(name == d.cli for name, d in decisions.items())
    for d in decisions.values():
        if runnable(d):
            assert len(d.artifact.sha256) == 64 and d.artifact.url.startswith("https://")
    configs = load_configs(path)
    assert all(c.agent in decisions for c in configs)


def test_spike_prompts_exist_and_name_no_brand() -> None:
    from tryout.config import BRAND_WORDS

    for name in ("trivial", "web", "curl"):
        text = (ROOT / "spike" / "prompts" / f"{name}.md").read_text()
        assert text.strip()
        for word in BRAND_WORDS:
            assert word.lower() not in text.lower(), (name, word)


def test_cli_spike_calls_run_spike(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tryout import cli, spike

    calls: list[dict[str, Any]] = []

    def fake_run(cli_name: str, prompt: str, egress_mode: str, record: bool, **kw: Any) -> Path:
        calls.append(
            {"cli": cli_name, "prompt": prompt, "egress": egress_mode, "record": record, **kw}
        )
        return tmp_path

    monkeypatch.setattr(spike, "run_spike", fake_run)
    result = CliRunner().invoke(
        cli.app, ["spike", "opencode", "--prompt", "trivial", "--egress", "log-only", "--record"]
    )
    assert result.exit_code == 0, result.output
    assert calls == [
        {
            "cli": "opencode",
            "prompt": "trivial",
            "egress": "log-only",
            "record": True,
            "model": None,
        }
    ]
    assert str(tmp_path) in result.output
    bad = CliRunner().invoke(
        cli.app, ["spike", "opencode", "--prompt", "other", "--egress", "enforce"]
    )
    assert bad.exit_code != 0


def test_cli_secrets_login_uses_decision(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tryout import cli
    from tryout.agents import pins
    from tryout.sandbox import toy
    from tryout.secrets import login

    data = decision(
        auth={
            "kind": "file",
            "env_name": None,
            "file_rel": ".grok/auth.json",
            "keychain": "grok-credentials",
            "rotates": None,
            "login_argv": ["/opt/cli/grok", "login"],
            "login_port": 8765,
        }
    )
    monkeypatch.setattr(base, "load_decisions", lambda path=None: {"grok": data})
    monkeypatch.setattr(pins, "fetch", lambda name: tmp_path / "grok")
    monkeypatch.setattr(toy, "base_image", lambda: "tryout/base-toy:x")
    seen: list[tuple[Any, ...]] = []

    def fake_login(*args: Any, **kwargs: Any) -> int:
        seen.append((*args, kwargs))
        return 42

    monkeypatch.setattr(login, "login", fake_login)
    result = CliRunner().invoke(cli.app, ["secrets", "login", "grok"])
    assert result.exit_code == 0, result.output
    assert "stored grok-credentials (42 bytes)" in result.output
    assert seen == [
        (
            "grok",
            tmp_path / "grok",
            ".grok/auth.json",
            "grok-credentials",
            ["/opt/cli/grok", "login"],
            8765,
            {"image": "tryout/base-toy:x"},
        )
    ]


def test_decision_versions_match_pins() -> None:
    """pins.toml is the source of truth for CLI versions; the decision record must agree."""
    from tryout.agents import pins

    table = pins.load_pins()
    decisions = load_decisions(ROOT / "spike" / "decisions.json")
    assert set(table) - set(decisions) == {"ripgrep"}, "which is a part of OpenCode's set-up"
    for name, d in decisions.items():
        assert d.version == str(table[name]["version"])
        for key in ("url", "sha256", "filename"):
            assert getattr(d.artifact, key) == table[name].get(key, "")
