---
name: State
looks_for: Shared mutable data, stale or wrongly keyed caches, races, lifecycle errors, values that leak between calls or records.
method: For every object that outlives one call, list who writes it and who reads it, then run two operations back to back or interleaved.
---
