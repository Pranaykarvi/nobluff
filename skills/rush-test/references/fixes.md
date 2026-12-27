# Fixes for races

Let the database decide.

- **Duplicates:** a unique constraint, and handle the error it raises.
- **Stock, balances, counters:** `UPDATE ... SET n = n - 1 WHERE id = ? AND n > 0`, then check the row count.
- **Paired writes** (debit and credit, order and stock): one transaction, so nobody sees half. In memory, one shared lock.
- **Logic too big for one statement:** lock the row first (`SELECT ... FOR UPDATE`; `BEGIN IMMEDIATE` in SQLite), or a version column with retry.
- **Charges, emails, webhooks:** an idempotency key made once per intent, stored under a unique constraint before the call and sent to the provider.
- **Node, in memory:** check and reserve before the first `await`; release it if later work fails.
- **Deadlocks:** take locks in one fixed order.
- **Files:** write a temporary file, then rename. For read-change-write, lock too.

Not fixes: disabling the button (retries, two tabs and direct requests skip it), checking twice, a plain transaction at the default isolation level, a `threading.Lock` when the app runs several processes.
