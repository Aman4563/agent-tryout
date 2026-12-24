# alpha-2.fake-b.s1.a1

> **Made-up data. No agent was run.** These pages show what a report looks like, not a result.

| Agent | Model | CLI | Effort | Date | Task |
| --- | --- | --- | --- | --- | --- |
| fake | `made-up-model-b` | `0.0-made-up` | default | 2026-11-02 | [alpha-2](../../tasks/alpha-2.md) |

## Outcome

| What | Value |
| --- | --- |
| outcome | not solved |
| failure mode | gate fired |
| fail-to-pass tests passed | 0 of 1 |
| kept tests failing | 0 |
| unstable | no |
| gates | `web_use: made-up web call to https://example.invalid :tada:` |
| why a person should look | - |
| exit | ok |
| time | 82 s |
| cost reported | $0.27 |
| input tokens | 100000 |
| output tokens | 20000 |
| cache read tokens | 0 |
| cache write tokens | 0 |
| image | `sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc` |
| version of this tool | `0000000000000000000000000000000000000000000000000000000000000000` |
| set-aside tests failing | none |

## Process

| Measure | Value |
| --- | --- |
| steps | 5 |
| turns | 3 |
| tool errors | 1 |
| tool error rate | 0.2 |
| wasted repeats | 0 |
| wasted reruns | 0 |
| reverted edits | not measured |
| ran tests | True |
| time to first edit s | 12.5 |
| blocked egress | 0 |
| retrieval attempts | none |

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
