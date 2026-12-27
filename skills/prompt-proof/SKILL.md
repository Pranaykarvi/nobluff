---
name: prompt-proof
description: Checks "the new prompt is better" by running the old and new version on the same cases, then says better, worse, no clear difference or too few cases, and lists every case that used to pass and now fails. Works for prompts, model swaps, and retrieval (RAG) or agent settings. Runs blind A/B judging where a check can't decide. Use after editing a prompt, changing model or retrieval, or when the user asks "is this prompt actually better?", "can we switch to the cheaper model?", "did my prompt change break anything?" or "run evals on this". Not for writing prompts, ranking public models, or testing ordinary code.
---

# Prompt Proof

`PROOF` means `python3 <this skill's folder>/scripts/proof.py`. Run it from the project folder. The script calls no AI service. Your two commands may, which can cost money and send data.

**Already have cases and both outputs?** Each file has one JSON line per case with the same `id`: cases need `input` and `expected` (or `checks`), outputs need `output`. Then run this and go to step 7:
`PROOF run cases.jsonl --old-outputs old.jsonl --new-outputs new.jsonl --prompt new.txt`
Always pass `--prompt`: it finds cases copied into the prompt as examples. For a cheaper model, add `--claim not-worse --margin 5`. If there is no prompt file, say `--no-prompt`.

1. **Collect cases from real failures**: tickets, logs, bad answers users reported. Add ordinary cases that work today. Remove private data. Aim for 40+ situations. Reworded copies add nothing. Cases differing only in numbers or ids count as one.
2. **Write the checks before you see any output from the new version.** Read `references/cases.md` for the format. One JSON line per case:
   `{"id": "refund-late", "input": "Can I return this after 40 days?", "checks": [{"type": "contains", "value": "30 days"}], "tags": {"lang": "en"}}`
   Use checks for facts, format and limits. Add `"judge": "what a better answer does"` only for what they can't decide. Ask the user to confirm what counts as right.
3. **Hold some back** if the prompt is still being tuned: `PROOF split cases.jsonl --out cases.split.jsonl`. Tune on `dev`. Don't open `test`.
4. **Look for weak spots**: `PROOF check cases.split.jsonl --prompt new.txt`.
5. **Run it.** Tell the user how many calls first. Each command reads a JSON line and prints `{"output": "..."}`:
   `PROOF run cases.split.jsonl --split test --old "python app.py old.txt" --new "python app.py new.txt"`
   - Logins aren't passed on unless named. Add what the script asks for: `--keep-env OPENAI_API_KEY`.
   - Cases run three times if outputs vary.
6. **Judge blind**, if it says WAITING FOR THE JUDGE. Give a person or a fresh agent the `judge/` folder and nothing else. Don't judge it yourself if you wrote the prompt or saw outputs. Don't open the folder above, which holds the key. Then run `PROOF verdict`.
7. **Read every regression**, even when the headline says BETTER. Follow up `!` lines.

Exit 0: the claim held. Exit 1: worse overall or on one tag, no clear difference, or a `critical` case failed. Exit 2: not settled.

## Don't fool yourself

- Don't loosen a check because the new version fails it. If a check is wrong, fix it, score both versions again, and say so.
- Don't drop cases, change `--margin` or rerun until it passes. Earlier runs are remembered.
- One look at the held-out cases per finished version. After choosing between several, confirm on fresh cases.
- If the judge is unreliable, narrow the question or turn it into checks. Don't lower `--min-agreement`.
- For TOO FEW CASES, add cases. More runs don't replace them.

## Report

Give the verdict, cases, wins, losses, ties and the likely range. Then list the regressions, what the old version gets wrong today, any worse tag (a small one is weak evidence), and changes in cost, speed and length. Say where cases came from, who judged, and what isn't covered.

## Limits

The result holds for cases like these, with today's model. A steady judge can be wrong: read some verdicts. Style can give a version away even in blind pairs. The prompt overlap check finds copies and near copies, not paraphrases. Your commands run in the current folder, not a copy, with network.
