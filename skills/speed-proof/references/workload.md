# Writing a good workload

The workload gets the size as its argument, runs on both versions and prints the result.

```python
import hashlib, random, sys
from shop import build_report
n = int(sys.argv[1])
rng = random.Random(1)                         # same input every run
rows = [(rng.randrange(n // 5 + 1), rng.randrange(10)) for _ in range(n)]  # few values, so ties
edge = [[], [(0, 0)], [(1, 5), (0, 5)]]        # empty, single, tied; add each limit in the code
out = [f"{i}: {row}" for i, case in enumerate(edge + [rows]) for row in [len(case), *build_report(case)]]
print("\n".join(out) if n <= 1000 else hashlib.sha256("\n".join(out).encode()).hexdigest())
```

- Call what users call, not the one inner function that changed.
- Shape the data like real data: duplicates, ties, misses as well as hits, values on each boundary. Random floats never tie.
- Print rows at small sizes and a checksum only at large ones, so a mismatch is readable.
- Keep set-up small next to the work. Build compiled code with `--setup "make"`.
- The workload and `--setup` see `$NOBLUFF_REF` (the version, or `working` for the current files) and `$NOBLUFF_REPO` (your repo). Don't print them: the outputs must match.

If the optimisation isn't written yet, profile first: `python3 -m cProfile -s cumtime`, `node --cpu-prof`, or the query plan. Making 4% of the time free saves 4%.
