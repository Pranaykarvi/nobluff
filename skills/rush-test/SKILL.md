---
name: rush-test
description: Checks the claim "it's fine when two people do it at once" by forcing actions to overlap and testing what must still be true afterwards. Finds double charges, overselling the last item, lost updates, duplicate sign-ups, counters that drift and deadlocks, and prints a replayable timeline of who did what. Works on Python code directly, and on any local HTTP app or command by releasing requests together. Use for checkouts, bookings, balances, stock, coupons, sign-ups, retries, webhooks and background jobs, or when the user says "what if they double click?", "is there a race condition?", "can two clicks charge twice?", "is this thread safe?", "can two users buy the last one?" or "it sometimes creates two". Not for one action that dies or errors halfway and is retried, even if it charges twice (use crash-test), speed or load testing, remote servers, or tests that fail at random (use flaky-hunt).
---

# Rush Test

Most races are one mistake: check first, write later. Two people both pass the check before either writes.

`RUSH` means `python3 <this skill's folder>/scripts/rush.py`, run from the project root. It works in a temporary copy, with the active virtual environment or `.venv`; else pass `--python PATH`.

`.env` files, links that lead outside the project and credentials in the environment are left out, and it says so. Options: `--with-env-file`, `--keep-env NAME`, `--env NAME=VALUE`. The code can still reach databases, the network, services on this machine and absolute paths. Use throwaway ones. `node_modules` and `.venv` are links to the real ones, so never install packages from the copy.

1. **Find the pairs.** Look for a read followed by a write that depends on it: `if not exists: insert`, `balance = balance - x`, `get_or_create`, read file then save, a payment call followed by "mark as paid". Include double clicks, retries and jobs. Then find the **reader**: for every "always equals" rule (total = sum of parts), pair each write with several steps with someone reading halfway through.
2. **Write what must hold** in the user's words: "one item, one order", "money in equals money out". Not from the code.
3. **Write `.nobluff/rush.py`.** Read `references/scenario.md` first for HTTP, commands and fakes.
   ```python
   import rush
   from shop import buy, new_db, orders, stock

   s = rush.scenario("last item")

   @s.setup
   def setup(w):                      # fresh for every run
       w.db = new_db(w.dir / "shop.db", stock=1)

   s.action("alice buys")(lambda w: buy(w.db, "alice"))
   s.action("bob buys")(lambda w: buy(w.db, "bob"))

   @s.rule("one item, one order")
   def one(w, results):
       return len(orders(w.db)) == 1

   @s.outcome                         # must match some one-at-a-time order
   def end(w, results):
       return [stock(w.db), len(orders(w.db))]
   ```
4. **Run** `RUSH .nobluff/rush.py`. Use `--quick` only while writing scenarios. It stops soon after a confirmed failure; `--all` keeps looking. Exit 0: held. 1: problem found. 2: could not check, which is never a pass. "Switch points" must name your file.
5. **Judge.** `RACE` and `DEADLOCK`: follow the timeline and name the gap. `CHECK THIS`: a new error, a stuck run, a failure that didn't repeat, or a switch Python rarely makes.
6. **Prove each pass.** Only for scenarios that held: copy the project to a scratch folder, remove one guard (the lock, constraint or `AND n > 0`) and run there. It must fail.
7. **Test the fix before suggesting it.** Read `references/fixes.md` for what works and what only looks like a fix. Apply it in a scratch copy and run every scenario, with the same `--seed` and a new one. Change the user's code only if asked. `--replay` proves nothing after a change: its switches land elsewhere.

The script only reads `.nobluff/rush.py`; it writes nothing there. The user can commit or delete it.

## Ways to fool yourself

- Loosening a rule or adding to `allow=` until it passes.
- Sharing one connection between actions when real users get one each.
- Faking the very database or lock in question.
- Testing HTTP on a server that handles one request at a time.

## Report

Each pair tested, the rule and its source, schedules or rounds tried and why it stopped, the shortest timeline in plain words with file:line, the fix, and what was left out.

No failure found isn't proof. Read `references/limits.md` before you report.
