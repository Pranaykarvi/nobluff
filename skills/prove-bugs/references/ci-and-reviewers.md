# Recheck in CI

The README suggests ignoring `.nobluff/`, so nothing there reaches CI by itself. Commit two things from the review, where N is its number:

```
git add -f .nobluff/panel/runs/N/findings.json .nobluff/panel/runs/N/proofs
```

- `findings.json` says which findings are proven. It also holds the last output of each proof, so read it for private data first.
- `proofs/` holds the scripts. If one is missing, `recheck` exits 2.
- `report.md` and `reviewers/` aren't needed. Commit `reviewers/` only to share custom reviewers.
- `recheck` uses the highest-numbered run it finds. Commit one run, or the newest.

CI also needs `panel.py`. Copy it into the repo, for example to `tools/panel.py`, and run this from the project root:

```
python3 tools/panel.py recheck
```

Exit 1 means a bug is back or still there. Exit 2 means it could not tell. Both should fail the build. Ask the user before committing anything.

# Custom reviewers

`PANEL add "Payroll rules" --looks-for "..." --method "..."`, or edit `.nobluff/panel/reviewers/*.md`. The strongest ones carry knowledge the model lacks, such as past incidents or business rules.

`PANEL stats` shows how many of each reviewer's claims were proven. Suggest rewriting or removing the ones that mostly get refuted.
