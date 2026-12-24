# beta-4

> **Made-up data. No agent was run.** These pages show what a report looks like, not a result.

[Pull request 4](https://github.com/example/made-up-beta/pull/4)

| Label | Value |
| --- | --- |
| ai coauthored | False |
| solution in statement | False |
| weak tests | unknown |
| interface note | True |
| hint | none |

The agent starts from commit `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`.

## Results

| Config | Campaign | Sample | Attempt | Outcome |
| --- | --- | --- | --- | --- |
| fake-a | made-up-main | 1 | 1 | [passes, not yet read by a person](../runs/made-up-main/beta-4.fake-a.s1.a1.md) |
| fake-b | made-up-main | 1 | 1 | [not solved](../runs/made-up-main/beta-4.fake-b.s1.a1.md) |
| fake-c | made-up-main | 1 | 1 | [solved](../runs/made-up-main/beta-4.fake-c.s1.a1.md) |
| fake-d | made-up-main | 1 | 1 | [solved](../runs/made-up-main/beta-4.fake-d.s1.a1.md) |

## Statement

```text
Made-up issue beta-4: `add(2, 2)` returns 5.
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
