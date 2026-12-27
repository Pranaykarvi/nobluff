# Writing a spec

Start every spec with `import breakit as b`. No install is needed; the script provides the module. The project root and `src/` are importable.

## Properties

`gens` is one generator, or a tuple with one per argument.

| Call | Rule |
|---|---|
| `b.never_crashes(name, gens, fn, allow=[...])` | Only listed errors may be raised. |
| `b.rejects(name, gens, fn, error=ValueError)` | Every input is invalid, so this error must be raised. |
| `b.round_trip(name, gen, there, back)` | `back(there(x)) == x` |
| `b.within(name, gens, fn, lo=0, hi=lambda price, pct: price)` | Limits are numbers, or functions of the inputs. |
| `b.order_free(name, gens, fn)` | Shuffling the first argument, a list, changes nothing. |
| `b.same_as(name, gens, fn, slow)` | Agrees with a simple version. Both may refuse with an `allow` error. |
| `b.idempotent(name, gen, fn)` | `fn(fn(x)) == fn(x)` |
| `b.keeps_input(name, gens, fn)` | The arguments are not modified. |

All take `allow=`, except `rejects`. A case refused with a listed error still counts for `never_crashes`, `order_free` and `same_as`. Elsewhere it is thrown away, because the rule was never reached. `tol=` allows for float rounding: the default is 1e-9 for `order_free` and `same_as`, exact for the rest.

Anything else:

```python
@b.prop(b.lists(b.ints()), b.ints(0, 20), allow=[KeyError])
def page_is_part_of_list(items, size):
    b.assume(size > 0)            # throw this case away
    b.tag("empty" if not items else "full")   # shows how often each sort came up
    out = b.run(first_page, items, size)      # copies arguments, awaits async, uses up iterators
    assert out == items[:len(out)]
    return out                    # lets the script count how varied results are
```

For code with state, generate a list of operations and compare with a plain dict or list after each one:

```python
op = b.one_of(b.tuples(b.just("put"), b.pick("abc"), b.ints()), b.tuples(b.just("get"), b.pick("abc")))
@b.prop(b.lists(op))
def cache_acts_like_a_dict(ops): ...
```

## Generators

| Call | Gives |
|---|---|
| `b.ints(lo, hi, also=[100])` | Edges, powers of two, and up to 10**400 when there is no limit. Give the limits the docs state. `also` adds thresholds named in the docs and their neighbours. |
| `b.floats(lo, hi, nan=False, inf=False)` | Finite unless asked. Includes -0.0, tiny and huge values. |
| `b.decimals(lo, hi, places=2)` | `Decimal`, for money. |
| `b.text(alphabet=None, min=0, max=None, surrogates=False)` | Empty, whitespace, combining marks, right-to-left, emoji, number-like, very long. |
| `b.near(["1h30m", "5s"])` | Valid examples, whole or damaged. Best start for parsers. |
| `b.binary()`, `b.bools()`, `b.just(v)`, `b.pick([...])` | Put the simplest option first in `pick`. |
| `b.lists(g, min, max, unique=False)` | Repeats elements on purpose. |
| `b.dicts(k, v)`, `b.record(id=g, name=g)`, `b.tuples(g, g)` | |
| `b.one_of(g, g)`, `b.maybe(g)` | `maybe` adds `None`. |
| `b.nested(leaf, branch, max_depth=100)` | `b.nested(b.ints(), b.lists)`; some values go very deep. |
| `b.json_values()` | Any JSON value. |
| `b.dates(lo, hi)`, `b.datetimes(lo, hi, zone=None)` | 1900 to 2100 by default. Leap days, year ends. With `zone="America/New_York"`, both sides of clock changes (Python 3.9+). |

Combine with `.map(fn)`, `.filter(ok)`, `.then(fn)` where `fn` returns the next generator, and `b.build(User, g, g)`. Prefer `.map` to `.filter`: `b.ints().map(lambda n: n * 2)`, not a filter for even numbers. For nesting deeper than 100, build text: `b.ints(0, 5000).map(lambda n: "[" * n)`.

## Other languages

`fn = b.command(["node", ".nobluff/adapter.mjs"], fn="slug")` gives a function to use in any property. One process handles all cases. Errors are matched by name: `allow=["RangeError"]`.

The program reads one JSON object per line and answers each with one line, flushed at once:

- in: `{"id": 1, "fn": "slug", "args": ["Hi"]}`
- out: `{"id": 1, "out": "hi"}` or `{"id": 1, "error": "RangeError", "message": "...", "at": "slug.js:12"}`
- The first line is `{"id": 0, "ping": true}`. Answer it with any line that has `"id": 0`.

`at` is optional. It lets the script tell two crashes of the same type apart.

```js
import readline from "node:readline";
import { slug } from "../src/slug.js";
const fns = { slug };
const odd = (k, v) => typeof v === "number" && !Number.isFinite(v) ? { $float: String(v) } : v;
for await (const line of readline.createInterface({ input: process.stdin })) {
  const { id, fn, args, ping } = JSON.parse(line);
  let r = { id };
  if (!ping) {
    try { r.out = await fns[fn](...args); }
    catch (e) {
      const at = (e.stack || "").split("\n").find((l) => l.startsWith("    at ")) || "";
      r = { id, error: e.name || "Error", message: e.message, at: at.replace(/.*[/\\]([^/\\]+:\d+):\d+\)?$/, "$1") };
    }
  }
  console.log(JSON.stringify(r, odd));
}
```

NaN and infinity travel as `{"$float": "NaN"}`, bytes as `{"$bytes": "base64"}`, dates as ISO strings. Turn them back in the adapter if you generate them. Keep the `odd` step: plain `JSON.stringify` turns NaN into null and hides the bug. Integers beyond 2^53 are thrown away, since JavaScript can't hold them; pass `big_ints=True` for languages that can.
