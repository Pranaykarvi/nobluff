# Case file and checks

One JSON object per line. `id` and `input` are required, plus at least one of `expected`, `checks` and `judge`.

| Field | Meaning |
|---|---|
| `input` | Any JSON. Your command gets it as is, with `id` and `run`. It never sees the checks. |
| `expected` | The exact right answer, same as an `exact` check. Case matters in text. An object or list must be equal as JSON, in any key order. `want`, `answer`, `label` and `target` work too. |
| `checks` | List of checks. All must pass for the answer to pass. |
| `judge` | What "better" means here, for a blind judge. With checks too, the judge only breaks ties. |
| `tags` | `{"lang": "hi", "level": "hard"}` or a list. Results are shown per tag. |
| `group` | Same value for related cases (one chat, one document). They count as one. Without it, cases that differ only in numbers or ids are grouped for you. Not if the right answers hold different numbers, as in sums. |
| `split` | `dev` or `test`. |
| `critical` | `true`: any failed check in the new version means exit 1. |
| `sources` | `{"doc1": "text"}` for citation checks. Or let the command return `sources` with each answer. |
| `note` | Free text, such as the ticket the case came from. |

## Checks

Any check can have a `name`. Unknown fields are refused, so a typo can't switch a check off.

| Check | Passes when |
|---|---|
| `{"type": "exact", "value": "billing"}` | Same text, ignoring outer spaces. A list means any of them. |
| `{"type": "contains", "value": ["30 days", "receipt"]}` | All are in the text. Ignores case unless `"case": true`. "30" does not match "1300". |
| `{"type": "forbidden", "value": ["guarantee"]}` | None appears as a whole word. Use a regex for word stems. |
| `{"type": "regex", "value": "(?i)refund(ed)?"}` | Found anywhere. For "must not match", use `(?s)^(?!.*bad)`. |
| `{"type": "number", "value": 42.5, "tolerance": 0.1}` | Within `tolerance` or `percent`. With several numbers, set `"pattern": "total: (\\S+)"`. Reads 1,234.5, not 1.234,5. |
| `{"type": "json", "schema": {...}}` | Valid JSON that fits. `"allow_fence": true` accepts a code fence. |
| `{"type": "citation", "min": 1, "quotes": true}` | Every `[id]` is a real source. With `quotes`, quoted text of 12+ characters must be in a cited source. `pattern` sets another format, with one group for the id. |
| `{"type": "length", "max": 80, "unit": "words"}` | Between `min` and `max` words, chars or lines. |
| `{"type": "python", "file": "checks.py", "function": "check"}` | `check(output, case)` returns True, or `(False, "reason")`. The path is relative to the case file. |

Schema keywords: type, required, properties, additionalProperties (true or false), enum, const, items, anyOf, pattern, and the min and max ones for length, items and value. Others are refused. `format` is ignored.

A citation check shows that the source exists, not that it supports the sentence. Use a judge or a Python check for that.

## Output lines

`{"output": "..."}`, plus any of `cost`, `latency_ms`, `tokens`, `sources`. In saved files and with `--batch`, add `id`. For several runs, write several lines with the same id.

Use `{"error": "..."}` only when the service failed. If the product itself gave a bad answer or none, print that as the output, or it won't count as a failure.

A thin wrapper is usually enough:

```python
import json, sys
from myapp import answer            # your existing code
case = json.loads(sys.stdin.readline())
reply = answer(case["input"], prompt_file=sys.argv[1])
print(json.dumps({"output": reply.text, "cost": reply.cost}))
```
