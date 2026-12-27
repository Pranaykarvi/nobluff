# Fixes for bad growth

- One query per item: a join, or one `WHERE id IN (...)` per batch. In an ORM, eager loading.
- Full scan: an index on the filter and sort columns.
- Whole table for a page: `LIMIT` in the query. For deep pages, `WHERE id > last_seen`, not `OFFSET`.
- `x in some_list` in a loop: a set. Nested matching loops: a dictionary keyed by the match. `pop(0)`: a deque.
- Leak: limit the cache's size.

Try a fix in a scratch copy: `cp -R . "$(mktemp -d)/try"`, edit there, run the same scenario there. Check that the answer is unchanged too. Change the user's files only if asked.
