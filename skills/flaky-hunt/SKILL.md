---
name: flaky-hunt
description: Finds tests whose result changes without a code change and says why, such as test order, time zone, hash seed, date, leftover files, CPU load or plain randomness. Names the earlier test that breaks a later one and prints a short command that reproduces it. Use when someone says "it's just flaky, re-run it", "passes locally but fails in CI", "this test fails randomly", "it only fails when I run the whole suite" or "can we just add a retry?", and before trusting a new test suite. Works with pytest and unittest, and with other runners by repeating a command. Not for a test that fails every time because of a known bug, for judging whether tests are strong enough, or for finding races in application code.
---

# Flaky Hunt

"It's just flaky, re-run it" is a claim with two parts: the result changes on its own, and the change doesn't matter. Check the first. Never assume the second: it may be a real bug.

`FLAKY` means `python3 <this skill's folder>/scripts/flaky.py`, run from the project root.

It works in temporary copies. `.env` files, links that leave the project and credential-like shell variables are left out, and the script names each. If the tests need one, or the project is too big to copy, read `references/copies.md`. The tests can still reach the network, databases and services on this machine. Never run installs in a copy: `node_modules` and `.venv` are the real ones. Ask before running tests that could change shared data.

1. **Run it.**
   - Whole suite: `FLAKY`
   - One suspect inside the full suite: `FLAKY --test test_refund`. Without the rest you can't see order problems.
   - Other runners: `FLAKY --cmd "go test -shuffle={seed} ./..."`. `{seed}` is where the runner takes a shuffle seed.

   It stops after 540 seconds. Every kind of variation gets one turn first. For slow suites raise `--budget` and run it in the background.
2. **Read the last line, "Not tried" and "Never run" first.** They mean unknown, not fine. Exit 2 means most kinds never ran. Projects often deselect their own race or stress tests: hunt in those too, with the printed `--mark`.
3. **Read the tests that passed.** The script lists risky ones under "worth a closer look" and reruns them if time allows. It sees one call deep, so open the rest yourself. Look for randomness, clocks, sleeps, sets and threads. A 1 in 27 failure usually hides in 14 clean runs.
4. **Connect it to the symptom.** Read the CI config (`.github/workflows`, `.gitlab-ci.yml`, `tox.ini`, `pytest.ini`) for shuffled order, `TZ`, locale, parallel workers and retries. "Fails only in CI" should follow from a difference you can name, such as UTC there and IST here.
5. **Run the reproduce command yourself** in the project. If it doesn't fail there, say so.
6. **Find the cause in the code.** "Worth a look" lines are pointers, not proof. Is the test or the product wrong?
7. **Fix the cause.** `references/fixes.md` lists the usual fix for each. Make the polluting test clean up; don't patch its victim. Then run the same `FLAKY` command again, and the reproduce command.

## Not fixes

A retry hides the failure and lets a real bug that hits one user in twenty pass. Pinning the test order, `PYTHONHASHSEED` or `TZ` in CI hides the dependence.

Can't fix it now? Quarantine it only with the user's agreement, with an owner and an end date, as in `references/fixes.md`.

## Report

Give each test, its cause, the counts, the reproduce command, what wasn't tried or was deselected, and the confidence line. After a fix, "it passed once" proves nothing. After N clean runs, a failure rate up to about 3/N can still hide.

## Limits

- "Not settled" and "rare, cause not found" are not causes.
- Copies leave out `.git`. A BROKEN test may only need that, or a service that isn't running. Check in the real folder.
- Files in hard-coded paths such as `/tmp/x`, and databases, carry over between runs and can look like randomness.
- Dates need `faketime`, or `freezegun` in the project's Python.
- Real network faults, parallel workers and other operating systems aren't tried.
