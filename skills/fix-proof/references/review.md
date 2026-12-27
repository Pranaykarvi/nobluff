# Reviewing someone else's fix

1. Run `prove` on their commit: `FIX prove --old SHA~1 --new SHA --cmd "python -m pytest"`.
2. **Whatever it says, write your own test** from the words of the issue, before reading theirs closely. Keep yours outside the repo and run it on today's code:
   `FIX prove --old SHA~1 --cmd "python -m pytest" --tests /tmp/test_issue.py`
   A test folder is picked for the copy; use `/tmp/test_issue.py:api/tests/test_issue.py` to choose.
3. If it fails, compare the `new:` and `old:` lines. The same failure means that input was never fixed. If it passes at SHA but fails today, something broke it later: `FIX bisect --good SHA --cmd ... --tests /tmp/test_issue.py`.

# Searching history with bisect

A plain script works too: `--cmd "python check.py" --also check.py`, with exit 0 for no bug, 1 for bug, 125 for can't tell. Commits that can't run are skipped. Exit 0 means found, 2 means not. The commit found is where the symptom began, not always where the mistake is.

# Test commands

- pytest, unittest, jest, vitest and `go test` give a result for each test. `npm test`, `npx vp test` and similar are recognised through the scripts in `package.json`. If something else hides the runner, name it: `make test` that runs pytest needs `--kind pytest`, a script around vitest needs `--kind vitest`.
- Any other command gives only an exit code. You lose which test failed and why, so `prove` needs `--expect` to reach exit 0, and `--suite` for the rest.
