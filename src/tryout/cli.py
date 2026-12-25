"""The `tryout` command line."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Annotated

import typer

from tryout.secrets import keychain
from tryout.secrets.redact import harvest_account_ids, scan_tree, secret_values

if TYPE_CHECKING:
    from tryout.secrets.terminal import Ask

app = typer.Typer(
    name="tryout",
    help="Mine a repo's merged pull requests into sealed tasks and measure coding agents on them.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,  # a variable can hold a credential
)

_PASSTHROUGH = {"allow_extra_args": True, "ignore_unknown_options": True}


@app.command("freeze")
def freeze_command(
    repo: Annotated[str | None, typer.Option("--repo", help="Recipe name, e.g. click.")] = None,
    quota: Annotated[int | None, typer.Option("--quota", min=1, help="Tasks wanted.")] = None,
    drop: Annotated[str | None, typer.Option("--drop", help="A frozen task to leave out.")] = None,
    harness_fault: Annotated[
        str | None,
        typer.Option("--harness-fault", help="With --drop: the fault of this tool."),
    ] = None,
) -> None:
    """Fix a repo's list of tasks, with their hashes, before the first run."""
    from tryout import freeze

    try:
        if drop is not None and repo is None and quota is None:
            _drop(drop, harness_fault)
        elif drop is None and harness_fault is None and repo is not None and quota is not None:
            _freeze(repo, quota)
        else:
            raise freeze.FreezeError(
                'Give --repo and --quota, or --drop and --harness-fault "why". Nothing was written.'
            )
    except freeze.FreezeError as error:
        typer.echo(f"tryout freeze: {error}", err=True)
        raise typer.Exit(2) from None
    except (OSError, ValueError) as error:
        typer.echo(f"tryout freeze: {error}", err=True)
        raise typer.Exit(1) from None


def _freeze(slug: str, quota: int) -> None:
    from tryout import freeze

    frozen = freeze.freeze(slug, quota)
    count = len(frozen.task_ids)
    tasks, are = ("task", "is") if count == 1 else ("tasks", "are")
    typer.echo(f"{count} {tasks} of {slug} {are} frozen: {', '.join(frozen.task_ids)}.")
    if frozen.shortfall:
        checked, why = freeze.left_out(slug)
        are = "is" if frozen.shortfall == 1 else "are"
        typer.echo(
            f"{frozen.shortfall} {are} missing to the quota of {quota}. Of {checked} checked, "
            f"{', '.join(why)}. None is taken from anywhere else."
        )
    typer.echo(f"sha256 {freeze.frozen_hash()}")
    typer.echo("Commit tasks/frozen.json before the first run.")


def _drop(task_id: str, fault: str | None) -> None:
    from tryout import freeze

    if fault is None:
        raise freeze.FreezeError(
            "A frozen task is left out only for a fault of this tool, never for how an agent did "
            'on it. Say what the fault is with --harness-fault "why". Nothing was written.'
        )
    freeze.drop_task(task_id, fault)
    typer.echo(
        f"{task_id} is dropped: no campaign runs it any more, and the report names it. Commit "
        "tasks/drops.jsonl; tasks/frozen.json stays as it is."
    )


@app.command("mine")
def mine_command(
    slug: Annotated[str, typer.Argument(help="Recipe name, e.g. click.")],
) -> None:
    """Collect merged pull requests and turn them into candidate tasks."""
    import httpx

    from tryout.mine import task

    try:
        report = task.mine(slug)
    except (OSError, RuntimeError, ValueError, httpx.HTTPError, subprocess.SubprocessError) as e:
        typer.echo(f"tryout mine: {e}", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"kept {report.kept}")
    typer.echo(f"dropped {sum(report.dropped.values())}")
    for reason, count in sorted(report.dropped.items(), key=lambda item: (-item[1], item[0])):
        typer.echo(f"  {reason} {count}")


@app.command("build")
def build_command(
    repo: Annotated[str, typer.Option("--repo", help="Recipe name, e.g. click.")],
    commit: Annotated[
        str | None,
        typer.Option("--commit", help="One full commit id. Default: each mined task's base."),
    ] = None,
) -> None:
    """Build a repo's base and dependency images from its recipe."""
    from tryout.env import build
    from tryout.env.recipe import load_recipe
    from tryout.sandbox import workspace

    try:
        recipe = load_recipe(repo)
        workspace.mirror(recipe.repo)
        typer.echo(build.build_base(recipe))
        for sha in [commit] if commit is not None else build.task_commits(recipe.slug):
            tag = build.build_deps(recipe, sha)
            typer.echo(f"{sha} {tag} {build.image_digest(tag)}")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        typer.echo(f"tryout build: {e}", err=True)
        raise typer.Exit(1) from None


