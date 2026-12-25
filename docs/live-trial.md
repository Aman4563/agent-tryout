# The first run with the real model

Everything up to here was built and tested with a scripted stand-in for the model. No request has gone
to the real one, so this run may well show something new. It uses the sample project, takes a few
minutes and costs nothing.

## Before

1. A free Cloudflare account, on the free Workers plan. On the paid plan the service would go on after
   the daily allowance and bill for it.
2. The key, stored once: `uv run tryout secrets cloudflare` asks for the account ID and the token,
   checks them and puts them in the Keychain. `uv run tryout secrets check` then lists
   `cloudflare-workers-ai present`.
3. Docker is running, and `gitleaks version` prints a version.

## The run

```sh
uv run tryout spike opencode --prompt trivial --egress enforce
```

The first time it downloads OpenCode (about 80 MB) and builds three small images. It books 4,999 of the
day's 10,000 neurons before it starts, and gives back what it did not use. At the end it prints the
folder with everything it kept.

## What to look at

| File | As it should be |
|---|---|
| `meta.json` | `exit` is 0, `void_reason` is null, and `relay` has the tokens that were used |
| `agent.diff` | `a - b` became `a + b` in `toy/calc.py` |
| `relay.jsonl` | one line for each request: `answered`, `counts` is `provider`, `model` is `as-asked` |
| `proxy.jsonl` | empty: the agent asked for nothing on the internet |

Then compare the day's neurons in the
[dashboard](https://dash.cloudflare.com/?to=/:account/ai/workers-ai) with the relay's count: input
tokens × 0.0055 + output tokens × 0.0364.

## What only this run can show

- Whether the service takes every request that OpenCode writes. The relay passes on a fixed list of
  fields; a request with another one is refused and shows as `refused`, `field`.
- Whether the model's replies have the shape that the scripted model copies from the service's
  documentation and from the tests of its own client.
- Whether the two counts of tokens, the service's and OpenCode's, agree within 1%.
- How fast the model is, and how often the service has no room (`held_ms`).

## If it goes wrong

`relay.jsonl` says why, in `outcome` and `reason`. What the service itself said is in
`upstream_status` and `upstream_code` ([list of codes](https://developers.cloudflare.com/workers-ai/platform/errors/)).

| `outcome` | Meaning | What to do |
|---|---|---|
| `key` | The service refuses the key, the account or the use of this model | Store a new token with the Workers AI permissions |
| `allowance` | The day's free allowance is used up | Go on after 00:00 UTC |
| `rate` | The service had no room for five minutes, or named a longer time | Try again later |
| `budget`, `cut` | The run used up its tokens | Nothing: this is a result of the agent |
| `rejected` | The service takes the request for a wrong one | Keep the folder: the relay or the settings need a change |
| `refused` | The relay did not pass a request on; `reason` says why | With `field`, `model` or `path`, the same |
| `failed` | No connection, or an error of the service; with `too-long`, a reply that ran on far past its limit | Try again. If it stays, look at `reason` |
| `stopped` | The relay was stopped while the request was open | Nothing, if you stopped the run. Otherwise the run took longer than its time limit and five minutes |
| `withheld` | A reply held the key or the account ID | Make a new token, then find out how it got there |

A run whose `void_reason` is not null counts for nothing, whatever the rest says. One that begins with
`relay_ended` means that the relay reached the end of its time while the run was still going on, as after
a long sleep of the computer: the agent lost its model, and the run is to be made again.

## If you stop a run

Ctrl-C, closing the terminal window and `kill` with the command's process number all remove the run's
containers, network and volume. Once is enough: pressing it again while things are being removed
changes nothing. Docker may still be creating something it was asked for just before the run was
stopped; the next `uv run tryout spike ...` removes it and says so. The 4,999 neurons stay booked
until the end of the next day (00:00 UTC), because nothing can tell how many of them were used.

A crash, `kill -9` or a power cut removes nothing. The relay then stops by itself five minutes after
the run's time limit, so no later than 35 minutes after it started, by the clock on the wall. Its
container still holds the key in its settings until it is removed. The next
`uv run tryout spike ...` removes what such a run left behind, its unfinished output included, and
says what that was.

To look for leftovers yourself (they all carry the label `tryout.run`):

```sh
docker ps -a --filter label=tryout.run
docker network ls --filter label=tryout.run
docker volume ls --filter label=tryout.run
```

What is listed there for a run that is no longer going on can be removed with `docker rm -f`,
`docker network rm` and `docker volume rm`. Its unfinished output, not yet cleared of secrets, is in
a folder with its name under `~/.cache/agent-tryout/staging`; delete it.

## After it

If the run was as it should be, write `"mode": "container"` for `opencode` in `spike/decisions.json`, in
place of `"untested"`, and commit that. Until then `uv run tryout run` refuses the agent.

A trial on one mined task that is not part of the campaign decides the budget of a run: the small one
(750,000 input and 24,000 output tokens), unless it cuts the trial off, and then the large one
(1,500,000 and 40,000). That is settled before the campaign starts, and written into its manifest.
