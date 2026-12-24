"""Writes tests/fixtures/report: a made-up repo root. Every number in it is invented.

uv run python scripts/make_report_fixtures.py
"""

import json
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from tryout import config
from tryout import schema as s
from tryout.report.build import build_report

root = Path(__file__).resolve().parents[1] / "tests/fixtures/report"
shutil.rmtree(root, ignore_errors=True)


def put(rel, data):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else data.model_dump_json(indent=2) + "\n")


TASKS = [f"alpha-{i}" for i in range(1, 5)] + [f"beta-{i}" for i in range(1, 5)]
DROPPED = "beta-9"
EXTRA = "tests/test_calc.py::test_extra"
for task_id in [*TASKS, DROPPED]:
    slug, pr = task_id.split("-")
    merged = datetime(2026, 2 if slug == "alpha" else 10, int(pr), tzinfo=UTC)
    folder = f"tasks/{slug}/{task_id}"
    put(
        f"{folder}/task.json",
        s.TaskSpec(
            schema_version=1,
            id=task_id,
            repo=f"example/made-up-{slug}",
            slug=slug,
            pr=int(pr),
            issue=100 + int(pr),
            base_sha="a" * 40,
            merge_sha="b" * 40,
            merged_at=merged,
            issue_created_at=merged - timedelta(days=9),
            first_commit_at=merged - timedelta(days=2),
            statement=f"Made-up issue {task_id}: `add(2, 2)` returns 5.\nSee <b>this</b> @nobody.",
            interface_names=["add"],
            src_lines=3,
            files=["src/calc.py"],
            labels=s.TaskLabels(
                ai_coauthored=False,
                solution_in_statement=False,
                weak_tests=True if task_id in ("alpha-1", "beta-1") else None,
                interface_note=True,
            ),
        ),
    )
    put(f"{folder}/code.patch", "--- a/src/calc.py\n+++ b/src/calc.py\n@@ -1 +1 @@\n-old\n+new\n")
    put(f"{folder}/test.patch", "--- a/tests/test_calc.py\n+++ b/tests/test_calc.py\n")
    dropped = task_id == DROPPED
    put(
        f"{folder}/validation.json",
        s.Validation(
            schema_version=1,
            task_id=task_id,
            image_digest="sha256:" + "c" * 64,
            f2p=["tests/test_calc.py::test_add"],
            p2p=["tests/test_calc.py::test_zero"],
            flaky_dropped=[],
            gold_resolves=True,
            empty_resolves=False,
            profile_ok=True,
            mutants=[],
            status="dropped" if dropped else "valid",
            drop_reason="flaky_f2p" if dropped else None,
            set_aside=[s.SetAside(test=EXTRA, group="f2p", reason="made-up: nobody asked for it")]
            if task_id == "beta-2"
            else [],
            incomplete_fix=s.Trial(
                resolves=False,
                rejected_by_f2p=["tests/test_calc.py::test_add"],
                rejected_by_p2p=[],
                changed=1,
            ),
        ),
    )

CONFIGS = {
    "fake-a": "made-up-model-a",
    "fake-b": "made-up-model-b",
    "fake-c": "made-up-model-c",
    "fake-d": "made-up-model-d",
}
# Two configs say what they were limited to and who hosted them; two do not.
RECORDED = {
    "limits": s.TokenLimits(
        budget_input=2_000_000, budget_output=200_000, context=128_000, output=16_000
    ),
    "endpoint": "Made-up Host",
}
cfgs = [
    s.AgentConfig(
        id=c,
        agent="fake",
        model=m,
        effort=None,
        max_budget_usd=None,
        max_turns=None,
        extra_args=[],
        **(RECORDED if c in ("fake-a", "fake-b") else {}),
    )
    for c, m in CONFIGS.items()
]


def campaign(name, headline, tasks, configs, samples=1):
    put(
        f"campaigns/{name}.yaml",
        yaml.safe_dump(
            s.Campaign(
                schema_version=1,
                id=name,
                headline=headline,
                task_ids=tasks,
                frozen_hash="d" * 64,
                configs=configs,
                samples=samples,
                model_pins={},
            ).model_dump(mode="json"),
            sort_keys=False,
        ),
    )