@app.command("validate")
def validate_command(
    repo: Annotated[str, typer.Option("--repo", help="Recipe name, e.g. click.")],
    task: Annotated[
        list[str] | None, typer.Option("--task", help="One task id. Default: all of the repo.")
    ] = None,
    summary: Annotated[
        bool, typer.Option("--summary", help="Only print the counts of what is validated.")
    ] = False,
    again: Annotated[
        bool, typer.Option("--again", help="Also run tasks whose result is up to date.")
    ] = False,
    max_minutes: Annotated[
        float | None, typer.Option(help="Start no further task after this time; exit 3.")
    ] = None,
) -> None:
    """Check that hidden tests fail before the fix and pass after it."""
    from tryout.env import validate
    from tryout.store import task_dir

    if summary:
        for line in validate.summary(repo):
            typer.echo(line)
        return
    # A dropped task may be kept as its validation alone, which leaves nothing to run.
    ids = task or [i for i in validate.task_ids(repo) if (task_dir(i) / "task.json").is_file()]
    started = time.monotonic()
    failed = False
    for index, task_id in enumerate(ids):
        if max_minutes is not None and time.monotonic() - started >= max_minutes * 60:
            typer.echo(f"out of time, {len(ids) - index} left")
            raise typer.Exit(3)
        try:
            result, ran = validate.refresh(task_id, again)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
            typer.echo(f"tryout validate: {task_id}: {e}", err=True)
            failed = True
            continue
        note = "" if ran else " (up to date)"
        typer.echo(
            f"{task_id} {result.drop_reason or 'valid'} f2p={len(result.f2p)}"
            f" p2p={len(result.p2p)} left_out={len(result.flaky_dropped)}"
            f" set_aside={len(result.set_aside)}"
            f"{note}"
        )
    raise typer.Exit(1 if failed else 0)


@app.command("report")
def report_command(
    campaign: Annotated[list[str], typer.Option("--campaign", help="Campaign id; repeatable.")],
    out: Annotated[Path, typer.Option("--out", help="Where the report goes.")] = Path("report"),
    readme: Annotated[
        Path | None, typer.Option("--readme", help="Also rewrite its results block.")
    ] = None,
    check: Annotated[
        bool, typer.Option("--check", help="Only list what a new build would change; exit 1.")
    ] = False,
) -> None:
    """Build the Markdown and SVG results report."""
    from tryout import config
    from tryout.report.build import ReportError, build_report
    from tryout.report.check import check_report
    from tryout.secrets.redact import scan_tree

    out = config.REPO_ROOT / out
    readme = None if readme is None else config.REPO_ROOT / readme
    runs = config.REPO_ROOT / "runs"
    try:
        if check:
            stale = check_report(campaign, runs, out, readme)
            for path in stale:
                typer.echo(path)
            if readme is None:
                typer.echo("not checked: the results block of a README (give --readme)", err=True)
            raise typer.Exit(1 if stale else 0)
        for name in campaign:
            if found := scan_tree(runs / name, []):
                raise ReportError(f"runs/{name}/{found[0].path} may hold a secret; nothing written")
        data = build_report(campaign, runs, out, readme)
    except (OSError, ValueError, ReportError) as error:
        typer.echo(f"tryout report: {error}", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"wrote the report for {', '.join(data.campaigns)}")


secrets_app = typer.Typer(help="Store, check and scan credentials.", no_args_is_help=True)
app.add_typer(secrets_app, name="secrets")


@secrets_app.command("put")
def secrets_put(
    name: Annotated[str, typer.Argument(help="Credential name, e.g. claude-oauth-token.")],
    from_clipboard: Annotated[
        bool, typer.Option("--from-clipboard", help="Read, then clear, the clipboard.")
    ] = False,
    from_file: Annotated[Path | None, typer.Option("--from-file", help="Read a file.")] = None,
    stdin: Annotated[bool, typer.Option("--stdin", help="Read standard input.")] = False,
) -> None:
    """Store a credential in the Keychain. Prints only its name and size."""
    if [from_clipboard, from_file is not None, stdin].count(True) != 1:
        typer.echo("choose exactly one of --from-clipboard, --from-file, --stdin", err=True)
        raise typer.Exit(2)
    if from_clipboard:
        data = subprocess.run(
            ["pbpaste"], capture_output=True, check=True, timeout=10
        ).stdout.strip()
        subprocess.run(["pbcopy"], input=b"", check=True, timeout=10)
    elif from_file is not None:
        data = from_file.read_bytes()
    else:
        data = typer.get_binary_stream("stdin").read().strip()
    if not data:
        typer.echo("nothing to store", err=True)
        raise typer.Exit(1)
    keychain.put(name, data)
    typer.echo(f"stored {name} ({len(data)} bytes)")


