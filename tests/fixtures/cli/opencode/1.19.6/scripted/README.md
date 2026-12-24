# Recordings: OpenCode's real output, with scripted model replies

OpenCode 1.19.6 wrote these logs while it worked in the sandbox on a small sample project. **No model took part.** Its replies were written by hand (`tests/e2e/scenarios.py`) to make OpenCode show everything its log can hold: each of its tools, calls that go wrong, and the ways a run can end. The token counts are made up by the script too. So nothing here says how well a model works.

What is real is the program, its tools, the relay and what they wrote down. The logs hold text of OpenCode's own; its license is in [NOTICE](NOTICE).

| Recording | What happens in it |
|---|---|
| `fix` | It reads, fixes, tests and answers |
| `every-tool` | Each tool it offers, two calls in one reply, and a subagent with a call of its own |
| `edits` | An edit that fails, a good one, the same undone, one in several places, a new file |
| `wrong-calls` | Web tools it does not have, an unknown tool, broken and wrong arguments, a command that fails and one that takes too long |
| `cut-in-a-call` | A reply gets too long in the middle of a call |
| `words` | It says, and a command prints, what a refusal by the provider sounds like |
| `throttled`, `no-room` | The provider has no room for a moment, or for an hour |
| `allowance`, `refused-key` | The day's free allowance is used up, or the key is refused |
| `out-of-budget`, `cut-by-budget` | The run's tokens are used up between two replies, or in one |
| `errors-that-pass` | An error of the provider, and replies that break off in a text and in a call |
| `long-history` | The history gets too long and is summed up |
| `out-of-time`, `held-out-of-time`, `subagent-out-of-time` | The time is up during a reply, while the relay waits for the provider, or while a subagent works |
| `cut-in-a-line` | It is killed for writing too much, in the middle of a line |

In each folder:

- `native.ndjson`, `stderr.log`: what OpenCode printed
- `exports/0.out`: all its sessions, as it exports them
- `relay.jsonl`: the relay's log
- `proxy.jsonl`: connections it asked for. It is empty in all of them
- `agent.diff`: the change it left
- `meta.json`: how the run went
- `expected.trajectory.jsonl`: what the log reader makes of it, read through by hand before it went in

To record them again, run the workflow "Recordings" and put its artifact here. Then write the expected files anew with `UPDATE_GOLDEN=1 uv run pytest tests/unit/test_normalize.py`, and read the difference.
