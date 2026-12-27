---
name: access-check
description: Tests who can see and change what in your own app, running locally. Sends every request as each kind of user (anonymous, user A, user B, another company, admin) and compares the answers with rules written down first. Catches other people's rows in lists, refused writes that still happened, and routes with no rule. Use after adding endpoints, roles, teams, sharing or row-level security, or when the user asks "can users only see their own data?", "is this endpoint protected?", "can one customer see another's records?" or "test my permissions". Not for live or staging sites, other people's apps, payload fuzzing, scanning, or password and session strength.
---

# Access Check

`ACCESS` means `python3 <this skill's folder>/scripts/access.py`. Run it from the project root. It accepts only local addresses, with no override. It runs in a temporary copy, but can reach the network and services on this machine. `.env` files, links out of the project and credential-like variables are left out and named; `references/spec.md` says how to pass one. Never run installs in the copy.

1. **Write the rules from the product, not the code.** Make a table: actors across, actions down, each cell `allow`, `deny`, `not-listed` (a list without the owner's rows) or `only-own` (a list with nobody else's rows). Ask about unclear cells. If nobody knows, assume the stricter rule and say so.
2. **List the routes:** `ACCESS routes`. Add what it missed.
3. **Use a throwaway database** and test accounts. The run writes data.
4. **Write the spec.** Read `references/spec.md` for all keys, sign-in recipes and in-process apps. Short form, `.nobluff/access.json`:
   ```json
   {"base": "http://127.0.0.1:{port}", "start": "python app.py --port {port}",
    "actors": {
      "anonymous": {},
      "alice": {"login": {"method": "POST", "path": "/login", "body": {"email": "a@x.test", "password": "test"}}, "marker": "mk-alice-7f3a"},
      "bob": {"login": {"method": "POST", "path": "/login", "body": {"email": "b@y.test", "password": "test"}}, "marker": "mk-bob-91c2"}},
    "setup": [
      {"as": "alice", "method": "POST", "path": "/notes", "body": {"text": "mk-alice-7f3a"}, "save": {"note": "id"}},
      {"as": "bob", "method": "POST", "path": "/notes", "body": {"text": "mk-bob-91c2"}}],
    "requests": [
      {"path": "/notes", "expect": {"anonymous": "deny", "others": "allow"}},
      {"path": "/notes/{note}", "owner": "alice", "expect": {"alice": "allow", "others": "deny"}},
      {"method": "PATCH", "path": "/notes/{note}", "body": {"text": "by {actor}"}, "owner": "alice",
       "verify": {"path": "/notes/{note}"}, "expect": {"alice": "allow", "others": "deny"}}]}
   ```
   Markers are text only that actor's data has. One in the wrong answer is a leak. If rows exist, drop `setup` and copy a unique title from the seed file or database, not from the app's answers.
   For anything usable once (a voucher, an invite, a delete), give each actor a fresh one with `before` or `reset`.
   Totals carry no marker. Work out each actor's right number by hand: `"values": {"alice": {"total": 300}, "bob": {"total": 40}}`.
5. **Run** `ACCESS run .nobluff/access.json`. Exit 0: all matched. 1: mismatches. 2: something wasn't checked, never a pass. Read the last line.
6. **Trace each mismatch** to a line. `HOLE` means data was shown or changed. `check this` may be harmless. Fix a hole before chasing its knock-on effects. Never change a rule unless the user says so.
7. **Cover the gaps.** Add rules for uncovered routes, or list them in `skip_routes` with a reason.

## Easy to miss

- Search, export, counts, file downloads, nested ids, creating rows for another owner.
- **Row-level security.** Run the app with its real database role. Owners, superusers and service keys usually skip policies. Test writes too.
- **Roles changing mid-session.** In a `before` step, promote, sign in, then demote. The old session must now be denied.

## Ways to fool yourself

- Copying rules from the code, or changing them to fit the app.
- Testing only as admin, or within one company.
- Silencing results with `nobody`, `may_show`, `sees` or `ignore`.

## Report

Group by role:

```
Anonymous: refused everywhere (6 of 6).
Member: sees own notes only. PROBLEM: search shows other companies' notes (search.py:31).
Admin: sees everything, as intended.
Not checked: 2 routes, export totals.
Assumed: members can't delete. Please confirm.
```

## Limits

- It checks only listed requests, on a list's first page.
- The route scan misses dynamic routes, server actions and server-rendered pages.
- It can't see a tunnel, or a remote database set in code.
- A match doesn't prove the app secure.
