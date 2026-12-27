---
name: Failure paths
looks_for: Partial writes, retries that repeat side effects, swallowed errors, missing rollback or cleanup, bad idempotency.
method: Stop execution after each side effect in turn. What is left behind, and what happens on retry?
---
