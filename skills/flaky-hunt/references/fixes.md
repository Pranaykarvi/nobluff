# Usual fixes, by cause

| Why | Usual fix |
|---|---|
| polluted by an earlier test | Check whether it is always red in the default order or only in some. Make the polluter undo its change, with a fixture or `addCleanup`. Don't patch the victim. |
| needs an earlier test | Give the test its own setup. |
| random or timing | Seed or inject the randomness. Wait for the event, not for a time. |
| hash order | Normal runs here fix the seed, so report the share of failing seeds. Sort before comparing, or compare as sets. If users see the order, fix the product. |
| time zone, date | Pass the clock in. Use aware datetimes. |
| locale | Set the encoding and format explicitly. |
| leftover files | Write to a temp folder. |
| CPU load | Remove the time limit from the assertion, or fake the clock. |
| BROKEN | It fails every time. It was never flaky. |

"Not settled" and "rare, cause not found" are not causes.

## When it can't be fixed now

Quarantine it honestly, with the user's agreement. Move it out of the blocking run, keep running it and recording results, and write down the cause so far, an owner and an end date. Say what is now unprotected.
