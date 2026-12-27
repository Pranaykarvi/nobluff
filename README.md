# NoBluff

[![tests](https://github.com/Pranaykarvi/nobluff/actions/workflows/tests.yml/badge.svg)](https://github.com/Pranaykarvi/nobluff/actions/workflows/tests.yml)

**"It's done." "It's just a refactor." "It's only a minor version." Prove it.**

AI agents say these things with the same confidence whether or not they're true. NoBluff is a pack of 21 Claude Code skills that check such claims by running something. Agents write the scenarios. Plain scripts decide.

- [What it looks like](#what-it-looks-like)
- [Found in real projects](#found-in-real-projects)
- [Install](#install)
- [First five minutes](#first-five-minutes)
- [How it works](#how-it-works)
- [Which skill do I need?](#which-skill-do-i-need)
- [The skills in detail](#the-skills-in-detail)
- [Use the scripts without Claude](#use-the-scripts-without-claude)
- [What it does to your files](#what-it-does-to-your-files)
- [Limits](#limits)
- [How we tested it](#how-we-tested-it)
- [Questions](#questions)

## What it looks like

This shop code looks fine and passes its tests:

```python
def buy(db, who):
    con = sqlite3.connect(db)
    (stock,) = con.execute("SELECT stock FROM items").fetchone()
    if stock < 1:
        return "sold out"
    con.execute("UPDATE items SET stock = stock - 1")
    con.execute("INSERT INTO orders VALUES (?)", (who,))
    con.commit()
    return "ok"
```

You ask: *can two users buy the last one?* The agent writes a short scenario with one rule: one item, one order. Then `rush-test` forces the unlucky timing and prints what happened:

```
RACE  rule broken: one item, one order
  in 22 of 33 schedules
  this one has 1 forced switch
    Asha  shop.py:6   SELECT stock FROM items
    Asha  shop.py:7   if stock < 1:
    ------
    Ravi  shop.py:6   SELECT stock FROM items
    Ravi  shop.py:7   if stock < 1:
    Ravi  shop.py:9   UPDATE items SET stock = stock - 1
    Ravi  shop.py:10  INSERT INTO orders VALUES (?) ('Ravi',)
    Ravi  shop.py:11  COMMIT
    Ravi  shop.py:12  return "ok"
    Ravi              done: returned 'ok'
    ------
    Asha  shop.py:9   UPDATE items SET stock = stock - 1
    Asha  shop.py:10  INSERT INTO orders VALUES (?) ('Asha',)
    Asha  shop.py:11  COMMIT
    Asha  shop.py:12  return "ok"
    Asha              done: returned 'ok'
  replay: --only 'last item' --replay 1,6:2
```

One item, two orders. The last line replays exactly that timing, so you can check your fix against it.

Every skill works towards the same thing: not an opinion, but a result you can run again.

## Found in real projects

We gave fresh agents a public project and a plain question. Nobody told them which skill to use or what to look for.

| Project | Asked | Found |
|---|---|---|
| httpx | Are the docs right? | An example in `docs/advanced/extensions.md` calls `httpx.get(..., extensions=...)`. In 0.29.0 that raises a `TypeError` |
| Django, 560,000 lines | Are the tests any good for `text.py`? | `Truncator("AT&T").chars(100, html=True)` returns an empty string |
| Django | What if someone passes garbage to `dateparse.py`? | A duration of `1000000000 days` makes a model's `full_clean()` crash with an `OverflowError` instead of a validation error |
| hono, 98,000 lines | Can I ship this? (a merged redirect fix) | The fix works. But with `trimTrailingSlash()` and a route at `/about/me/`, a request for `/about/me//` used to arrive and is now a 404 |

We reproduced all four without NoBluff. Whether the hono change is a fault is for its authors to say. We haven't checked if any of these were already reported.

And one from an upgrade. `humanize` 4.16.0 to 4.17.0 is a minor version, and the tests of our small sample project still passed:

| What the user sees | 4.16.0 | 4.17.0 |
|---|---|---|
| Amount raised, Turkish page, `"1234.56"` | 1,234.56 | **123.456** |
| Backers list with nobody in it yet (`None`) | Be the first | **TypeError** |

## Install

In Claude Code:

```
/plugin marketplace add pranaykarvi/nobluff
/plugin install nobluff@nobluff
```

Restart Claude Code if it asks you to.

**You need** git and Python 3.8 or later. JavaScript projects also need Node. There's nothing else to install and no API key. The tests run on Linux and macOS. On Windows, try WSL; we haven't.

**To remove it:** `/plugin uninstall nobluff@nobluff`

**Only want one skill?** Each folder in [`skills/`](skills) works by itself. Copy it to `~/.claude/skills/` for all your projects, or `.claude/skills/` for one.

## First five minutes

Commit your work, open Claude Code in the project and ask in plain words:

> can I ship this?

`ship-check` reads the change, picks the few checks that fit, runs them and gives one answer:

```
SHIP / FIX FIRST / NEEDS A PERSON: one-sentence reason

Blocking      what goes wrong, for whom, and the command that shows it
Not blocking
Checked       what ran, with its numbers
Not checked   what was skipped or couldn't run, and why
```

`NEEDS A PERSON` is for choices a script can't make, such as whether a difference was intended. Always read `Not checked`.

Other good first questions:

- *are the tests any good for `billing.py`?*
- *is the README still correct?*
- *dependabot wants to bump requests, is that safe?*
- *this test fails about once a week in CI, why?*

You don't have to remember skill names. If you want a particular one, name it: *use break-it on the date parser*.

## How it works

```mermaid
flowchart LR
    A["A claim<br>'it's just a refactor'"] --> B["Agent writes a scenario<br>inputs, users, rules"]
    B --> C["Script runs it<br>in a temporary copy"]
    C --> D{"Result"}
    D -->|exit 0| E["Nothing wrong found<br>in what was tried"]
    D -->|exit 1| F["Problem, with a way<br>to reproduce it"]
    D -->|exit 2| G["Could not check,<br>and why"]
```

1. **The agent does the thinking.** It reads your code and decides what could go wrong, which inputs matter and which rules must hold.
2. **A script does the judging.** It's ordinary Python with no AI inside. An agent can't talk it into a pass.
3. **"Could not check" is a real answer.** If the tests don't run, a setting is missing or the machine is too noisy to time anything, you're told that. It doesn't count as a pass.

## Which skill do I need?

Usually you just ask, and the right one is picked. This is the map.

| Someone says | Skill |
|---|---|
| "Can I merge this?" | [`ship-check`](#ship-check) |
| "It's done" | [`done-check`](#done-check) |
| "I found a bug" | [`prove-bugs`](#prove-bugs) |
| "I fixed the bug" | [`fix-proof`](#fix-proof) |
| "It handles any input" | [`break-it`](#break-it) |
| "This solution is right" | [`race`](#race) |
| "It's just a refactor" | [`behaviour-diff`](#behaviour-diff) |
| "No breaking changes" | [`api-diff`](#api-diff) |
| "It's only a minor version" | [`upgrade-check`](#upgrade-check) |
| "The migration is safe" | [`migration-check`](#migration-check) |
| "It's faster now" | [`speed-proof`](#speed-proof) |
| "It will scale" | [`growth-check`](#growth-check) |
| "It recovers if it dies halfway" | [`crash-test`](#crash-test) |
| "It's fine when two people do it at once" | [`rush-test`](#rush-test) |
| "Users only see their own data" | [`access-check`](#access-check) |
| "We don't log private data" | [`leak-check`](#leak-check) |
| "The tests are good" | [`test-the-tests`](#test-the-tests) |
| "It's just flaky" | [`flaky-hunt`](#flaky-hunt) |
| "The README is up to date" | [`docs-check`](#docs-check) |
| "I added the packages it needs" | [`deps-check`](#deps-check) |
| "The new prompt is better" | [`prompt-proof`](#prompt-proof) |

Some look alike:

- **Charged twice?** Two clicks at the same moment: `rush-test`. One payment that died halfway and was retried: `crash-test`.
- **Slow?** Fine with little data and slow with a lot: `growth-check`. Comparing old and new code: `speed-proof`.
- **Old against new?** Your own code: `behaviour-diff`. Someone else's package: `upgrade-check`. Only names and parameters: `api-diff`.
- **`race`** is several agents competing on one task. It has nothing to do with race conditions; that's `rush-test`.

## The skills in detail

### One answer for a whole change

#### ship-check

Looks at a branch, picks usually 2 to 5 checks and combines them into `SHIP`, `FIX FIRST` or `NEEDS A PERSON`. It doesn't fix, commit, push or merge unless you ask.

Ask: *can I ship this?* · *is this ready to merge? the request is in ISSUE.md*

### Is the work right?

#### done-check

Turns a request into a list of checks and locks it **before** the work starts, so "done" can't be redefined later. At the end it shows what is really finished. Its `guard` command also spots tests that were deleted, skipped or loosened along the way.

Ask: *lock what done means for this ticket* · *did it do everything I asked?* · *did it cheat on the tests?*

#### prove-bugs

A code review where every reported bug must come with a script that triggers it. Specialist reviewers search, other agents try to refute each finding, and every proof is run again at the end. Claims nobody could prove are listed separately. You can add your own reviewers.

Ask: *review this PR for real bugs* · *use a team of agents on the payments folder*

#### fix-proof

Runs the new test on the old code, where it must fail because of the bug and not because of a missing import. Then it runs it on the new code, where it must pass every time, followed by the rest of the suite. It can also search git history for the commit that introduced a bug.

Ask: *is this really fixed?* · *which commit broke this?*

#### break-it

Runs thousands of awkward inputs through a function and tests rules that must always hold, such as "reading back what you wrote gives the same thing". Each failure is shrunk to a small input and comes with a test to paste. Python directly; other languages through a small adapter.

Ask: *try to break the date parser* · *what edge cases did I miss?*

#### race

Several agents solve the same task separately, in their own git worktrees. Checks written by another agent, which the builders don't see, decide which solution works. This is the expensive one. Keep it for tricky work where the first attempt is likely to be subtly wrong.

Ask: *this scheduler has to be right, try several approaches*

### Did anything change that shouldn't?

#### behaviour-diff

Runs hundreds of identical inputs through the old and the new version and lists every place the results differ, worst-looking first. It needs no tests to compare, so it suits code that has few.

Ask: *I split utils.py into four files, did anything change?*

#### api-diff

Compares the public interface of two versions: what breaks callers, what needs a look and what was added. Then it suggests the version number. Covers Python functions and classes, command-line options, OpenAPI JSON, `package.json` and, roughly, `.d.ts` files.

Ask: *major or minor?* · *will this rename break anyone?*

#### upgrade-check

Finds every place your project uses a package, then runs those calls on both versions with awkward inputs. Works with Python and npm packages.

Ask: *is it safe to merge this Dependabot PR?*

#### migration-check

Runs a migration on a throwaway SQLite or PostgreSQL database filled with awkward rows. Reports lost rows, cut values, missing indexes and defaults, rules that real data would break, table locks, and rollbacks that don't restore. Works with `.sql` files and with commands such as Alembic, Django or Knex.

Ask: *is this migration safe?* · *can we roll this back?*

#### speed-proof

Times the same work on both versions, taking turns so that a busy machine affects both. It also compares the results, because faster and wrong is not an improvement. If the measurements are too uneven it says so and doesn't pick a winner.

Ask: *is this really faster?* · *did my cache help?*

### Will it survive real use?

#### growth-check

Runs one operation on growing data and counts database queries, rows, outside calls, memory and lines run. Names the line behind bad growth: one query per item, nested loops, whole tables loaded to show one page.

Ask: *what happens with 100,000 users?* · *why is it fine locally but slow in production?*

#### crash-test

Stops an operation at every step it takes, such as each file write, commit or payment call. Then it retries, and checks that nothing was lost, doubled or left half done. Exact steps in Python; in other languages it kills the command at many moments.

Ask: *what if it dies halfway?* · *is it safe to run this job again?*

#### rush-test

Forces two or more actions to overlap and checks what must still be true afterwards. Finds overselling, lost updates, duplicate sign-ups and deadlocks. Exact timing in Python; for any other local web app it releases requests at the same moment.

Ask: *what if they double click?* · *is this thread safe?*

#### access-check

Sends every request as each kind of user: nobody, user A, user B, another company, an admin. Compares the answers with rules written down first. It also checks that a refused change really didn't happen. Your own app, on your own machine only.

Ask: *can one customer see another's invoice?*

#### leak-check

Sends marked fake people, cards, passwords and tokens through the app, mostly down its error paths. Then it searches logs, error pages, database columns, temporary files and outgoing calls for them, including encoded and badly masked copies.

Ask: *are we logging passwords?* · *is it safe to send these logs to support?*

### Can you trust what's around it?

#### test-the-tests

Breaks your code in small ways and sees whether a test notices. The changes that survive show what isn't tested. Here is part of its output on the shop code above, whose only test covers `discount`:

```
shop.py  in discount
  line 17: if percent >= 100:
    d8dce54  if percent > 100:
  line 19: return round(price * (100 - percent) / 100, 2)
    2bfb411  return round(price * (100 - percent) / 100, 3)

caught 8/18 = 44%, 10 survived
```

Works on Python, JavaScript, TypeScript, Go, Java and C-like code.

Ask: *are my tests any good?*

#### flaky-hunt

Repeats a test suite while changing one thing at a time: order, time zone, random seed, date, leftover files, CPU load. Says which test is unreliable, why, and gives a short command that reproduces it. If an earlier test breaks a later one, it names it.

Ask: *it passes locally but fails in CI* · *can we just add a retry?*

#### docs-check

Compares Markdown docs with the project: links, files, commands, options, environment variables and code examples. With `--run` it also runs the examples in a copy.

Ask: *is the README still correct?*

#### deps-check

Compares what the code imports with what the project declares. When asked, it looks up on PyPI or npm whether a package is real, brand new, or one typo away from a popular one. Python, JavaScript and TypeScript.

Ask: *did you add the dependencies?* · *is this package real?*

#### prompt-proof

Runs the old and new prompt on the same cases. Says better, worse, no clear difference or too few cases, and lists every case that used to pass and now fails. Also for changing models or retrieval settings.

Ask: *is this prompt actually better?* · *can we switch to the cheaper model?*

## Use the scripts without Claude

The scripts are plain Python and need no AI. Some are useful in CI as they are. Get the pack once:

```bash
git clone https://github.com/Pranaykarvi/nobluff.git ~/nobluff
```

Then, from inside your project:

```bash
python3 ~/nobluff/skills/docs-check/scripts/docs_check.py
python3 ~/nobluff/skills/deps-check/scripts/deps.py
python3 ~/nobluff/skills/api-diff/scripts/apidiff.py --old v1.0 --new HEAD
python3 ~/nobluff/skills/test-the-tests/scripts/mutate.py run src/app.py --test "python3 -m pytest -q"
python3 ~/nobluff/skills/flaky-hunt/scripts/flaky.py
```

| Exit code | Meaning |
|---|---|
| 0 | Nothing wrong found in what was tried |
| 1 | Problem found |
| 2 | Could not check |

Every script has `--help`.

## What it does to your files

**These checks run your code, with your permissions.** Most run it in a temporary copy. This is what they do to keep the real thing safe:

- **Links** that lead out of the project aren't copied.
- **Secrets** stay behind: `.env` files, private keys and credential files. Environment variables that look like logins or point to live services are dropped, and you're told how many.
- **Your git state** isn't changed.
- **Size** is checked first. Anything over 2 GB stops and asks.

If your code needs something that was left out:

| Option | What it does |
|---|---|
| `--env NAME=VALUE` | sets a variable, ideally to a test value |
| `--keep-env NAME` | passes the real one on |
| `--show-env` | lists every variable that was dropped |
| `--keep-file PATH` | copies one file that looked like a secret |
| `--with-env-file` | copies `.env` too |
| `--leave-out PATH` | skips a big folder |

**This is not a sandbox.** Please read these before you rely on it:

- Your code can still reach the network, services on your machine, and any file it names by its full path.
- `done-check` and `prompt-proof` run in the project itself, not in a copy.
- `node_modules` and virtual environments are shared with the copy, not duplicated.
- If a Makefile or wrapper script starts a Python from outside the project that has your package installed in editable mode, your real folder is used, not the copy.
- In testing, agents that tried to make earlier versions do damage succeeded four times. We fixed what they found and wrote it down in [TRIALS.md](TRIALS.md#attacks-on-the-pack-itself).

So commit your work first, and use a container for code you don't trust.

Scenarios and results go in `.nobluff/` in your project. Add that to `.gitignore`, or commit the scenarios you want to run again.

## Limits

- **A clean result covers what was tried and nothing more.** A scenario is only as good as the person or agent who wrote it.
- **Reading still matters.** In many trials the agent had already spotted the problem in the code, and the script supplied the proof.
- **Python gets the deepest support.** JavaScript and TypeScript work in most skills. Go, Java and others work in some.
- **It costs tokens.** `ship-check` usually runs 2 to 5 checks. The multi-agent skills cost far more: one full `prove-bugs` review in our trials used about 800,000 tokens.
- **It takes time.** Many checks take seconds. On large projects, `test-the-tests`, `speed-proof` and `fix-proof` can take several minutes.

## How we tested it

- **Hidden problems.** For almost every skill, an agent got a small project with problems it hadn't been told about. We wrote down what the scripts missed and fixed it. Where a script had called a real problem clean, it had to pass again on a new project.
- **Real projects.** humanize, click, requests, httpx, express, hono, sqlfluff and Django, up to 560,000 lines.
- **Attacks.** Agents tried to make the pack damage files or leak secrets, in four rounds.
- **Automatic tests.** About 800 tests run on every push, on Linux and macOS.

[TRIALS.md](TRIALS.md) has the results, including the misses. These are small trials, mostly one run each. They aren't a benchmark.

## Questions

**Does it send my code anywhere?**
The scripts don't. Claude Code works as it always does. `deps-check` and `upgrade-check` contact PyPI or npm only when asked to look up or download a package. Your own code may use the network when it runs.

**Does it change my code?**
The checks don't. Claude can write scenarios into `.nobluff/`, and can fix things if you ask.

**Isn't this what tests are for?**
Tests check what somebody thought of, and an agent that writes both the code and the tests can be wrong the same way twice. NoBluff looks at the claim itself, including the claim that the tests are good.

**It said SHIP and something still broke.**
That can happen; `SHIP` means the checks it lists found nothing. Please open an issue with what it missed. That's the most useful report we can get.

**Does it work with other coding agents?**
The scripts do. The skills are written for Claude Code and haven't been tried elsewhere.

## Contributing

Found a wrong answer, a false alarm or a way to make it harm a project? Open an issue with the command and its output.

New skills are welcome if they check one claim, decide with a script, and survive a trial on a project with hidden problems. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

[MIT](LICENSE)
