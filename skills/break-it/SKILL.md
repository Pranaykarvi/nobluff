---
name: break-it
description: Checks the claim "it handles any input" by running thousands of awkward inputs through a function, testing rules that must always hold, and shrinking each failure to its smallest input with a regression test to paste. Works on Python directly and on other languages through a small adapter. Use for parsers, formatters, validators, encoders, money and date maths, sorting, merging or anything that takes user input, or when the user says "it handles any input", "try to break this", "fuzz this", "what edge cases did I miss?" or "is this robust?". Not for reviewing code for bugs (use prove-bugs), comparing two versions of the code, UI, load testing, or code that can't run without live services.
---

# Break It

Hand-picked examples share the author's blind spots. State a rule instead.

`BREAK` means `python3 <this skill's folder>/scripts/breakit.py`. Run it from the project root. It works in a temporary copy, with the active virtual environment or the project's `.venv`. If a module is missing, add `--python PATH`, the project's Python.

`.env` files, links that lead outside the project and credentials in the environment are left out (it says so). Options: `--with-env-file`, `--keep-env NAME`, `--env NAME=VALUE`. The code can still reach the network, services on this machine and absolute paths. Fake them. `--here` runs on the real files. `node_modules` and `.venv` are links to the real ones, so never install packages from the copy.

1. **Collect promises before opening the code.** `BREAK --docs src/durations.py` prints signatures and docstrings only, for Python. Elsewhere read the README and type definitions. Add the issue, callers and tests. Note where each promise came from. If the only source is the code, ask the user or call it an assumption.
2. **Turn promises into rules.** Is there a way back? What range can the answer be in? Should order, or running it twice, matter? Is there a slow, obvious way to the answer? Which errors may it raise?
3. **Sort the inputs.** The docs decide.
   - Valid: generate these for most rules.
   - Invalid with a stated error: use `b.rejects`.
   - Not mentioned: use a separate property. A failure there is a question, not a bug.
   - Ruled out ("caller must pass a sorted list"): don't generate it.
   - **Always write one rule, from the docs, for what empty and nonsense input returns** (`None`? an error?). "None or a duration" misses empty text giving zero.
4. **Write `.nobluff/spec.py`.** Read `references/spec.md` first for all rules, generators and the adapter for other languages.
   ```python
   import breakit as b
   from durations import fmt, parse

   b.round_trip("duration round trip", b.ints(0, 10**9), fmt, parse)
   b.never_crashes("parse survives text", b.one_of(b.text(), b.near(["1h30m"])), parse, allow=[ValueError])
   ```
5. **Look at the inputs:** `BREAK .nobluff/spec.py --sample 10`. Then **run** `BREAK .nobluff/spec.py`. Exit 0: held. 1: something broke. 2: could not check, which is never a pass.
6. **Prove the rules can fail:** `BREAK .nobluff/spec.py --can-fail` damages the code's answers and shows which properties notice. Rewrite any marked `NO`. For `?`, break a scratch copy by hand. "Misses slightly wrong answers" means you need a stricter rule beside it.
7. **Judge each failure** against the promise. The code, the docs or your rule may be wrong. A shared cause it lists is only a hint. Elsewhere, rewrite the printed test in the project's framework. After a fix, use `--replay`, then run everything with the same `--seed` and a new one.

## Ways to fool yourself

- **Copying the code into the rule.** If the property has the same formula or regex, it has the same bug. Write a slow version first, by another method.
- Narrowing the generator, adding `assume`, or widening `allow` until it goes green. Each needs a line in the docs. `ValueError` also covers `UnicodeDecodeError`, so read the "refused" counts.
- Stopping at "never crashes". It says nothing about right answers.

## Report

```
Seed 4182, 1000 cases per property
BROKE  round trip (README: "parse reverses fmt")
       input 0, gives ValueError, promised 0. Test: test_round_trip
HELD   total never negative (docstring), 1000 counted
ASKED  parse("1H"): docs don't mention capitals
Can fail: 2 of 2. Not covered: time zones. Assumed: whole seconds.
```

Holding for 1000 cases is not proof. Read `references/limits.md` before you report.
