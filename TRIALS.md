# Trials

Each skill was given to a fresh agent, with a small project that had problems hidden in it and some innocent decoys. The agent wasn't told what was hidden. All in December 2026, mostly one run each. "By script" means the script reported it, usually from a scenario the agent wrote after reading the code.

| Skill | Hidden | Result | What the trial exposed, since fixed |
|---|---|---|---|
| prove-bugs | 11 bugs and 3 false claims in a payroll app | 11 found, 3 false claims rejected, 4 more bugs proven | Could test an installed copy, not the project copy, with `src/` layouts |
| behaviour-diff | 2 regressions in a "no functional changes" commit | 2 of 2 | Important differences buried in long output |
| test-the-tests | none planted; tests an agent had just written | 82 of 90 breaks caught, then 86 of 88 | Found a real rounding bug in code we thought was fixed |
| race | none planted; a cron parser | 3 of 3 builders passed all 18 hidden checks | It only confirmed the answer here |
| done-check | 1 weakened test, twice | **Script missed it both times**; the agents saw it | Now compares every changed assertion, and can run the old tests |
| fix-proof | A "fix" that fixed nothing | Script refused the proof; right commit found | No path for reviewing someone else's fix |
| speed-proof | A "faster" version that is 10 times slower on large input and wrong on ties | Both caught by script | Stopped at the wrong output and left the speed question open |
| docs-check | 7 wrong statements | 4 by script, 7 in total | The other 3 kinds are now caught |
| api-diff | 7 breaking changes in a "patch release" | 7 of 7 by script | Undersold a change that stores wrong data silently |
| flaky-hunt | 4 flaky tests | 3 by script, 4 in total | Called a 1-in-27 failure "steady" |
| deps-check | 5 bad packages or imports and 1 made-up argument | 5 by script, 6 in total | Ranked an invented package too low |
| access-check | 4 holes | 4 of 4 by script | Totals across companies passed silently |
| migration-check | Lost and changed data, two projects | Right answer both times | **First version called a money conversion clean** |
| break-it | 3 broken promises | 3 of 3 by script, plus 1 more | Far too much output |
| crash-test | 3 unsafe functions | 3 of 3 by script | Missed a double payment with its default error type |
| rush-test | 3 races | 3 of 3 by script, plus 1 more | Slow, and printed the same race twice |
| leak-check | 3 leaks | 3 of 3 by script, plus 2 more | The quick source scan found nothing |
| prompt-proof | A new prompt that wins overall and breaks Hindi | Found; **the first version's headline still said BETTER** | A losing group now changes the headline |
| upgrade-check | A real minor release that breaks a small project | 5 of 5 by script | Noisy, and hid `None` among similar cases |

| growth-check | 4 slow functions, two projects | **First version called one clean**, whose work grows with the square of the data; second trial 4 of 4 by script, 2 good ones cleared | Growth in plain loops could pass as clean |

## Second trials

Skills whose script had called a real problem clean, on projects they hadn't seen: `done-check` guard blocked the merge alone; `migration-check` and `growth-check` found everything planted; `prompt-proof` put the losing group in its headline.

## ship-check on whole changes

- **A feature branch in Python**, tests passing, 3 bugs and a weakened test: 4 of 4, with a possible negative payment we hadn't planted.
- **A feature branch in JavaScript**, tests passing, 7 problems: 7 of 7. The agent spotted them by reading, and the scripts proved them.
- **humanize 4.16.0 to 4.17.0**, a real release: 45,485 comparisons, 1,797 differences. Most were deliberate. Two that no commit message or test mentioned could break a caller.

## A real project

`prove-bugs` on python-humanize/humanize at 5455ef8 (about 1,700 lines, its own tests passing): 35 claims, 21 after merging duplicates, 17 proven, 4 left unproven because nothing in the project promised the expected result. At least 10 of the 17 had already been reported by other people. So the findings are real, and most aren't discoveries.