def _own_terminal() -> int | None:
    """The terminal this command reads from, or None if its input is a pipe or a file."""
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    return fd if os.isatty(fd) else None


def _say(text: str) -> None:
    typer.echo(text, err=True)


@secrets_app.command("cloudflare", context_settings=_PASSTHROUGH)
def secrets_cloudflare(ctx: typer.Context) -> None:
    """Ask for the Cloudflare Account ID and API token, check them and store them."""
    from tryout.secrets import terminal

    if ctx.args:
        _say(
            "This command takes no values: on the command line they stay in the shell's history. "
            "If you put the token there, delete it in the Cloudflare dashboard and create a new "
            "one. Then run the command alone; it asks for both values."
        )
        raise typer.Exit(2)
    if sys.platform != "darwin":
        _say("The values are kept in the macOS Keychain, and this is not a Mac.")
        raise typer.Exit(2)
    fd = _own_terminal()
    if fd is None:
        _say("Run this in your own Terminal: it takes nothing from a pipe or a file.")
        raise typer.Exit(2)
    kept = ["Nothing was stored."]  # what a stop at this moment has to say
    try:
        with terminal.hidden(fd) as ask:
            code = _cloudflare_values(ask, kept)
    except (terminal.TerminalError, keychain.KeychainError) as exc:  # their texts hold no value
        _say(f"Stopped: {exc}. {kept[0]}")
        code = 1
    except EOFError:
        _say(f"Stopped. {kept[0]}")
        code = 1
    except KeyboardInterrupt:
        _say(f"\nStopped by Ctrl-C. {kept[0]}")
        code = 130
    except Exception as exc:  # any other text could hold one
        _say(f"Stopped by an unexpected error ({type(exc).__name__}). {kept[0]}")
        code = 1
    raise typer.Exit(code)


def _cloudflare_values(ask: Ask, kept: list[str]) -> int:
    """Ask for both values, check them, store them. The exit status. ``kept[0]`` is kept true
    about what has been stored, for the caller to say if this is cut short."""
    from tryout.secrets import cloudflare

    before = keychain.has(cloudflare.NAME)
    nothing = "Nothing was stored." + (" The values stored before stay." if before else "")
    kept[0] = nothing
    if before:
        _say("Values are stored already. They stay until new ones are stored.")
    _say("Nothing shows while you type or paste. Press Enter after each value.")
    account = _value(ask, "Account ID: ", cloudflare.account_id)
    token = _value(ask, "API token: ", cloudflare.api_token) if account else None
    if account is None or token is None:
        _say(f"Stopped after {_TRIES} tries. {nothing}")
        return 1
    credential = cloudflare.Credential(account, token)
    _say("Checking with Cloudflare.")
    outcome = cloudflare.check(credential)
    _say(f"{outcome.message}\n({outcome.detail})")
    if outcome.may_store == "ask":
        answer = ask("Store them unchecked? Type yes (it does not show), or press Enter to stop: ")
        if [line.lower() for line in answer] != ["yes"]:
            _say(nothing)
            return 1
    elif outcome.may_store == "no":
        _say(nothing)
        return 1
    kept[0] = (
        "It is not known whether the new values were stored. Run the command again to be sure."
    )
    cloudflare.store(credential)
    kept[0] = "The new values are stored."
    typer.echo(
        f"stored {cloudflare.NAME}" + (" (not checked)" if outcome.may_store == "ask" else "")
    )
    _say("If you copied the token, it is still on the clipboard: copy something else.")
    return 0


_TRIES = 3


def _value(ask: Ask, question: str, form: Callable[[str], str]) -> str | None:
    """One value in its form, or None after too many wrong answers."""
    from tryout.secrets.cloudflare import FormError

    for _ in range(_TRIES):
        lines = ask(question)
        if len(lines) == 1:
            try:
                return form(lines[0])
            except FormError as exc:  # never quotes the value
                _say(str(exc))
        elif lines:
            _say("That was more than one line. Enter one value at a time.")
        else:
            _say("Nothing was entered.")
    return None


