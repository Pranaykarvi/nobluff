# Other databases, ORMs and languages

## A pure function

Two lines do. `list(items)` is a fresh copy, for code that empties its input:

```python
def setup(n): return [f"user{i % (n // 2 + 1)}@x.com" for i in range(n)]
def run(items): return dedupe(list(items))
```

## Another Python driver

Put one of these in the scenario. Use a local test database, never production. Database settings in your environment are not passed on: give the test one with `--env DATABASE_URL=...`.

- psycopg, PyMySQL and similar: `import psycopg2, nobluff; nobluff.connects(psycopg2)` before the app connects. It wraps `connect`. For a connection you already hold, `conn = nobluff.db(conn)`.
- SQLAlchemy, any database except SQLite (which is counted already):
  ```python
  from sqlalchemy import event
  @event.listens_for(engine, "before_cursor_execute")
  def seen(conn, cursor, statement, params, context, many):
      nobluff.query(statement)
  ```
- Django, any database except SQLite: call `django.setup()` at the top of the scenario, then in `run`:
  ```python
  def seen(execute, sql, params, many, context):
      nobluff.query(sql)
      return execute(sql, params, many, context)
  with connection.execute_wrapper(seen):
      return client.get("/orders/").content
  ```
- A driver that can only write a log: `nobluff.query_log("queries.log")`. Lines added during `run()` are counted.

Hooks and logs don't count rows. Pass `nobluff.query(sql, rows=n)` if you know the number.

These databases have no plan check here. Run `EXPLAIN` on the slowest statement against a realistic amount of data. A small table is often scanned even when an index exists, so a scan there proves nothing.

Several sizes share one real database. Empty the tables at the start of `setup(n)`, or add `teardown(state)`. If the script can't tell that the data grew, add `def size(state)` returning the row count.

## Another language

1. Load data of the first size, clear the query log, run the operation once, and save the log. Repeat for at least three sizes, spread 8 times or more.
2. `GROWTH --from 50=.nobluff/50.log --from 500=.nobluff/500.log --from 5000=.nobluff/5000.log --max queries=10`

Logs that work: Postgres with `log_statement = 'all'`, the MySQL general log, Rails with `verbose_query_logs` (gives the source line too), Prisma, Hibernate and most plain-text SQL logs. The log must hold only that one operation. Check that the count at the smallest size matches what you see in the file.

To count other things, write a JSON object per size instead: `{"queries": 12, "rows": 50, "calls": 3}`. Other names are allowed and get a growth label.
