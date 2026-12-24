# alpha-1

> **Made-up data. No agent was run.** These pages show what a report looks like, not a result.

[Pull request 1](https://github.com/example/made-up-alpha/pull/1)

| Label | Value |
| --- | --- |
| ai coauthored | False |
| solution in statement | False |
| weak tests | True |
| interface note | True |
| hint | none |

The agent starts from commit `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`.

## Results

| Config | Campaign | Sample | Attempt | Outcome |
| --- | --- | --- | --- | --- |
| fake-a | made-up-main | 1 | 1 | [solved](../runs/made-up-main/alpha-1.fake-a.s1.a1.md) |
| fake-a | made-up-trial | 1 | 1 | [solved](../runs/made-up-trial/alpha-1.fake-a.s1.a1.md) |
| fake-b | made-up-main | 1 | 1 | [not solved](../runs/made-up-main/alpha-1.fake-b.s1.a1.md) |
| fake-c | made-up-main | 1 | 1 | [not solved](../runs/made-up-main/alpha-1.fake-c.s1.a1.md) |
| fake-d | made-up-main | 1 | 1 | [not solved](../runs/made-up-main/alpha-1.fake-d.s1.a1.md) |

## Statement

```text
Made-up issue alpha-1: `add(2, 2)` returns 5.
See <b>this</b> @nobody.
```

## The merged fix

```diff
--- a/src/calc.py
+++ b/src/calc.py
@@ -1 +1 @@
-old
+new
```

## Fail before the fix, pass after (1)

```text
tests/test_calc.py::test_add
```

## Keep passing (1)

```text
tests/test_calc.py::test_zero
```

---

Made-up data. No agent was run. `tryout report` refuses synthetic runs, so only the report's own tests can build this.
