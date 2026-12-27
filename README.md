# NoBluff

**"It's done." "It's just a refactor." "It's only a minor version." Prove it.**

AI agents say these things with the same confidence whether or not they're true. NoBluff is a pack of Claude Code skills that check such claims by running something. Agents write the scenarios. Plain scripts decide.

## One real example

A project moves the Python library `humanize` from 4.16.0 to 4.17.0. It's a minor version, and the project's own tests pass. `upgrade-check` ran the project's calls on both versions:

| What the user sees | 4.16.0 | 4.17.0 |
|---|---|---|
| Amount raised, Turkish page, `"1234.56"` | 1,234.56 | **123.456** |
| Backers list with nobody in it yet (`None`) | Be the first | **TypeError** |

We found neither mentioned in the commit titles. (The project is a small one we wrote for the trial. The library and both versions are real.)

## Install

```
/plugin marketplace add pranaykarvi/nobluff
/plugin install nobluff@nobluff
```

Needs git and Python 3.8 or later. The tests run on Linux and macOS. On Windows, try WSL; we haven't. No packages, no API keys. Then ask in plain words:

> can I merge this branch? the request is in ISSUE.md

## Start with one

`ship-check` looks at a change, picks the few checks worth running and gives one answer: SHIP, FIX FIRST or NEEDS A PERSON. Or ask for a check directly.

### Is the work right?

| The claim | Skill |
|---|---|
| "It's done" | `done-check` locks what done means before the work starts, and spots weakened tests |
| "I found a bug" | `prove-bugs` reports a bug only when a script has triggered it |
| "I fixed the bug" | `fix-proof` shows the new test fails on the old code for the right reason, and finds the commit that broke it |
| "It handles any input" | `break-it` tries thousands of nasty inputs and shrinks each failure to the smallest one |
| "This solution is right" | `race` has several agents build it separately, judged by hidden checks |

### Did anything change that shouldn't?

| The claim | Skill |
|---|---|
| "It's just a refactor" | `behaviour-diff` runs the same inputs through old and new code |
| "No breaking changes" | `api-diff` compares the public interface and suggests the version number |
| "It's only a minor version" | `upgrade-check` runs your own calls on both versions of a package |
| "The migration is safe" | `migration-check` tries it on a throwaway database with awkward data |
| "It's faster now" | `speed-proof` measures both versions and refuses to guess when the machine is noisy |

### Will it survive real use?

| The claim | Skill |
|---|---|
| "It will scale" | `growth-check` counts queries and work as the data grows |
| "It recovers if it dies halfway" | `crash-test` stops the code at every step and retries |
| "It's fine when two people do it at once" | `rush-test` forces the unlucky timing |
| "Users only see their own data" | `access-check` tries every request as every kind of user, on localhost only |
| "We don't log private data" | `leak-check` sends marked fake people through the app and searches everything it wrote |

### Can you trust what's around it?

| The claim | Skill |
|---|---|
| "The tests are good" | `test-the-tests` breaks the code and sees whether a test notices |
| "It's just flaky" | `flaky-hunt` finds which test, why, and how to reproduce it |
| "The README is up to date" | `docs-check` checks examples, options, paths and settings against the code |
| "I added the packages it needs" | `deps-check` catches missing, misspelt and invented packages |
| "The new prompt is better" | `prompt-proof` compares two versions case by case and shows what got worse |

## How we know they work

Almost every skill had to catch problems hidden in a small project, given to an agent that hadn't been told about them. We wrote down what the scripts missed and fixed it. Where a script had called a real problem clean, it had to pass a second trial on a new project. The misses are in [TRIALS.md](TRIALS.md) too.

These are small trials, mostly one per skill, mostly on projects we made ourselves. They aren't a benchmark.

## Good to know

- **Checks run your code** with your permissions. Most work on temporary copies, leave out `.env` files, keys and links to outside folders, and drop variables that look like credentials. `done-check` and `prompt-proof` run in the project itself. None of this is a sandbox: your code can still reach the network, local services and any absolute path. If a Makefile or wrapper script starts a Python from outside the project that has your package installed in editable mode, your real folder is used, not the copy. Use a container for code you don't trust, and commit your work first.
- **A scenario is only as good as what it tries.** In most trials the agent had already spotted the problem by reading; the script supplied proof. A clean result covers what was tried and nothing more.
- **Python gets the deepest support.** JavaScript and TypeScript work in most skills. Exact step-by-step control in `crash-test`, `rush-test` and `growth-check` is Python only.
- **It costs tokens.** `ship-check` usually runs 2 to 5 checks, not all of them.
- Scenarios and results go in `.nobluff/`. Add it to `.gitignore`, or keep the scenarios you want to run again.

Want to add a skill? See [CONTRIBUTING.md](CONTRIBUTING.md). MIT licence.
