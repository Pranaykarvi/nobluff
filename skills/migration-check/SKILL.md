---
name: migration-check
description: Tries a database migration on a throwaway SQLite or PostgreSQL database filled with awkward rows, then lists lost rows, cut values, dropped columns, missing indexes, triggers and defaults, rules that real data would break, table locks, and down steps that don't restore. Works with .sql files (dbmate, goose, Flyway, Prisma) and with any migration command (Alembic, Django, Knex). Use before merging or deploying a schema change, or when the user asks "is this migration safe?", "will this lose data?", "can we roll this back?", "will this lock the table?" or "can I drop this column?". Not for speeding up queries, designing a schema from scratch, or running a migration on a real database.
---

# Migration Check

A migration that passes on an empty database can still lose data on a full one.

`MIG` means `python3 <this skill's folder>/scripts/migcheck.py`, run from the project root.

1. **Read the migration.** Ask what is deployed, and whether old code runs during the deploy.
2. **Work each cast and calculation by hand**, with three real values each. Money, dates and units above all. `CAST(amount AS INTEGER) * 100` turns 499.50 into 49900 and '1,200' into 100.
3. **Run it.** Never pass a real database.
   - SQL files: `MIG --engine sqlite --migrations db/migrations --base main`. Without `--base` or `--new`, it takes uncommitted files, or else the last one.
   - Other tools: `MIG --engine postgres --old-cmd "alembic upgrade abc123" --new-cmd "alembic upgrade def456" --down-cmd "alembic downgrade abc123" --sql-file new.sql`
   - `--sql-file` feeds the lock and conversion checks: save the output of `alembic upgrade abc123:def456 --sql` or `manage.py sqlmigrate`.
   - Commands run in a copy of the project and get `DATABASE_URL`. Change that with `--env "DB_FILE={path}"`. The copy has no `.env` files or links that lead outside, and database settings and credentials in your environment are not passed on.
   - **It refuses (exit 2) when a command might reach another database:** a database variable, address, host or file in the environment, project or command. Map the variable with `--env`. Pass `--trust-config` only after you have read how the command picks its database, and tell the user. Never use it just to get past the refusal.
   - A command can still reach the network, services on this machine and absolute paths. `node_modules` and `.venv` are links to the real ones, so never install packages in the command.
   - PostgreSQL needs a local server, `psql` and `createdb`.
4. **Work through the result**, top first.
   - PROBLEM: start with deleted rows and wrong values. Name the seed rows that went and what points at them. If the loss is intended, get the user's yes, then use `--expect 'users\.phone: Column is gone'`.
   - CONVERTED VALUES: compare the samples with your answers. Rows marked `seed` are real shapes; the rest are made up.
   - DEPENDS ON YOUR DATA: it fails only if such rows exist. Use `--assume` only after the user checks.
   - RUN THESE: give the user the printed SELECTs for the real database. Don't run them yourself. Ask for counts first; rows may hold personal data.
   - CHECK THIS: open each one and decide.
5. **Better data.** If the user has an anonymised sample, pass `--seed sample.sql`.
6. **Fix, then run the whole check again.** Read `references/fixes.md` first.

## Don't fool yourself

- Exit 0 does not replace step 2. Values can look sound in the wrong unit.
- Don't write a seed that avoids the failure, or add `--assume` because data "should" be clean.
- Don't use a wide `--expect` such as `.*`.
- Don't edit a migration that has already run somewhere. Add a new one.

## Report

Say what ran, on which engine, with how many seeded and made-up rows. State whether foreign keys were on. List problems, conversions with samples, unanswered data questions, accepted losses, gaps, and whether the down step restores everything.

Limits: running time is not measured. Locks are read from the SQL; only table rewrites are measured. Roles, functions and settings are not compared. MySQL is not supported. Exit 0 means no problem was found on this data, not that production is safe.
