---
name: speed-proof
description: Checks "it's faster now" by timing the same workload on the old and new version in turns, then says faster, slower or no clear difference, with a margin for noise. Also catches wrong output, wins on small inputs that become losses on large ones, and machines too noisy to trust. Use after an optimisation, a cache, a query or algorithm change, or a rewrite, or when the user asks "is this really faster?", "did that speed anything up?", "benchmark this against main" or "did we get slower?". Not for a dependency upgrade in general (use upgrade-check), slowness that grows with data (use growth-check), load testing a live server, or finding what is slow.
---

# Speed Proof

One run before and after proves nothing. This runs both versions many times, taking turns, and checks that their answers match.

`SPEED` means `python3 <this skill's folder>/scripts/speed.py`. Needs git. Run it from the project folder.

It works on temporary copies. `.env` files, links that leave the project and credential-like shell variables are left out, and the script names each. If the code needs one, or the project is too big to copy, read `references/copies.md`. It can still reach the network and services on this machine. Never install into `node_modules` or `.venv`: they are the real ones.

1. **Read the diff and the docs first.** What could it break: order, ties, rounding, stale caches? Not written yet? Profile first.
2. **Write the workload** in `.nobluff/work.py` (or `.js`, `.ts`, `.sh`, `.rb`). It gets the size as its argument, runs on both versions and prints the result. Read `references/workload.md` for an example. Call what users call, on data shaped like real data: ties, misses, boundary values. Build compiled code with `--setup "make"`. `$NOBLUFF_REF` names the version being run.
   On `PackageNotFoundError` the package needs installed metadata: `--setup "python setup.py egg_info"`, or without a setup.py `--setup "python -m pip install --no-deps --target . ."`.
3. **Run it** with sizes up to the largest that production sees:
   `SPEED .nobluff/work.py --old main --sizes 1000 10000 100000 --startup-size 1`
   `--startup-size` is a size with almost no work. Aim for at least 0.2 s of work in the **old** version at the largest size, beyond start-up.
4. **Read the result.** The old version is first timed against itself. A gain must beat both that noise and `--min-effect` (5%).
   - Exit 0: faster at the largest size, slower at none.
   - Exit 1: slower somewhere, no real gain, wrong output, or the new version failed.
   - Exit 2: not settled, including a result only just past the limit. The script stops early when noise is hopeless, and says what helps and how long it takes.

   When wall time is too noisy but CPU time is steady, the verdict says "by CPU time". Repeat that wording. CPU time can't see waiting.
5. **If outputs differ**, report that first, with the first differing line from each version. Then time a workload where both agree, to answer the speed question. `--keep-timing` times the mismatched one anyway; label those numbers as not like for like.
6. **Follow up every `!` line.** It may mean the gain costs memory or CPU, the lead shrinks with size, or the new version reads files left by its last run.

For a change that only must not slow things down, use `--claim not-slower`.

## Don't fool yourself

- Choose the workload, sizes and limits before seeing results. Don't change them afterwards.
- After exit 2, one rerun with more runs is fine if you report both. Rerunning until it passes isn't.
- Use `--ignore` only for text that isn't part of the answer, such as a printed duration.

## Report

Give the sizes, old and new times, the likely range, the noise and the machine. Say what isn't covered. Write "38% less time to build a 100,000 row report", not "38% faster app". Include losses, extra memory and unsettled sizes.

## Limits

It times whole processes on this machine, so it can't see changes of a few milliseconds. Both versions use the packages installed now. Ignored files aren't copied; pass them with `--data`. Peak memory below the script's own size shows as "under N MB".
