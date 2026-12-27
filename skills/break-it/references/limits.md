# Limits of Break It

- Don't trust "1000 counted" when results hardly vary, or most inputs were refused.
- Holding for 1000 cases is not proof. Rare combinations need `--cases 20000` or a better generator.
- The smallest input found may not be the smallest there is. Numbers in text are cut to the fewest digits, not to the exact limit.
- Failures group by error type and line, or by rule. Two bugs breaking one rule show as one until the first is fixed.
- A hang means no answer in 3 seconds, tried twice, the second time with double. Slow code needs `--timeout`.
- "CHECK THIS" failures didn't repeat. Look for shared state, time or randomness.
- Threads and timing bugs are out of reach.
- With `--can-fail`, a property that already failed on the real code counts as tested.
