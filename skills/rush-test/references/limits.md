# Limits of Rush Test

- No failure found isn't proof. Say how many schedules or rounds were tried.
- HTTP and command rounds rely on chance and can't be replayed.
- Async code and other languages need the HTTP or command way.
- Only sqlite3 waits are controlled. SQLite passing says little about Postgres or MySQL isolation.
