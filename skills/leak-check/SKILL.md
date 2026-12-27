---
name: leak-check
description: Checks the claim "we don't log or expose private data" on your own project, on your own machine. Pushes marked fake emails, cards, passwords and tokens through the app, mostly down its error paths, then searches logs, error pages, responses, database columns, temp files, exports and outgoing calls for them, including encoded, cut and badly masked copies. Use before a release, after adding logging, analytics, error tracking or a payment or sign-up flow, or when the user asks "are we logging passwords?", "does this leak personal data?", "what ends up in our logs?" or "is it safe to send these logs to support?". Not for live systems, searching real customer data, who may see which record, or a legal privacy review.
---

# Leak Check

`LEAK` means `python3 <this skill's folder>/scripts/leak.py`, run from the project root. The app runs in a temporary copy with local fakes, but can still reach the network and services on this machine. `.env` files, links out of the project and credential-like variables are left out and named. Never run installs in the copy. Never use real data.

1. **Follow the data.** List where each private value enters, who receives it and where it is written, including analytics, queues and exports.
   The app makes secrets too: session tokens, reset links, one-time codes. Name them in `TRACK` and call `t.track("session", value)` in the path that gets one.
2. **Get leads:** `LEAK static`. Zero lines proves nothing.
3. **Write the scenario:** `LEAK template > .nobluff/leak.py`. Read `references/scenario.md` first. These matter:
   - `CONTROL_IN`: where the harmless control value must turn up. Name the real log. If a fix removes it from the log, use a fixed log line as control.
   - `ALLOW`: each place a value belongs, with a reason. Decide from the product, before running. All else is a finding.
   - Paths, each with `expect=`. If one spoils the next, use `fresh=True`.
   - `CLAIMS`: when checking a privacy statement, one entry per sentence.
4. **Cover the failures:**
   - wrong type, duplicate email, wrong password
   - broken JSON: error objects can carry the request body
   - database down, an uncaught crash
   - outside service slow, refusing or dropping the call
   - private values in a URL
   - background jobs, exports, password reset
5. **Run** `LEAK run .nobluff/leak.py`. Exit 0: nothing found. 1: found something. 2: not checked, never a pass. Close every "Not checked" line.
6. **Confirm each finding.** The code line is a guess.
7. **Fix only if asked.** To try one, copy the project to a temp folder, change it there and add `--root <copy>`.

## Fix at the source

- Log chosen fields: an id, a status, an error code.
- Add redaction in the logger as a second net.
- Keep values out of exception messages. Send callers an error id.
- Move private values out of URLs.
- Passwords: argon2, scrypt or bcrypt. Card and ID numbers: don't store them, or encrypt.
- Turn off debug pages in production.

## If real logs already hold it

Tell the user. Don't delete anything. They should:

1. Stop the leak and limit log access.
2. Change exposed passwords, keys and tokens.
3. Find the copies: backups, log services, support tickets.
4. Ask whoever handles privacy who must be told, before purging.

Report a real-looking secret by type and place, never its value.

## Ways to fool yourself

- Widening `ALLOW` to pass.
- A "database down" path that got a 400 for something else.
- Skipping production log settings.

## Report

```
LEAK   password in app.log when the mail service is down (signup.py:54)
       Fix: log the user id, not the form
CLEAN  sign up, database down
ALLOWED  email in users.email (account data)
NOT CHECKED  error tracker, admin export
```

For a privacy statement, use a table: claim, answer (`BROKEN`, `NOT BROKEN`, `NOT CHECKED`, `ASK`), evidence.

## .nobluff/

The scenario stays in `.nobluff/leak.py`, without secrets. Tell the user; committing it is their choice.

## Limits

- It sees only your paths.
- It misses images, files deleted mid-path, SMTP mail, syslog and container logs.
- Outside HTTPS calls are blocked only for clients that honour proxy settings. Give every service a fake.
