---
name: behaviour-diff
description: Runs hundreds of identical inputs through the old and new version of the code and lists every place the results differ, worst-looking first. Use after a refactor, rewrite, optimisation or language port, or to compare two releases or tags, when the user asks "did this change anything?", "is it safe to merge this cleanup?" or wants to know exactly what a change does, especially when tests are thin. Not for a dependency upgrade (use upgrade-check), comparing only signatures (use api-diff) or speed (use speed-proof).
---

# Behaviour Diff

"No functional changes" is the claim most worth checking. The old version is a free oracle.

`BEHAVE` means `python3 <this skill's folder>/scripts/behave.py`. Run it from the repo root. It works on temporary copies.

1. **Run the old tests on the new code.** It shows which promises changed on purpose and catches setup mistakes:
   ```
   BEHAVE --old v1.4 --new v1.5 --old-tests tests --test-cmd "python3 -m pytest -q tests"
   ```
   `--new` defaults to your working files.
   A fresh copy lacks git-ignored build output. Create it in each copy, here and in step 4: `--setup 'cp "$NOBLUFF_REPO/pkg/_version.py" pkg/'`, or a local build command. Never install in a copy: `node_modules` and `venv` are links to the user's own.
2. **Pick the surface.** List public functions, endpoints or commands whose code or dependencies changed. Compare at the highest stable level.
3. **Write one self-contained cases script**, `.nobluff/cases.py` (or `.js`, `.ts`, `.sh`, `.rb`). It prints one line per case:
   ```python
   import json, random
   from shop import price
   rng = random.Random(1)                      # same inputs every run
   def case(name, fn):
       try: r = {"out": fn()}
       except Exception as e: r = {"error": f"{type(e).__name__}: {e}"}
       print(json.dumps({"case": name, **r}, default=str))
   for q in [0, 1, -1, 10**9, None, "3", "", [], True, 2.5]:
       case(f"price edge {q!r}", lambda: price(q, 5))
   for i in range(500):
       q, d = rng.randint(0, 5000), rng.choice([0, 5, 12.5, 100])
       case(f"price q={q} d={d} #{i}", lambda: price(q, d))
   ```
   - Start each name with the function; results are grouped by it.
   - Hit each side of every changed condition.
   - Always include `None`, wrong types and numbers as strings.
   - Record side effects: rows written, calls made, inputs changed, order. Run stateful functions twice. Fake the clock, network and random ids.
4. **Run** `BEHAVE .nobluff/cases.py --old main`. Exit 0: no unexpected difference. 1: differences or unstable cases. 2: could not check. "NOT A VALID COMPARISON" means many cases hit the same error on both sides, or the output names a left-out variable (pass `--env NAME=test`). Fix the setup; raise `--max-same-error` only if that error is correct. `--json .nobluff/out.json` saves every case.
5. **Trace every group to a changed line.** Call it a regression, an intended change, or an old bug now fixed. Don't assume the last two; ask the user unless the task says so.
6. **Accept intended changes narrowly**, by name and by value, then run again:
   ```
   --expect '^price ' --expect-change '^(\d+)\.\d+$=>^\1(\.\d)?$'
   ```
   `--expect-change` narrows the `--expect` before it and must explain the whole difference. Patterns are tried on each changed value, then on the whole result. `\1` is what the old value's group matched. A bare `--expect` hides later regressions. Check the "intended:" line too.

**Comparing releases, or a repo you must not write to:** keep the cases file elsewhere: `BEHAVE /tmp/work/cases.py --old v1.4 --new v1.5`.

Keep `.nobluff/cases.py`, but commit it only if asked.

**Copies** leave out `.env` files, links that point outside the project and credential-like variables, and name each. If the code needs one, or the project is too big, read `references/copies.md`. It can still reach the network, local services and files by full path.

## Don't fool yourself

- Few distinct results, or a function that only ever raised, means little was tested.
- Don't drop a case because it differs or is unstable.
- Both versions use today's packages.

## Report

```
Compared: v1.4 -> v1.5, 1,240 cases over 9 functions
Old tests on new code: 2 fail, both in the changelog
Regressions: price("3", 5) was 15, now TypeError (shop.py:41)
Intended: 60 results rounded to 1 decimal
Ask: parse(None) was 0, now an error. Meant?
Not compared: refunds (needs a database)
```

No differences found isn't proof of identical versions.
