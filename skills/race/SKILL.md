---
name: race
description: Several agents build the same thing independently in separate git worktrees using different approaches, then hidden checks written by another agent decide which one works. Use for a hard, risky or ambiguous task where the first attempt is likely to be subtly wrong - tricky algorithms, concurrency, parsers, performance work, stubborn bugs - or when the user asks for multiple attempts, competing solutions, a swarm, or best of N. Too expensive for routine edits. This is several agents competing on one task, not a search for race conditions (use rush-test).
---

# Race

One agent testing its own work repeats its own misunderstanding. A race separates the jobs: the check writer never sees a solution, and the builders never see the checks.

`RACE` means `python3 <this skill's folder>/scripts/race.py`. Needs a git repo with the starting point committed. Lanes and hidden checks live in `~/.nobluff/races`, outside the repo.

1. **Write the brief.** Goal, exact interface (names, arguments, return types, errors), rules, and what may not change. Everything the checks will test must be in here, or the race measures guessing. Resolve real ambiguity with the user now. Tell them the cost: one agent per lane plus one.
2. **Start** `RACE start NAME lane1 lane2 lane3`. Three lanes by default. If it fails, run `RACE clean NAME` and start again. Give each a really different approach (simplest thing that works; built from the edge cases inward; the well-known algorithm or library), since identical prompts mostly give identical mistakes.
3. **Launch everyone in parallel:**
   - **Check writer** gets the brief and the repo, not the approaches. It writes 8-20 small scripts in a temp folder, one behaviour each, clearly named (`rejects_empty_name.py`), exit 0 for pass and non-zero with a message for fail. Expected values come from the brief, worked out by hand, never from running a solution. The scripts run from the project root with it on the import path.
   - **Each builder** gets the brief, its lane path and its approach, and works only there. It writes its own tests. Tell it: **never install, update or edit anything inside `node_modules`, `.venv` or `venv`. They are links to the user's real folders. If a package is missing, stop and say so.** Tell it that hidden checks exist, that they follow the brief, and not to look for them.
4. **Seal, then score.** `RACE seal NAME FOLDER`, then `RACE score NAME --existing "project test command" -v`. Exit 0 means a lane passed everything, 1 means none did or the sealed checks were edited, 2 means it could not check. `CHECK THIS: your real node_modules changed` means a builder probably broke the rule above: tell the user which packages, and don't trust the scores until they are reinstalled.
5. **Audit the checks.** When every lane fails one check, suspect the check. Compare it with the brief: if it asserts something the brief doesn't say, fix or drop it, seal again and tell the user. Never drop a check because the favourite failed it.
6. **Cross-examine.** If two or more lanes pass everything, run them against each other on many random inputs. Any disagreement means at least one is wrong; settle it from the brief and add it as a check.
7. **Choose** by reading the leading diffs: passing is required, then clarity, then size. `RACE patch NAME LANE` writes the change as a patch. Apply it only if asked. Say what each losing lane got wrong; that's often the most useful part.
8. `RACE clean NAME` once the user has what they need.

**What lanes and copies leave out:** `.env` files, links that point outside the project, and, while scoring, credential-like variables. The script names each. Options on `start` and `score`: `--with-env-file` (ask the user first), `--env NAME=VALUE`, `--keep-env NAME` (ask first). Above 2 GB of copies it stops; use `--leave-out FOLDER`, or `--big` to go ahead.

**What it can still reach:** builders and checks run with the user's permissions, so the network, services on this machine and any file by full path. It is not a sandbox.

If no lane passes everything, say so and show the closest one with what it misses.