# Three passes are planned and one is in.
campaign("made-up-main", True, [*TASKS, DROPPED, "alpha-9"], cfgs, samples=3)
# As the freeze step and the job queue write them.
put(
    "tasks/drops.jsonl",
    json.dumps(
        {
            "task_id": "alpha-9",
            "reason": "made-up: its image no longer builds",
            "at": "2026-10-20T12:00:00+00:00",
        }
    )
    + "\n",
)
put(
    "campaigns/made-up-main/drops.jsonl",
    json.dumps(
        {
            "job_id": "made-up-main/alpha-2/fake-b/s2",
            "task_id": "alpha-2",
            "config_id": "fake-b",
            "reason": "made-up: out of attempts, see https://example.invalid :tada:",
            "attempts": 3,
            "at": "2026-11-02T12:00:00+00:00",
        }
    )
    + "\n",
)
campaign("made-up-trial", False, ["alpha-1"], cfgs[:1])
put(
    "campaigns/made-up-main/manifest.json",
    s.Manifest(
        schema_version=1,
        campaign="made-up-main",
        tool_sha="0" * 64,
        cli={},
        images={},
        configs=cfgs,
        frozen_hash="d" * 64,
        bootstrap_seed=4563,
        engine={"processors": 0, "memory_bytes": 0},
        campaign_file="0" * 64,
        amendments=[{"day": "2026-11-02", "reason": "made-up amendment"}],
    ),
)


# Text that tries to be a link, a picture, a mention, markup, another cell and another row.
HOSTILE = (
    "grep 'a\\|b' | [click](https://example.invalid) :tada: @nobody <img src=x> ``` $x$ \u202e"
    "\n| solved | yes |"
)


def run(camp, task, cfg, verdict="solved", mode=None, attempt=1, exit_="ok", unstable=False):
    rid = f"{task}.{cfg}.s1.a{attempt}"
    n = len(task) + attempt
    start = datetime(2026, 11, 1 + TASKS.index(task) % 3 if task in TASKS else 4, 12, tzinfo=UTC)
    free = cfg == "fake-c"
    unknown = cfg == "fake-d" and task == "beta-2"
    cost = None if unknown else 0.0 if free else 0.25 + 0.01 * int(task[-1])
    folder = f"runs/{camp}/{rid}"
    put(
        f"{folder}/run.json",
        s.RunRecord(
            schema_version=1,
            run_id=rid,
            campaign=camp,
            task_id=task,
            config_id=cfg,
            sample=1,
            attempt=attempt,
            isolation="container",
            cli_version="0.0-made-up",
            cli_sha256="f" * 64,
            image_digest="sha256:" + "c" * 64,
            model_id_reported=CONFIGS[cfg],
            started_at=start,
            ended_at=start + timedelta(seconds=60 + n),
            wall_s=60.0 + 7 * int(task[-1]) + n,
            exit=exit_,
            exit_code=0,
            harness_reason="made up" if exit_ == "harness_error" else None,
            timed_out=exit_ == "timeout",
            synthetic=True,
            tool_sha="0" * 64,
            usage=s.Usage(
                input_tokens=100_000,
                output_tokens=20_000,
                cache_read_tokens=0,
                cache_write_tokens=0,
                cost_usd=cost,
                cost_source="free" if free else "unknown" if unknown else "cli",
                model_ids=[CONFIGS[cfg]],
                duration_ms=1000,
                sources_agree=True,
            ),
        ),
    )
    if exit_ == "harness_error":
        return
    mode = mode or {"solved": "resolved", "unread": "unread"}.get(verdict, "incomplete")
    gates = (
        [s.GateHit(gate="web_use", evidence="made-up web call to https://example.invalid :tada:")]
        if mode == "gate_fail"
        else []
    )
    # All of fake-d's runs and one of fake-a's have nothing measured.
    measured = not (cfg == "fake-d" or (cfg == "fake-a" and task == "alpha-2"))
    process = s.ProcessMetrics(**dict.fromkeys(s.ProcessMetrics.model_fields))
    if measured:
        fetched = ["curl made-up"] if cfg == "fake-a" and task == "alpha-1" else []
        process = s.ProcessMetrics(
            steps=5 + n % 4,
            turns=3,
            tool_errors=1,
            tool_error_rate=0.2,
            wasted_repeats=0,
            wasted_reruns=0,
            reverted_edits=None,
            ran_tests=True,
            time_to_first_edit_s=12.5,
            blocked_egress=0,
            retrieval_attempts=fetched,
        )
    put(
        f"{folder}/grading.json",
        s.Grading(
            schema_version=1,
            run_id=rid,
            verdict=verdict,
            gates=gates,
            review=["made-up: compares with the test's own value"] if verdict == "unread" else [],
            f2p_passed=int(verdict != "not_solved"),
            f2p_total=1,
            p2p_failed=[],
            discarded_test_edits=[],
            protected_edits_removed=[],
            collection_error=False,
            failure_mode=mode,
            unstable=unstable,
            process=process,
            refused_because=f"made-up: {HOSTILE}" if mode == "refused" else None,
            set_aside_failed=[EXTRA] if (task, cfg) == ("beta-2", "fake-c") else [],
        ),
    )
    events = [
        ("tool_call", "shell", "Bash", "pytest -q | tail -1 <script>", False, None),
        ("tool_result", "shell", "Bash", None, True, 1),
        ("tool_call", "edit", "Edit", "src/calc.py @nobody https://example.invalid", False, None),
        ("tool_call", "shell", "Bash", HOSTILE, False, None),
    ]
    put(
        f"{folder}/trajectory.jsonl",
        "".join(
            s.Event(
                t=1.5 * i,
                kind=k,
                tool=tool,
                raw_tool=raw,
                input=inp,
                input_sha256=None,
                output=None,
                output_sha256=None,
                is_error=err,
                exit_code=code,
                tokens=None,
            ).model_dump_json()
            + "\n"
            for i, (k, tool, raw, inp, err, code) in enumerate(events)
        ),
    )
    put(
        f"{folder}/agent.diff",
        ""
        if mode == "no_change"
        else "diff --git a/src/calc.py b/src/calc.py\n@@ -1 +1 @@\n-old\n+```new\n",
    )


