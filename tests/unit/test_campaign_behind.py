"""A job that the model's service never lets end. Such a run costs its job nothing, so it could be
made again without an end: the job waits behind the others, and the owner reads what ended its runs
and how to finish without it."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tests.unit import campaign_world as world
from tests.unit.campaign_world import (
    ALL,
    ANSWERED,
    BROKEN,
    ERROR,
    NO_BUDGET,
    NO_CONNECTION,
    NO_ROOM,
    Left,
    Scene,
    recorded,
    relay_says,
)
from tests.unit.test_campaign_full_disk import UNSAVED
from tests.unit.test_campaign_outage import nth, record, runs, scene_in
from tryout import config, freeze
from tryout.campaign import notes, stills
from tryout.campaign.lock import alone
from tryout.campaign.status import status
from tryout.cli import app
from tryout.sandbox import allowance
from tryout.spike import Plan

FIRST, SECOND = ALL[:2]
PAGES = f"campaigns/{world.CAMPAIGN}/days/"
CROWDED = relay_says(ANSWERED, NO_ROOM, exit=1)
# What ends a run after the model had begun to answer.
NEVER: dict[str, Left] = {
    "no room": recorded("no-room"),
    "an error": relay_says(ANSWERED, ERROR, exit=1),
    "replies that break off": relay_says(ANSWERED, *[BROKEN] * 3, NO_BUDGET, exit=1),
}
TOO_LONG: dict[str, Any] = {**ERROR, "upstream_status": 503, "upstream_code": 3006}


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    return scene_in(tmp_path, monkeypatch)


def page(day: int) -> str:
    folder = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days"
    return (folder / f"2026-12-{day}.md").read_text()


def pressed(*_: object) -> None:
    raise KeyboardInterrupt


def plays_for(scene: Scene, **time: float) -> None:
    """The runner works for so long, and then somebody presses Ctrl-C."""
    scene.time.later(pressed, **time)
    with pytest.raises(KeyboardInterrupt):
        scene.run()


# --- Which job comes next ---


@pytest.mark.parametrize("left", NEVER.values(), ids=NEVER)
def test_all_other_jobs_end_with_their_result_in_their_usual_order(
    scene: Scene, left: Left
) -> None:
    """In front, it would keep all of them from their turn for as long as the campaign runs."""
    scene.leaves = {nth(n): left for n in range(1, 14)}
    assert scene.run() == "finished"
    assert scene.names() == [
        *(nth(n) for n in range(1, 4)),
        *ALL[1:],
        *(nth(n) for n in range(4, 15)),
    ]
    # Each of its runs cost it nothing, so in the end it has a result like the others.
    assert scene.graded == [*ALL[1:], nth(14)] and set(scene.jobs().values()) == {"done"}
    assert not (config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "drops.jsonl").exists()
    [said] = [line for line in scene.said if "come first" in line]  # and not after every run
    assert said.startswith("click-1, pass 1 (hosted), has had 3 runs and no result.")


def test_two_such_jobs_take_turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The service may never have room for the first of them, and tomorrow for the second. How many
    runs put a job behind the others is a setting."""
    scene = scene_in(tmp_path, monkeypatch, limits={"behind_after": 2})
    scene.leaves = {nth(n): CROWDED for n in range(1, 40)}
    scene.leaves |= {nth(n, SECOND): CROWDED for n in range(1, 6)}
    plays_for(scene, hours=12)
    in_front = [nth(n, of) for of in (FIRST, SECOND) for n in (1, 2)]
    turns = [nth(n, of) for n in (3, 4, 5, 6) for of in (FIRST, SECOND)]
    assert scene.names()[:15] == [*in_front, *ALL[2:], *turns, nth(7)]
    assert scene.graded == [*ALL[2:], nth(6, SECOND)]


def test_so_it_is_if_the_queue_was_lost_and_is_made_again_from_the_folders(scene: Scene) -> None:
    def cut_off(plan: Plan, use: allowance.Use, staging: Path) -> None:
        pressed()

    scene.leaves = {nth(n): CROWDED for n in range(1, 12)} | {SECOND: cut_off}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    assert scene.names()[2:] == [nth(3), SECOND]
    (config.QUEUE_DIR / f"{world.CAMPAIGN}.sqlite").unlink()
    assert scene.run() == "finished"
    assert scene.names()[4:] == [nth(2, SECOND), *ALL[2:], *(nth(n) for n in range(4, 13))]