@secrets_app.command("check")
def secrets_check() -> None:
    """Print present or missing for each credential name (never the value)."""
    for name in keychain.NAMES:
        typer.echo(f"{name} {_presence(name)}")


def _presence(name: str) -> str:
    from tryout.secrets import cloudflare

    if not keychain.has(name):
        return "missing"
    if name == cloudflare.NAME:
        try:
            cloudflare.load()
        except keychain.KeychainError:
            return "incomplete"
    return "present"


@secrets_app.command("scan")
def secrets_scan(
    path: Annotated[Path, typer.Argument(help="File tree to scan.")],
    use_keychain: Annotated[
        bool, typer.Option("--keychain/--no-keychain", help="Also look for stored values.")
    ] = True,
) -> None:
    """Scan a tree for stored credentials, their accounts' identifiers and token patterns;
    exit 1 on any finding."""
    known: list[bytes] = []
    blobs: list[bytes] = []
    if use_keychain:
        if sys.platform != "darwin":
            typer.echo("Keychain unavailable; scanning for patterns only", err=True)
        else:
            for name, cli in keychain.NAME_CLI.items():
                if keychain.has(name):
                    blobs.append(keychain.get(name))
                    known += secret_values(blobs[-1], cli)
    harvest = harvest_account_ids(blobs, [])
    if harvest.capped is not None:
        typer.echo(f"account identifiers not all known ({harvest.capped}); no scan", err=True)
        raise typer.Exit(2)
    findings = scan_tree(path, known, ids=harvest.ids)
    for finding in findings:
        typer.echo(f"{finding.path}:{finding.line}:{finding.kind}")
    raise typer.Exit(1 if findings else 0)


@secrets_app.command("login")
def secrets_login(
    cli: Annotated[str, typer.Argument(help="CLI name from spike/decisions.json.")],
) -> None:
    """Sign a CLI in inside a login container and store its credential file."""
    from tryout.agents import base, pins
    from tryout.sandbox import toy
    from tryout.secrets import login

    decision = base.load_decisions()[cli]
    auth = decision.auth
    if auth.kind != "file" or not auth.file_rel or not auth.keychain or not auth.login_argv:
        typer.echo(f"{cli}: the decision record has no file sign-in (auth.kind=file)", err=True)
        raise typer.Exit(2)
    count = login.login(
        cli,
        pins.fetch(cli),
        auth.file_rel,
        auth.keychain,
        auth.login_argv,
        auth.login_port,
        image=toy.base_image(),
    )
    typer.echo(f"stored {auth.keychain} ({count} bytes)")


@contextmanager
def _ending_as_on_ctrl_c() -> Iterator[None]:
    """Closing the terminal (SIGHUP) and ``kill`` (SIGTERM) end the block as Ctrl-C does, so
    that everything it started is removed. A signal that is ignored already, as under
    ``nohup``, stays ignored. Only the first one counts."""
    signals = (signal.SIGHUP, signal.SIGTERM)

    def interrupt(number: int, frame: FrameType | None) -> None:
        for each in signals:
            signal.signal(each, signal.SIG_IGN)
        raise KeyboardInterrupt(number)  # a campaign says which one it was

    before = {each: signal.getsignal(each) for each in signals}
    for each in signals:
        if before[each] is signal.SIG_DFL:
            signal.signal(each, interrupt)
    try:
        yield
    finally:
        for each in signals:
            signal.signal(each, before[each])


CampaignName = Annotated[str, typer.Argument(help="Its name, as in campaigns/NAME.yaml.")]


@contextmanager
def _in_plain_words(command: str, campaign: str) -> Iterator[None]:
    """Whatever goes wrong is told in a sentence. The exit code is 2 for something that is
    refused, 130 after Ctrl-C and 1 for the rest."""
    from tryout.campaign.journal import Journal
    from tryout.campaign.patience import GaveUp
    from tryout.campaign.setup import Refused
    from tryout.sandbox.allowance import LedgerError

    try:
        with _ending_as_on_ctrl_c():
            yield
    except typer.Exit:
        raise
    except (Refused, LedgerError, GaveUp) as error:
        _tell(f"tryout {command}: {error}", err=True)
        raise typer.Exit(2 if isinstance(error, Refused) else 1) from None
    except KeyboardInterrupt:  # what that means was said where it happened
        raise typer.Exit(130) from None
    except Exception as error:
        journal = Journal(campaign, _now_and, {})
        journal.step("crashed", traceback.format_exc())
        _tell(
            f"tryout {command}: it stopped by a mistake of its own, {type(error).__name__}: "
            f"{error}. Every finished run is kept. Start it again with the same command; if it "
            f"stops here once more, the last line of {journal.path} has the details.",
            err=True,
        )
        raise typer.Exit(1) from None


