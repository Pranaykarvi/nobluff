# Contributing

A skill gets into NoBluff only after it has caught something in a trial.

## Adding a skill

1. **Name the claim it checks**, such as "it's just a refactor". No claim, no skill.
2. **Let a script decide.** Agents write scenarios and judge meaning. The result comes from running something.
3. **Write tests** for the main catch, the clean case, bad input, and at least two false alarms.
4. **Run a trial.** Build a small project with problems hidden in it, plus some innocent-looking decoys. Give it to a fresh agent that knows nothing about them. Ask what the script caught by itself and what was confusing.
5. **Fix what the trial shows.** If the script called a real problem clean, run a second trial on a different project.
6. **Add a line to [TRIALS.md](TRIALS.md)**, including what it missed.

## Rules for scripts

- Python 3.8+ standard library only, one file per skill, macOS and Linux.
- Exit 0: nothing wrong found. Exit 1: problem found. Exit 2: could not check. Never exit 0 when nothing was checked.
- Work on temporary copies. Never change the user's files or git state. Leave out links that point outside the project, `.env` files and variables that look like credentials, and say so. Before any write or delete, check that the real path is inside the copy.
- The code that does this lives in `tools/safety.py` and is pasted into every script, so a single skill folder still works by itself. Edit it there, then run `python3 tools/sync.py`. The tests fail if a copy differs.
- An unexpected crash is exit 2, not 1.
- A false alarm costs more trust than a miss. When unsure, print CHECK THIS.
- Keep SKILL.md to 700 words (`wc -w`). Put depth in `references/`.

## Running the tests

```bash
for t in tests/test_*.py; do python3 "$t"; done
```

Needs git. Node and pytest are used where present.