# --- What the owner reads of it ---


def test_the_page_says_how_far_each_run_came_and_what_ended_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent may ask for something that the service cannot do. Nobody should have to guess that
    from ten lines that all say that the service failed."""
    scene = scene_in(tmp_path, monkeypatch, samples=3)
    asks_too_much = relay_says(*[ANSWERED] * 14, TOO_LONG, exit=1)
    scene.leaves = {nth(n): asks_too_much for n in range(1, 40)} | {
        nth(2): relay_says(*[NO_CONNECTION] * 5, exit=1),
        nth(4): relay_says(ANSWERED, *[ERROR] * 3, exit=143, timed_out=True),
        nth(5): CROWDED,
        nth(6): CROWDED,
        nth(11): lambda *_: pressed(),
    }
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    head = "click-1, pass 1 (hosted), has had {} runs and no result."
    rows = [
        "| 5 | 14 | the service answered with the error 503, code 3006 |",
        "| 2 | 1 | the service had no room (429) |",
        "| 1 | 0 | no connection to the service |",
        "| 1 | 1 | the service answered with the error 500 |",
    ]
    assert head.format(9) in page(24)  # the other jobs have used a part of the day's allowance
    assert [line for line in page(24).splitlines() if line.startswith("| ")][-4:] == rows
    plays_for(scene, days=2)
    # The eleventh was cut off and left nothing. It is one of them all the same.
    assert [run.run_id for run in runs() if run.ended_at.day == 26] == [nth(12)]
    assert head.format(12) in page(26)
    assert "| 7 | 14 | the service answered with the error 503, code 3006 |" in page(26)
    assert "| 1 | not known | cut off together with the runner |" in page(26)
    assert "the agent may ask for something that the service cannot do" in page(26)
    # The page of an earlier day is still one of that day, also if it is made anew.
    notes.write(world.CAMPAIGN, date(2026, 12, 24))
    assert head.format(9) in page(24)


def test_the_page_has_ten_rows_for_such_a_job_and_one_for_the_rest(scene: Scene) -> None:
    """It may have a hundred runs, and each of them may have come to something else."""
    scene.leaves = {
        nth(n): relay_says(ANSWERED, {**ERROR, "upstream_code": n}, exit=1) for n in range(1, 13)
    }
    scene.leaves[nth(13)] = lambda *_: pressed()
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    said = "| 1 | 1 | the service answered with the error 500, code {} |"
    rows = [*(said.format(n) for n in range(1, 11)), "| 2 | | each something else |"]
    assert "\n".join(["|---|---|---|", *rows, "", "Most of them ended"]) in page(24)


def test_other_jobs_have_no_such_part_on_the_page(scene: Scene) -> None:
    """Ones with many runs that have their result by now, and one that is given up."""
    ours = recorded("fix", void_reason="proxy_not_stopped: it did not answer")
    scene.leaves = {nth(n): CROWDED for n in range(1, 11)}
    scene.leaves |= {nth(n, SECOND): CROWDED for n in range(1, 10)}
    scene.leaves |= {nth(n, ALL[2]): ours for n in range(1, 11)}
    # The runs of the other jobs stand between these faults, so only once three come in a row.
    assert [scene.run(resume=True) for _ in range(2)] == ["stopped", "finished"]
    assert scene.jobs()[nth(10, ALL[2])] == "dropped" and scene.jobs()[nth(11)] == "done"
    assert "3 of 4 jobs have their result" in page(25)
    assert "What came then" in page(24) and "What came then" not in page(25)


def test_nor_has_one_that_had_two_runs(scene: Scene) -> None:
    scene.leaves = {nth(1): CROWDED, nth(2): CROWDED, nth(3): pressed}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    assert scene.names() == [nth(1), nth(2), nth(3)]
    assert "What came then" not in page(24)
    assert "come first" not in status(world.CAMPAIGN)


def test_nor_has_one_whose_task_was_dropped(scene: Scene) -> None:
    """It is not made again."""
    scene.leaves = {nth(n): CROWDED for n in range(1, 60)}
    plays_for(scene, hours=9)
    assert "What came then" in page(24)
    freeze.drop_task("click-1", "a fault of ours")
    assert scene.run() == "finished"
    assert "What came then" not in page(24)


def test_status_and_the_page_say_how_to_finish_if_nothing_else_is_left(scene: Scene) -> None:
    """The campaign would go on without an end, and only a person can say that it is enough."""
    seen: list[str] = []
    for hours in (2.05, 12.25):  # after its third run, and after more than ten
        scene.time.later(lambda: seen.append(status(world.CAMPAIGN)), hours=hours)
    scene.leaves = {nth(n): CROWDED for n in range(1, 60)}
    plays_for(scene, hours=14.25)
    build = f"build the report with `uv run tryout report --campaign {world.CAMPAIGN}`"
    assert "Now: click-2, pass 1 of 2" in seen[0] and "Only" not in seen[0]
    number = seen[1].partition("click-1, pass 1 (hosted), after ")[2].partition(" runs")[0]
    assert int(number) > 10 and "Only 1 job is left" in seen[1]
    assert f"To finish without it, stop the runner with Ctrl-C and {build}" in seen[1]
    # What it waits for comes before that.
    assert seen[1].index("stood still since") < seen[1].index("Only 1 job is left")
    # Now nobody is at work.
    tried = len(scene.names()) - len(ALL[1:])
    for said in (page(24), status(world.CAMPAIGN)):
        assert "Only 1 job is left, and no run of it has given a result: click-1, pass 1 " in said
        assert f"after {tried} runs" in said and f"To finish without it, {build}" in said
    where = "says what ended its runs."
    assert where in status(world.CAMPAIGN) and where not in page(24)


def test_so_they_do_of_several(scene: Scene) -> None:
    scene.leaves = {nth(n): CROWDED for n in range(1, 60)}
    scene.leaves |= {nth(n, SECOND): CROWDED for n in range(1, 60)}
    plays_for(scene, hours=30)
    said = status(world.CAMPAIGN)
    assert "Only 2 jobs are left, and no run of them has given a result: click-1, pass 1 " in said
    assert "; click-2, pass 1 (hosted), after " in said and "finish without them" in said


def test_a_run_that_is_going_on_is_not_counted_yet(scene: Scene) -> None:
    """The tenth may be the one that ends well."""
    seen: list[str] = []

    def looks(plan: Plan, use: allowance.Use, staging: Path) -> None:
        seen.append(status(world.CAMPAIGN))
        CROWDED(plan, use, staging)

    scene.leaves = {nth(n, ALL[-1]): CROWDED for n in range(1, 10)}
    scene.leaves |= {nth(10, ALL[-1]): looks, nth(11, ALL[-1]): looks}
    assert scene.run() == "finished"
    assert "Only" not in seen[0] and "after 10 runs" in seen[1]


def test_it_waits_as_long_as_after_any_other_failure(scene: Scene) -> None:
    scene.leaves = {nth(n): CROWDED for n in range(1, 13)}
    assert scene.run() == "finished"
    waited = [record(nth(n + 1)).started_at - record(nth(n)).ended_at for n in (1, 9, 11, 12)]
    assert waited == [timedelta(minutes=30)] * 4


def test_three_runs_without_a_result_put_a_job_behind_the_others(scene: Scene) -> None:
    seen: list[str] = []

    def looks(plan: Plan, use: allowance.Use, staging: Path) -> None:
        notes.write(world.CAMPAIGN, date(2026, 12, 24))
        seen.extend((status(world.CAMPAIGN), page(24)))
        recorded("fix")(plan, use, staging)

    scene.leaves = {nth(n): CROWDED for n in range(1, 4)} | {SECOND: looks}
    assert scene.run() == "finished"
    assert scene.names() == [nth(1), nth(2), nth(3), *ALL[1:], nth(4)]
    head = "click-1, pass 1 (hosted), has had 3 runs and no result."
    [said] = [line for line in scene.said if "come first" in line]
    assert said.startswith(head)
    # ``status`` names it and the page, and the page has its table.
    assert head in seen[0] and f"{PAGES}2026-12-24.md says what ended its runs." in seen[0]
    assert head in seen[1] and "What came then" in seen[1]


FAILS = NEVER["an error"]
DOWN = relay_says(NO_CONNECTION, exit=1)


@pytest.mark.parametrize(
    ("ended", "its_doing"),
    [
        ([DOWN] * 4, False),
        ([CROWDED] * 4, False),
        ([FAILS] * 4, True),
        ([FAILS, FAILS, FAILS, CROWDED], True),
        ([FAILS, FAILS, CROWDED, CROWDED], False),
    ],
    ids=["no connection", "no room", "it fails", "mostly fails", "half"],
)
def test_the_agent_is_suspected_only_after_errors_of_the_service(
    scene: Scene, ended: list[Left], its_doing: bool
) -> None:
    scene.leaves = {nth(n): left for n, left in enumerate(ended, 1)} | {nth(5): pressed}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    notes.write(world.CAMPAIGN, date(2026, 12, scene.time.now().day))
    said = page(scene.time.now().day)
    assert "has had 4 runs and no result." in said
    assert ("more runs will not help" in said) is its_doing
    assert ("the next run may well give a result" in said) is not its_doing


@pytest.mark.parametrize("jobs", [3, 4])
def test_status_gives_many_waiting_jobs_one_line(scene: Scene, jobs: int) -> None:
    """An outage hits them all. Why the campaign stands still is what the owner looks for."""
    seen: list[str] = []
    scene.leaves = {nth(n, of): CROWDED for of in ALL[:jobs] for n in range(1, 4)}
    scene.leaves |= {nth(4, of): pressed for of in ALL}
    scene.service = lambda: None
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    with alone(world.CAMPAIGN):
        scene.time.pass_(minutes=1)
        kept = stills.Stills(world.CAMPAIGN, str, lambda day: None)
        kept.read()
        kept.start()
        kept.begin("Docker does not answer", "Start Docker Desktop.")
        seen.append(status(world.CAMPAIGN))
    [said] = seen
    lines = said.splitlines()
    paragraphs = [line for line in lines if "come first" in line]
    if jobs == 3:
        assert len(paragraphs) == 3
    else:
        assert not paragraphs
        [one] = [line for line in lines if line.startswith("4 jobs have had 3 runs or more")]
        assert "say what ended" in one
    first = next(at for at, line in enumerate(lines) if "had 3 runs" in line)
    assert said.index("Docker does not answer") < said.index(lines[first])


def test_status_points_to_no_page_that_says_nothing_of_the_job(scene: Scene) -> None:
    """Its third run was cut off, and left nothing that a page could tell."""

    def cut_off(plan: Plan, use: allowance.Use, staging: Path) -> None:
        pressed()

    scene.leaves = {nth(1): CROWDED, nth(2): CROWDED, nth(3): cut_off}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    scene.leaves = {SECOND: cut_off}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    said = status(world.CAMPAIGN)
    assert "has had 3 runs and no result" in said
    assert "what ended" not in said and "page of the day" not in said


def test_the_report_that_status_names_can_be_built(scene: Scene) -> None:
    scene.leaves = {nth(n): CROWDED for n in range(1, 60)}
    plays_for(scene, hours=14)
    command = f"tryout report --campaign {world.CAMPAIGN}"
    assert command in status(world.CAMPAIGN)
    built = CliRunner().invoke(app, command.split()[1:])
    assert built.exit_code == 0, built.output


@pytest.mark.parametrize("lost", [3, 2], ids=["most", "half"])
def test_an_agent_that_fills_the_disk_itself_is_named(scene: Scene, lost: int) -> None:
    full = recorded("fix", void_reason=UNSAVED, disk_full=True)
    scene.leaves = {nth(n): full if n <= lost else CROWDED for n in range(1, 5)}
    scene.leaves |= {nth(5): pressed}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    notes.write(world.CAMPAIGN, scene.time.now().date())
    said = page(scene.time.now().day)
    assert "has had 4 runs and no result." in said
    assert ("or this agent does so itself" in said) is (lost == 3)
    assert ("the next run may well give a result" in said) is (lost == 2)