def _tell(text: str, err: bool = False) -> None:
    """A campaign does not depend on anybody listening: its window may be closed."""
    with contextlib.suppress(OSError):
        typer.echo(text, err=err)


def _now_and(text: str) -> None:
    _tell(f"{datetime.now():%-d %b %H:%M}  {text}")


def _next_time(text: str) -> datetime:
    """The next time that the clock here shows ``text``."""
    try:
        at = datetime.strptime(text, "%H:%M")
    except ValueError:
        raise typer.BadParameter("give a time like 07:30") from None
    now = datetime.now().astimezone()
    then = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    return then if then > now else then + timedelta(days=1)


@app.command("run")
def run_command(
    campaign: CampaignName,
    until: Annotated[
        str | None,
        typer.Option("--until", metavar="HH:MM", help="Begin no run that might not end by then."),
    ] = None,
    resume: Annotated[
        bool, typer.Option("--resume", help="Go on after the campaign stopped and asked for you.")
    ] = False,
    enqueue_only: Annotated[
        bool, typer.Option("--enqueue-only", help="Only put the jobs in the queue, and end.")
    ] = False,
    amend_manifest: Annotated[
        bool,
        typer.Option("--amend-manifest", help="Accept that something changed since the first run."),
    ] = False,
    reason: Annotated[
        str | None, typer.Option("--reason", help="Why it changed. The report shows it.")
    ] = None,
) -> None:
    """Run a campaign until it is finished, for days if it has to. Stop it with Ctrl-C at any
    time: the same command goes on where it was."""
    from tryout.campaign.loop import run_campaign

    if amend_manifest != bool(reason and reason.strip()):
        raise typer.BadParameter("--amend-manifest and --reason go together")
    ends = _next_time(until) if until else None
    with _in_plain_words("run", campaign):
        end = run_campaign(campaign, ends, enqueue_only, resume=resume, amend=reason, say=_now_and)
        if end == "stopped":
            raise typer.Exit(1)


@app.command("grade")
def grade_command(campaign: CampaignName) -> None:
    """Grade the runs that have no result yet, and begin none. `run` does this by itself."""
    from tryout.campaign.loop import grade_campaign

    with _in_plain_words("grade", campaign):
        if left := grade_campaign(campaign, say=_now_and):
            typer.echo(f"Not graded: {', '.join(left)}. The log says why.")
            raise typer.Exit(1)
        typer.echo("Every run that is to have a result has one.")


@app.command("status")
def status_command(campaign: CampaignName) -> None:
    """Show how far a campaign is, and what it waits for."""
    from tryout.campaign.status import status

    with _in_plain_words("status", campaign):
        typer.echo(status(campaign))


@app.command("doctor")
def doctor_command(campaign: CampaignName) -> None:
    """Check that everything a campaign needs is there, before it is started for days."""
    from tryout.campaign.doctor import doctor

    with _in_plain_words("doctor", campaign):
        found = doctor(campaign)
        width = max(len(check.name) for check in found)
        for check in found:
            typer.echo(f"{check.mark:<7}  {check.name:<{width}}  {check.said}")
        if any(check.mark == "wrong" for check in found):
            typer.echo('\nNot ready. Put right what is marked "wrong", then look again.')
            raise typer.Exit(1)
        typer.echo(f"\nReady. Start it with `uv run tryout run {campaign}`.")


class SpikePrompt(StrEnum):
    trivial = "trivial"
    web = "web"
    curl = "curl"


class EgressMode(StrEnum):
    log_only = "log-only"
    enforce = "enforce"


@app.command("spike")
def spike_command(
    cli: Annotated[str, typer.Argument(help="claude_code, grok, opencode or fake.")],
    prompt: Annotated[SpikePrompt, typer.Option("--prompt", help="Which spike prompt.")],
    egress: Annotated[EgressMode, typer.Option("--egress", help="Proxy mode.")],
    record: Annotated[
        bool, typer.Option("--record", help="Write a redacted fixture under tests/fixtures/cli.")
    ] = False,
    model: Annotated[str | None, typer.Option("--model", help="Override the model.")] = None,
) -> None:
    """Run one agent once on the toy repo in the sandbox and record what it did."""
    from tryout import spike

    with _ending_as_on_ctrl_c():
        path = spike.run_spike(cli, prompt.value, egress.value, record, model=model)
    typer.echo(str(path))
