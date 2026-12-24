# beta-1.fake-d.s1.a1

> **Made-up data. No agent was run.** These pages show what a report looks like, not a result.

| Agent | Model | CLI | Effort | Date | Task |
| --- | --- | --- | --- | --- | --- |
| fake | `made-up-model-d` | `0.0-made-up` | default | 2026-11-02 | [beta-1](../../tasks/beta-1.md) |

## Outcome

| What | Value |
| --- | --- |
| outcome | not solved |
| failure mode | passed, then turned down |
| fail-to-pass tests passed | 0 of 1 |
| kept tests failing | 0 |
| unstable | no |
| gates | none |
| why a person should look | - |
| exit | ok |
| time | 74 s |
| cost reported | $0.26 |
| input tokens | 100000 |
| output tokens | 20000 |
| cache read tokens | 0 |
| cache write tokens | 0 |
| image | `sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc` |
| version of this tool | `0000000000000000000000000000000000000000000000000000000000000000` |
| turned down because | ````made-up: grep 'a\\|b' \| [click](https://example.invalid) :tada: @nobody <img src=x> ``` $x$   \| solved \| yes \|```` |
| set-aside tests failing | none |

## Process

| Measure | Value |
| --- | --- |
| steps | not measured |
| turns | not measured |
| tool errors | not measured |
| tool error rate | not measured |
| wasted repeats | not measured |
| wasted reruns | not measured |
| reverted edits | not measured |
| ran tests | not measured |
| time to first edit s | not measured |
| blocked egress | not measured |
| retrieval attempts | not measured |

## Timeline

| t (s) | Tool | Raw tool | Input | Exit or error |
| --- | --- | --- | --- | --- |
| 0.0 | shell | `Bash` | `pytest -q \| tail -1 <script>` |  |
| 1.5 | shell | `Bash` |  | error exit 1 |
| 3.0 | edit | `Edit` | `src/calc.py @nobody https://example.invalid` |  |
| 4.5 | shell | `Bash` | ````grep 'a\\|b' \| [click](https://example.invalid) :tada: @nobody <img src=x> ``` $x$   \| solved \| yes \|```` |  |

## Final diff

````diff
diff --git a/src/calc.py b/src/calc.py
@@ -1 +1 @@
-old
+```new
````

---

Made-up data. No agent was run. `tryout report` refuses synthetic runs, so only the report's own tests can build this.
