---
name: docs-check
description: Checks the claim "the README is up to date" by comparing Markdown docs with the project. Finds broken links and anchors, missing files, npm, make and just commands that no longer exist, wrong command-line options, stale environment variables, and Python or JavaScript examples that import things that changed. Can also run the examples in a temporary copy. Use when the user says "are the docs right?", "is the README up to date?", "do the examples still work?" or "check the docs before release", or after a rename. Not for grammar, tone, writing docs from scratch, or checking web links.
---

# Docs Check

`DOCS` means `python3 <this skill's folder>/scripts/docs_check.py`, run from the project root. It never changes the project.

## Steps

1. **Run the static check.** `DOCS` covers every Markdown doc, `DOCS README.md docs/` only some. It executes nothing.
2. **Run the examples** with `DOCS --run`, if you'd be happy to run this project's tests. Blocks run in a temporary copy, without `.env` files, outside links or credential-like variables; each is named. Anything that installs, deletes, moves, publishes, uses sudo, the network or a path outside the project is skipped and listed. It is not a sandbox: project code can still reach the network, services on this machine and your files. If something is missing or too big, read `references/copies.md`.
   If examples can't import their dependencies, pass `--python path/to/venv/bin/python`.
3. **Work through the results.**
   - `WRONG`: open the doc and the code at that line, then decide which side is right. The doc may describe the intended behaviour, and the code may be the bug.
   - `CHECK THIS`: the script isn't sure. Confirm or dismiss each one.
   - `SKIPPED`: nobody has checked these, including any command marked `not checked` because its options couldn't be read. Compare each with the code yourself.
   - `Nothing to compare for`: the script found none of these. If the docs mention some, check them by hand.
   - `LOW PRIORITY`: in the code but not in the docs. Mention what a user would miss.
4. **Check what a script can't.**
   - **Prose claims.** List every factual sentence: defaults, limits, versions, "always", "never". Find the line of code behind each one.
   - **Order of steps.** Does a step need something that a later step sets up?
   - **Fresh start.** Read as a newcomer. Follow the steps literally in a clean copy. If agents are available, give one only the docs and ask where it gets stuck. Get the user's approval before installing anything.
   - **Shown output.** Shell output in docs isn't compared.
5. **Fix only if asked.** Then run `DOCS` again. If the code looks wrong instead, ask the user first.

## Ways to fool yourself

- Deleting a broken example instead of fixing it.
- Pasting new output over old without asking whether it's correct.
- Rewording a line so the script stops recognising it.
- Reporting "docs are up to date" after a static run. Say that the examples weren't run.
- Treating exit 0 as proof. `CHECK THIS` and `SKIPPED` items may still be open.

## Report

Give each confirmed problem as `file:line`, what the doc says, what is true, and which side should change. Then give counts: checks made, blocks run out of blocks found, and what was skipped. List the prose claims you checked and those you couldn't.

If the answer must be short, drop the `LOW PRIORITY` notes first, then dismissed items, then claims that held up. Never drop confirmed problems, whether the examples were run, or what nobody checked.

## Limits

- Signature checks cover plain Python functions and classes.
- An option is accepted if any subcommand has it.
- JavaScript options are read from parseArgs, commander, yargs, minimist and similar, and from plain `process.argv` checks. In Go and Rust they are only searched for by name.
- JavaScript imports are checked, but not how the functions are called.
- Web addresses, reStructuredText and notebooks aren't checked.
- "Removed in commit" needs git history, so shallow clones find less.

Exit codes: 0 nothing wrong found, 1 something wrong, 2 could not check. `--json` prints data.
