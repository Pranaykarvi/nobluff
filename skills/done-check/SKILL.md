---
name: done-check
description: Turns a request into a locked list of checks before the work starts, then shows what is really finished, including whether any tests were quietly weakened on the way. Use at the start of a feature, ticket or migration with several requirements, when handing a long task to agents, when reviewing a change that edits existing tests, or when the user asks "is this actually done?", "did it do everything I asked?" or "did it cheat on the tests?". Not for proving a single bug fix, or for judging how strong a test suite is.
---

# Done Check

`DONE` means `python3 <this skill's folder>/scripts/done.py`, run from the project root.

## Before the work

1. `DONE start "goal"`. It prints the commit that tests will be compared with: the merge base with main or master on a branch, otherwise HEAD. Use `--base REF` if that is wrong.
2. Split the request into separate requirements, including the unstated ones a reasonable person would expect: errors, permissions, existing data, things that must not break. Mark your additions as yours.
3. Give each a check that would fail if a lazy version were built:
   - `DONE add "Refunds over 10,000 need two approvals" --check "python .nobluff/checks/refund_approval.py" --files .nobluff/checks/refund_approval.py`
   - `DONE add "Existing API tests pass" --check "npm test" --keep`
   - `DONE add "Empty state looks right on mobile" --manual "open /orders at 375px"`

   Files must be inside the project. Test behaviour from outside, not whether a function or file exists. Use `--manual` for anything only a person can judge; a fake automatic check is worse. Ideally another agent writes them.
4. Show the user the list, then `DONE lock`. New requirements should fail now. SUSPICIOUS means one already passes, so it probably tests nothing: fix it before starting. CAN'T RUN usually means a mistyped command.

**Joining late?** Write the contract from the original request, not from the code. Then use `DONE lock --late`, which treats passing as normal.

## After the work

5. `DONE run`. Never edit checks, contract or lock to get a pass. If a requirement truly changed, agree it with the user, change it and lock again.
6. Check the tests, with their own test command:
   `DONE guard --run-old "npm test"`
   It compares each existing test with its old version, then runs the old versions of edited test files against the new code, in a temporary copy. Each failure there is a regression or a deliberate change. Find out which.
   - `LIKELY WEAKER`: tests deleted, newly skipped, or left with fewer or vaguer assertions.
   - `CHECK THIS`: an assertion, table row or value changed. Explain each one.
7. **Read every edited test yourself, even when guard is clean.** It can't see a mock that now returns the answer, an early return, or a changed fixture.

To review a branch or release without checking it out: `DONE guard --base v1.4 --new v1.5`.

Exit codes: 0 nothing wrong found, 1 problem found, 2 could not check. Never report 2 as a pass.

## Report

```
Done: 4 of 5 checks pass.
Not done: refunds in USD (check 3: "expected 2 approvals, got 1").
For you to look at: empty state at 375px.
Tests: 2 changed. Delivery limit moved from 50000 to 50001: not in the request.
Not checked: PHP tests.
```

Open manual items mean not "done".

## The .nobluff folder

It holds the contract and your check scripts. Keep it out of commits unless the team wants it, and ask before deleting it. `start --force` replaces an old contract.

## Limits

- Guard reads Python, JavaScript, TypeScript, Go, Java and Ruby. Unusual styles can slip through. Other languages show as NOT CHECKED.
- `lock` and `run` run your checks in the real project folder. Only `guard --run-old` uses a copy. Both can reach the network, services on this machine and files by full path.
- The copy leaves out `.env` files and links that point outside the project. All commands drop credential-like variables and name them. If needed, use `--env NAME=test` (`references/copies.md`).
- The copy's `node_modules` and `venv` are your real ones: never install there.
- The lock makes changes visible; it can't prevent them.
