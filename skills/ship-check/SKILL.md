---
name: ship-check
description: One pre-merge or pre-release check. Looks at a change, picks the few NoBluff checks worth running for it, runs them and gives a single evidence-backed answer. Use when the user asks "can I ship this?", "is this ready to merge?", "check this before release" or "review this branch properly", or wants everything run on a branch or PR. Not for one specific question, such as whether it got faster or whether a bug is fixed; use that skill directly.
---

# Ship Check

Match the checks to what the change could break; running everything teaches people to ignore the result. This skill decides and combines. Load each one and follow it.

## 1. Look first

Read the diff against the base branch and the reason for it (request, ticket, PR text). Run its own tests and linter. If they fail, check whether the base fails the same way or a build is missing; otherwise stop and report that.

## 2. Pick

Take every row that matches, then drop a check if its worst finding wouldn't stop the merge, or another covers the same risk. For a small change, the check that matches the claim, plus `guard` if tests changed, is often enough.

| The change | Run |
|---|---|
| Docs, comments or copy only | docs-check |
| Any code | prove-bugs, sized to the change |
| New feature with a written request | done-check |
| Bug fix | fix-proof; behaviour-diff too if many callers rely on the function |
| Refactor, cleanup, port, or "X must not change" in the request | behaviour-diff |
| New version of someone else's package | upgrade-check |
| Edits existing tests | done-check's `guard` command alone |
| Claims to be faster | speed-proof |
| Lists, reports, loops over stored data | growth-check |
| Public library, SDK, CLI or API | api-diff |
| New packages or imports | deps-check |
| Database schema or data | migration-check |
| Login, roles, companies, sharing | access-check |
| Personal data, secrets, logging | leak-check |
| Money, payments, files written, queues, outside calls | crash-test |
| Stock, balances, counters, sign-up, anything clicked twice | rush-test |
| Parsers, encoders, maths, text handling | break-it |
| Prompts, models or retrieval | prompt-proof |
| Risky code with thin tests | test-the-tests, changed lines only |

Usually 2 to 5 checks. Say which and why. Ask above 10 agents. If one isn't installed, do it by hand and say so.

## 3. Run

Cheapest first: guard, deps-check, api-diff, docs-check. Then done-check, fix-proof, behaviour-diff, upgrade-check, migration-check. Then prove-bugs and the ones that need a scenario. test-the-tests last. Independent checks can run in parallel, except speed-proof.

When one finds a blocker, still run the quick ones, because one full fix list beats three rounds. List what you skipped.

If a script says a variable was left out, pass a test value and rerun before believing any result.

Read every edited test yourself; a clean guard proves little.

Report each bug once. Let check scripts exit 10 for "bug present", so done-check and prove-bugs both accept them.

Check the user's folder as it stands, uncommitted changes included. A clone would miss those. Use a temp clone only for comparing tags or for someone else's repository; it may lack the base branch, so use `origin/main`.

## 4. Answer

```
SHIP / FIX FIRST / NEEDS A PERSON: one-sentence reason

Blocking      what goes wrong, for whom, and the command that shows it
Not blocking
Checked       what ran, with its numbers
Not checked   what was skipped or couldn't run, and why
```

- **FIX FIRST** needs evidence: a proven bug, a failed requirement, lost data, an unexplained difference, a weakened test.
- **NEEDS A PERSON** is for choices: is this difference intended, is this rule right.
- **SHIP** means these checks found nothing blocking. Always fill in "Not checked".

Read what a check printed, not only its exit code: a "check this" can be the worst thing on the list.

Don't fix, commit, push or merge unless asked. After fixes, re-run only what failed, plus the project's tests.
