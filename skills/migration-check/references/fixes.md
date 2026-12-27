# Safer migrations

- **Expand and contract** for a rename, type change or drop while old code runs. Add a nullable column, deploy code that writes both, backfill, switch reads, stop writing the old one, then drop it in a later release.
- **Backfill** in small batches, outside the schema migration, resumably.
- **PostgreSQL locks:** set `lock_timeout`, build indexes CONCURRENTLY, add constraints NOT VALID and validate them in a later migration.
- **SQLite rebuilds:** copy columns by name, recreate every index and trigger, and turn foreign keys off before the transaction starts.
- **Backups:** a down step cannot bring back dropped data. Test restoring a backup.