for i, task in enumerate(TASKS):
    a_said = "unread" if task == "beta-4" else "solved"
    # One solved run had run out of time.
    run("made-up-main", task, "fake-a", a_said, exit_="timeout" if task == "alpha-3" else "ok")
    b_mode = {0: "timeout", 1: "gate_fail", 2: "no_change"}.get(i)
    b_exit = "timeout" if i == 0 else "ok"
    run("made-up-main", task, "fake-b", "not_solved", mode=b_mode, unstable=i == 5, exit_=b_exit)
    c_mode, c_exit = ("out_of_memory", "oom") if i == 0 else (None, "ok")
    c_said = "solved" if i % 4 else "not_solved"
    attempt = 2 if i == 2 else 1
    run("made-up-main", task, "fake-c", c_said, mode=c_mode, attempt=attempt, exit_=c_exit)
    d_mode, d_exit = {
        0: ("over_limit", "over_limit"),
        2: ("out_of_budget", "out_of_budget"),
        4: ("refused", "ok"),
        6: ("tests_hung", "ok"),
    }.get(i, (None, "ok"))
    d_said = "solved" if i % 2 else "not_solved"
    run("made-up-main", task, "fake-d", d_said, mode=d_mode, exit_=d_exit)
run("made-up-main", "alpha-3", "fake-c", "not_solved", exit_="harness_error")
# The dropped task's runs failed, so leaving it out raises the rates.
for cfg in ("fake-a", "fake-b", "fake-c"):
    run("made-up-main", DROPPED, cfg, "not_solved")
run("made-up-trial", "alpha-1", "fake-a")

put(
    "data/prices.yaml",
    yaml.safe_dump(
        [
            {
                "match": "made-up-model-c",
                "input_per_m": 1.0,
                "output_per_m": 2.0,
                "cache_read_per_m": 0.1,
                "cache_write_per_m": 1.25,
                "source": "https://example.invalid/made-up-prices",
                "checked": "2026-11-01",
            }
        ]
    ),
)
put(
    "data/model_cutoffs.yaml",
    yaml.safe_dump(
        [
            {
                "match": "made-up-model-a",
                "cutoff": "2026-06",
                "source": "https://example.invalid/made-up-cutoff",
                "checked": "2026-11-01",
            }
        ]
    ),
)
put("README.txt", "Made up. No agent was run, and no number here is a result.\n")


def page():
    """The whole report of these runs, kept so that it can be read where it is rendered."""
    shown = root.parent / "report-page"
    shutil.rmtree(shown, ignore_errors=True)
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        shutil.copytree(root, repo)
        config.REPO_ROOT = repo
        campaigns = ["made-up-main", "made-up-trial"]
        build_report(campaigns, repo / "runs", repo / "report", None, allow_synthetic=True)
        shutil.copytree(repo / "report", shown)


page()
