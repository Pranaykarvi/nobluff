---
name: api-diff
description: Compares the public interface of two versions of a project and lists what breaks existing callers, what needs a look and what was added, then suggests the version bump. Covers Python functions, classes and re-exports, argparse and click flags, OpenAPI JSON, package.json, pyproject.toml and, roughly, .d.ts files. Use before a release, when reviewing a library, SDK, CLI or API change, or when the user says "no breaking changes", "is this backwards compatible?", "major or minor?", "will this break anyone?" or "write the migration notes". Not for changed results from the same call (use behaviour-diff) or database schemas.
---

# API Diff

This lists the old interface and checks each item against the new one by reading. It never imports or runs the project.

`API` means `python3 <this skill's folder>/scripts/apidiff.py`. Needs git.

1. **Pick what callers use today.** For a release, the last published tag: `API --old v1.4.2`. For a branch: `API --old main --merge-base`. The new side is the working files unless you pass `--new REF`. In an app or monorepo, name the folders others import: `API --old main packages/sdk`.
2. **Read the levels.** `BREAKING`: a call that worked can now fail. `CHECK THIS`: it depends on use, or reading can't settle it, such as a changed default or a narrowed type. `ADDED`: safe. Exit 0 means no breaking change found, 1 means found, 2 means it could not fully check. Exit 0 can still come with `CHECK THIS` items; `--strict` makes them fail.
   `INTERNAL` items don't count: developer scripts and separate packages in the repo. Name a package's folder to judge it.
   `[undocumented]` breaks still exit 1. If nothing else broke, two versions are suggested: ask the user whether such names are private.
3. **Settle every `CHECK THIS`.** Open both lines and say yes or no with the reason.
4. **Look for real callers.** Search this repo, sibling projects, docs and CI files for the broken form, not the bare name: `git grep -nF -e 'entries='` for a parameter, `-e '.total()'` for a method that became a property, `-e '--cat'` for a flag. For positional breaks, count each call's arguments. Say where.
5. **Cover what a script can't see.** Read the diff for changed return values, exceptions, output formats, side effects and config keys. Run `behaviour-diff` on the functions that changed, or use the recipe below.
6. **Suggest keeping old callers working** where it is simple: a re-export, an alias, or a default for a new field placed last. Edit only if asked.
7. **Write a migration note** for each break that stays: who is affected, code before and after, and the error they will see. Put silent wrong values first. Run the "before" on the old version and the "after" on the new.

## Run old and new side by side

From the repo root, with a snippet that prints results and the module's `__file__`:

```bash
T=$(mktemp -d); mkdir "$T/old"; R=$PWD; export PYTHONDONTWRITEBYTECODE=1
git archive v1.4.2 | tar -x -C "$T/old"
# write $T/try.py, then:
cd "$T"
PYTHONPATH="$T/old:$T/old/src" python3 try.py
PYTHONPATH="$R:$R/src" python3 try.py
```

Check that `__file__` differs, or you ran one version twice. This runs project code: touch no real data.

## Ways to fool yourself

- Comparing with a commit callers never had, instead of the published version.
- Using `--expect 'regex'` for breaks the user has not accepted. Accepted ones still count towards the version.
- Narrowing the paths to hide a break.
- Skipping `not read` and `not compared` lines.

## Report

Verdict and suggested version first, then a table:

| Change | Old and new location | Who breaks | Fix |
|---|---|---|---|

Then your answer for each `CHECK THIS`, and what was not compared. Short on space? Drop `ADDED`, then settled checks. Never drop a break or what was not compared. Say "no breaking change found in the interface", not "no breaking changes".

## Limits

Reads only what is written plainly. It misses names, flags and signatures built while running, what an unknown decorator does to a function, and inheritance from other packages. Regular `.ts` and `.js` source, Typer options, YAML specs and other languages are not compared. Convert YAML specs to JSON first. `.d.ts` results are approximate.
