# Fixes for crashes and retries

- **Idempotency key:** make it once, save it before the call, and send the same key and details on every retry. The service must honour it.
- **Files:** write a temp file in the same folder, fsync it, then `os.replace` it over the old one.
- **Database:** put changes that belong together in one transaction. Add a unique constraint.
- **Outbox:** save the message in the same transaction as the data. A worker sends it, then marks it sent. That can still send twice, so the receiver needs a key.
- **try/except is not a fix for a kill.** No cleanup code runs. Recovery must work from what is on disk.
