---
name: test-the-tests
description: Finds out whether a test suite would really catch bugs by breaking the code in small ways and checking that the tests fail, then writes tests for the gaps. Use when the user asks "are my tests any good?", wants stronger tests or mutation testing, distrusts AI-written tests or a coverage number, or before relying on tests for a refactor or release. Works on Python, JavaScript, TypeScript, Go, Java and C-like code. Not for finding bugs in the code directly, or for checking whether a change weakened existing tests.
---

# Test the Tests

The script makes one small break at a time and runs the suite. A break nobody notices is a **survivor**: a hole with an address.

`MUTATE` means `python3 <this skill's folder>/scripts/mutate.py`, run from the project root. It breaks temporary copies, never the user's files.

1. **Find the fast test command** for the code in question. Then run
   `MUTATE run src/cart.ts src/price.ts --test "npx vitest run test/cart.test.ts"`.
   - `--since main` breaks only changed lines.
   - Above 100 breaks (`--max`) it samples, so call the score an estimate.
   - It prints the expected time first. Over 5 minutes, tell the user and follow its tips.
   - Tests that share a port or database need `--jobs 1`. Otherwise collisions look like catches.
   - `.env` files and variables that look like credentials are left out. If tests then fail, use `--env NAME=test`. See `references/options.md`.
2. **Retry survivors on more tests before calling any a gap.** Tests elsewhere may notice them: in one trial the score rose from 72% to 84%. Search for other tests that use the code or its callers, then run the same files with `--survivors --test "<wider tests>"`. Report the second score.
3. **Read what's left as questions.** What input would behave differently? Group those that one test would catch.
4. **Decide what is right before asserting it.** Take expected values from the spec, docs or an independent calculation. Never copy what the code returns: that locks bugs in. If the code disagrees with the spec, report a bug and add an expected-failure test. If the spec doesn't say, ask the user.
5. **Write the tests** in the project's style. Prefer one test of real behaviour over several for single breaks.
6. **Run again** with `--survivors` added. Repeat until what's left is harmless. If the code changed, run without it.
7. **Harmless breaks** change nothing anyone can observe. Mark them `MUTATE ignore ID "reason"` and list the reasons to the user: this is the easy place to cheat. "Hard to test" is not harmless.

Exit codes: 0 every counted break was caught, 1 some survived, 2 could not check. Never report 2 as a pass.

## Ways to fool yourself

- **Invalid breaks** didn't compile, so they don't count. If there are many, say so.
- **Catches by accident.** A flaky suite "catches" breaks at random. Run it a few times first.
- **Testing the wrong copy.** If nearly everything survives, check that the tests load the changed file. For built output (`dist/`), include the build.
- **Chasing 100%.** Don't assert log text or private details to kill a survivor.

## Report

```
Tests for src/cart.ts: caught 9 of 19 breaks before, 18 of 18 after (1 ignored).
Real bugs found: orders of exactly 50000 pay delivery; the spec says free.
Tests added: 3 (empty price, quantity limit, free delivery edge).
Ignored: audit delay of 5 or 6 ms makes no visible difference.
Not checked: 2 breaks did not compile. SQL text is never broken.
```

Give raw counts, since ignoring breaks shrinks the total.

## The .nobluff folder

`.nobluff/mutants.json` holds the last run and the ignore reasons. Keep it out of commits. Ignores lapse when that file is edited. Ask before deleting it.

## Limits

- The tests can still reach the network and services on this machine, with the user's permissions.
- `node_modules` and virtual environments are links to the real ones. Never put an install in the test command.
- Outside Python, a scanner skips comments, strings, regular expressions, JSX text, types and imports. It can miss unusual syntax.
- A break that hangs until `--timeout` counts as caught.
