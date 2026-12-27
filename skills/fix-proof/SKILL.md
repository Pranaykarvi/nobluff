---
name: fix-proof
description: Finds the real cause of a bug, then proves the fix. Runs the new tests on the old code, where they must fail for a real reason and not an import error or missing fixture, and on the new code, where they must pass every time, then runs the rest of the suite. Can also search git history for the commit that introduced a bug. Use when fixing a bug or reviewing someone's fix, or when the user says "is this really fixed?", "prove the fix works", "it came back", "does this test actually catch it?", "when did this break?" or "which commit broke this?". It checks one claimed fix. Not for finding bugs (use prove-bugs), new features, refactors or judging a whole test suite.
---

# Fix Proof

A test that passes after a fix shows little unless it failed before, because of the bug.

`FIX` means `python3 <this skill's folder>/scripts/fixproof.py`. Run it from the folder where you run the tests.

It works in temporary copies. `.env` files, links that leave the project and credential-like shell variables are left out, and the script names each. If the tests need one, or the project is too big to copy, read `references/copies.md`. The tests can still reach the network and services on this machine. Never run installs in a copy: `node_modules` and `.venv` are the real ones.

## Find the cause

1. **Reproduce first.** Get the smallest input that shows the symptom, and keep the exact error text. If you can't, ask. Don't patch on a guess.
2. **Write down two to four competing explanations.** For each, name something you would see only if it were true.
3. **Test the cheapest first**: a log line, a debugger, one changed input. Change one thing at a time. Remove probes after.
4. **If it used to work**, search history:
   `FIX bisect --good v1.4 --cmd "python -m pytest" --tests tests/test_refund.py`
   That commit is where the symptom began, not always where the mistake is. To use a plain script, read `references/review.md`.

## Fix and prove

5. **Write the test before the fix**, through something both versions have. Failing on old code only through an import error doesn't show whether the bug is fixed.
6. **Fix the cause.** Ask why the bad value existed. A null check, retry, sleep or broad `except` near the crash usually hides it.
7. **Prove it:**
   `FIX prove --old HEAD --cmd "python -m pytest" --tests tests/test_refund.py --expect "text from the bug"`
   Use `--old HEAD` for uncommitted work, else the commit before the fix. Without `--tests`, it uses every changed test file.
   - Exit 0: shown. Exit 1: not shown, partly fixed, or suite broken. Exit 2: could not check. 2 is never a pass.
   - Read each `old:` line. It should be the reported bug, and a crash the right crash.
8. **Look for the same mistake elsewhere.** Search for the pattern, not the name. List each place.

## Reviewing someone else's fix

Run `prove` on their commit. Whatever it says, also run your own test, written from the issue before reading theirs closely. Commands: `references/review.md`.

## Ways to fool yourself

- Asserting that a function, flag or line exists. That fails on old code and says nothing about behaviour.
- Passing the fixed file to `--also`. That puts the fix on the old code. It is for test helpers and data.
- Mocking the part that was broken.
- Loosening `--expect`. Copy it from the report.
- Editing an old test to agree with the new code. Explain each.
- Using `--no-suite`, or a narrow `--suite`, and calling it green.

## Report

Cause in one sentence, the commit if found, the old failure line, tests that prove it, the suite result, similar places, and anything not checked.

## Limits

- Runners other than pytest, unittest, jest, vitest and `go test` give only an exit code, so `prove` needs `--expect`, and `--suite` for the rest. See `references/review.md`.
- Copies have no `.git`, and use today's packages.
- Three runs can miss rare timing bugs. Raise `--repeat`, or force the timing.
- It covers the cases in these tests only, and can't show you found the right cause.
