---
name: crash-test
description: Stops an operation at every step it takes (file writes, renames, database commits, payment, mail or queue calls), then retries it and checks nothing was lost, doubled or left half done. Use for payments, imports, webhooks, queue workers, cron jobs, migrations of data and anything that saves files, or when the user asks "what if it dies halfway?", "is it safe to retry?", "can this charge someone twice?", "is this idempotent?" or "can this corrupt the file?". Steps through Python exactly; kills commands in any other language at many moments. Not for two things happening at the same time, such as double clicks that charge twice or race conditions (use rush-test), load testing, or restarting real servers.
---

# Crash Test

"A retry is safe" is rarely tried. This tries it at each step.

`CRASH` means `python3 <this skill's folder>/scripts/crashtest.py`, run from the project root with the project's own Python. It works in a temporary copy.

The copy leaves out `.env` files and links that lead outside the project, and credentials in the environment are not passed on. The script prints what it left out. Options: `--with-env-file`, `--keep-env NAME`, `--env NAME=VALUE`. `run` blocks Python network calls, but subprocesses and `cmd` can still reach the network, services on this machine and absolute paths. `node_modules` and `.venv` are links to the real ones, so never install packages from the copy.

**Only asked a question?** Copy the project to a temp folder, write the scenario and try fixes there, and leave the user's files alone. If asked to fix, keep the scenario in `.nobluff/`. The script writes nothing there. Tell the user it exists; committing it is their choice.

1. **Read the operation.** List its outside changes in order, who retries it, and what they send again.
2. **Write the rules first** from what the user needs, not what the code does. Cover both sides: nothing doubled, and the work got done. Think about these too:
   - One item always fails. Do later items still get done?
   - The amount, price or address changed between the first try and the retry. Which one counts?
3. **Write the scenario.** `CRASH template > .nobluff/crash_pay.py`, then fill in:
   - `wire(w)`: replace every real service with `w.fake("bank")`, patched where it is used. It answers `{"id": "bank-1", "ok": True}`. If the real call returns something else, add `reply="ch_1"` or `reply=lambda n, *a, **k: f"ch_{n}"`. If the service is an argument, pass `types.SimpleNamespace(transfer=w.fake("bank.transfer"))` from `operation`.
   - `setup(w)`: fresh state in `w.dir`, the current folder.
   - `operation(w)`, and `retry(w)` if a retry differs. Return False if it failed without raising. For several operations, use one class each.
   - `rule_...(w)`: must hold after the retry. `always_...(w)`: must also hold right after the crash, such as "the file is never half-written".
4. **Run** `CRASH run .nobluff/crash_pay.py`. After a kill, the retry starts in a new process. After an error, it runs in the same one. Add `--remote-db` if SQLite stands in for a database server.
5. **Fix, then run it all again.** Read `references/fixes.md` first. try/except is not a fix for a kill. `--step 4` repeats one step and shows the code's output.

**Other languages:** `CRASH cmd --setup "..." --run "node import.js" --check "node check.js"`. It kills after a growing delay, or each output line with `--by lines`. Keep state in the current folder. Use fakes.

## Don't fool yourself

- Don't pass `key=` to a fake unless the real service's documentation says it honours that key.
- If the real caller makes a new id per attempt, the scenario must too.
- Don't loosen a rule to match the result. Act on WEAK RULES and UNTRIED ERROR notes.
- "NOT STEPPED THROUGH" and "Ignored" parts were not tested.

## Report

Give points tried out of the total, then each problem's file:line, broken rule, what was left behind and fix. Say which services were fakes.

Limits: one failure per run, none during the retry. It tests a killed process, not a power cut. It can't step inside C libraries, other database drivers, forked workers or subprocesses. Those can still reach real services. `cmd` can miss a narrow gap. Exit 2 means it could not check.