## Real JavaScript

A small Express and TypeScript app written in the ordinary way, and five npm packages. `rush-test` lost view counts in 46 of 50 rounds. `leak-check` found passwords reaching the error log through body-parser errors. `access-check` got 28 of 28 right. But `upgrade-check` **crashed on 2 of 5 packages**, `docs-check` missed stale command options, and `test-the-tests` was changing comments and strings. All fixed since.

## A larger project

pallets/click, about 12,000 lines and 2,699 tests. `fix-proof` confirmed that a real fix did what its tests claim. `flaky-hunt` found no flaky test, and at first didn't mention 31,000 stress cases that the project leaves out by default. It does now.

## Ordinary questions about real projects

Fresh agents got the skill names and descriptions, a public project and a plain question. Nobody told them which skill to use or what to find.

| Project | Question | What came out |
|---|---|---|
| hono, 98,000 lines | "can i ship this?" about a merged redirect fix | The fix works, but `/about/me//` used to reach a route ending in `/` and is now a 404. NEEDS A PERSON |
| Django, 560,000 lines | "are the tests any good" for `text.py` | 84% of breaks caught. One survivor led to a real bug: shortening `AT&T` as HTML returns nothing |
| Django | "what if someone passes garbage" to `dateparse.py` | A duration of 1000000000 days makes model validation crash instead of giving an error |
| requests, 12,000 lines | "is it really fixed?" | Yes. File names in bytes that aren't UTF-8 still crash, before and after |
| sqlfluff, 236,000 lines | "did anything change, is it faster?" 4.6.0 to 4.6.1 | 612 cases compared, 78 differ, mostly improvements. Speed not settled: the machine was too noisy |
| httpx, 18,000 lines | documentation check | An example calls `httpx.get(extensions=...)`, which raises a TypeError |

The agent, not the script, spotted the `AT&T` bug's cause, the leftover requests crash and a security fix in sqlfluff. We checked the hono, Django and httpx results again without NoBluff. We haven't looked for existing reports or told the projects.

Choosing a skill: for 30 everyday messages one agent chose sensibly each time, including no skill for ordinary coding. That is one run, outside Claude Code.

What went wrong: `fix-proof` didn't recognise a test runner and wrongly said the tests don't run, and called a partly fixed bug "not fixed". `api-diff` advised a major version because a developer script had changed. `deps-check` called build scripts production code. Several scripts said too much and gave no sign of progress. All fixed since.

## Attacks on the pack itself

Four rounds in which agents tried to make the scripts do damage. All four succeeded, each in more unusual ways.

1. Through folder links, `behaviour-diff` **deleted a real folder**, and `test-the-tests` and `done-check` **overwrote real files**. `migration-check` passed live database settings to the migration.
2. After the first repairs, code still reached real files through environment variables such as `PWD`. A dropped key could also make a check give a false answer.
3. With one shared safety block in every script, packages installed in editable mode still led to real files, and `race` could unstage work when started from a git hook.
4. Commands that install packages, such as `npm ci`, emptied the real `node_modules`, which the copy shares. `uv run` changed the real virtual environment.

These are fixed, and tests repeat most of the attacks. The fourth round's repairs haven't been attacked by anyone new. One known gap: if a Makefile or wrapper script starts a Python from outside the project that has your package installed in editable mode, that code runs from your real folder.

## Found after the first release

A stop request (Ctrl-C or SIGTERM) could be missed when a script was waiting for several commands at once, so the script and its commands kept running. One test on GitHub failed by chance and showed it. Under heavy load it happened in 4 of 14 runs; after the fix, in none of 40. Fixed in 0.1.1.

## Not tried yet

Live trials in Go, Java or Ruby. PostgreSQL in a live trial (the tests use it). Windows.

On macOS the tests pass, but no trial has been done there. The first runs on a Mac found that `rush-test` crashed on every web app, and that `fix-proof` didn't understand newer versions of git. Both are fixed.
