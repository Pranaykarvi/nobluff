---
name: growth-check
description: Checks "it will scale" by running one operation on growing data and counting database queries, rows, external calls, memory and lines run, then naming the line behind any bad growth. Catches one query per item (N+1), nested loops, slow list and string work hidden in one line, whole tables loaded to show one page, missing indexes in SQLite and memory leaks. Use before launch, on a new list page, report, import or endpoint, or when the user asks "will this scale?", "what happens with 100,000 users?", "is there an N+1 here?" or "why is it fine locally but slow in production?". Not for comparing an old and new version (use speed-proof), load testing a live server or many users at once.
---

# Growth Check

`GROWTH` means `python3 <this skill's folder>/scripts/growth.py`. Run it from the project folder. It works on temporary copies without `.env` files, links that lead outside, or credentials from the environment, and prints what it dropped. Options: `--with-env-file`, `--keep-env NAME`, `--env NAME=VALUE`. The code can still reach the network, services on this machine and absolute paths.

1. **Choose the size that will really happen.** Ask, or look at production counts: rows now, growth per month, and the largest single customer, not the average.
2. **Set limits before running.** For example: one page load may use at most 10 queries at any size.
3. **Write the scenario** in `.nobluff/scale.py`:
   ```python
   import sqlite3, nobluff                    # nobluff is supplied by the script
   from shop import db, mail, orders
   LIMITS = {"queries": 10, "memory": "50MB"}
   PAGE = 20                                  # only if this shows one page
   nobluff.watch(mail, "send", returns=None)  # count it and fake it
   def setup(n):                              # not counted
       conn = sqlite3.connect("scale.db")
       db.create_tables(conn)                 # the real schema, with its real indexes
       conn.executemany("INSERT INTO orders (id, customer_id) VALUES (?, ?)", [(i, i % (n // 5 + 1)) for i in range(n)])
       return conn
   def run(conn):                             # counted
       return orders.list_page(conn, page=1)
   ```
   Several operations can share one setup: `run_list(conn)`, `run_search(conn)`. Call what users call, including the template, where lazy loading hides. Search for a rare term too. For a pure function, Postgres, MySQL, an ORM or another language, read `references/other-setups.md`.
4. **Run** `GROWTH .nobluff/scale.py --real 200000`. It counts at 50 to 1,350 items, then times larger sizes, up to `--real`. Start above the page size. `--python .venv/bin/python` uses the project's packages.
5. **Read it.** Costliest at the real size comes first. Exit 0: no bad growth found. Exit 1: a `PROBLEM`. Exit 2: not settled. Look into each `CHECK` too.
   "Time grows faster than anything counted" means slow work is hidden in one line or a library. Look in the function it names. Never report it as clean.

## Which growth is fine

| Count | Fine | Not fine |
|---|---|---|
| Queries, external calls | constant, or one per large batch | one per item |
| Rows, memory | constant for a page, linear for an export | linear for a page |
| Lines run | up to n log n | quadratic, unless n has a hard cap |

If growth is intended, say why. Set `ALLOW = {"rows": "linear"}` or `{"scan": ["countries"]}`.

Before suggesting a fix, read `references/fixes.md` and try it in a scratch copy. Change the user's files only if asked.

## Don't fool yourself

- Make data that looks real. If every order has the same customer, a cache hides the N+1.
- Don't raise a limit, drop the largest size or add `ALLOW` to get a pass.
- Say that counts and times at `--real` are estimates.

## Report

> **Will it scale?** No. Order list, 50 to 1,350 orders; 200,000 expected.
> **Problem:** one customer query per order, `shop/orders.py:31`. 1,351 queries at 1,350 orders. The limit is 10.
> **Fix tried in a copy:** join. 1 query at every size, same output.
> **Not covered:** search, Postgres plans, many users at once.

## Limits

Plans and full scans are checked for SQLite only. Work inside C libraries, such as pandas, shows only in the timing, which `--counts-only` skips. Locks, network delay and cache size aren't covered.

Offer to keep or delete the scenario afterwards. Don't commit it unasked.
