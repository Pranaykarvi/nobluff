# Spec reference

Unknown keys are errors, so a typo can't switch a check off.

The host must be localhost, 127.0.0.1, ::1, `*.localhost` or `*.test`.

The route scan reads Flask, FastAPI, Express, Fastify, Hono, Koa routers, Next.js route files, and plain `node:http` and Python `http.server` comparisons with the path. `ANY` means every method, or that the method wasn't clear. `(path not a plain string)` means a route is there but its path is built in code, so look it up.

## Top level

| Key | Meaning |
|---|---|
| `base` | Scheme, host and port. `{port}` picks a free port; use it in `start` and `env` too. |
| `start` | Shell command that starts the app. Leave it out if the app is already running. |
| `ready` | Path that answers below 400 once the app is up. Default: `/` answers below 500. |
| `wait` | Seconds to wait for that. Default 60. |
| `root` | Project folder, relative to where you run. Default `.` |
| `in_place` | `true` starts the app in the real folder. The default is a temporary copy with `node_modules` and `.venv` linked. Use it when a tool rejects linked folders, and expect files there to change. |
| `env` | Extra environment for `start`. Wins over `.env` in most frameworks. |
| `actors`, `setup`, `requests` | See below. |
| `skip_routes` | `{"POST /login": "public sign-in"}` |

## Actors

One actor must have no sign-in.

| Key | Meaning |
|---|---|
| `login` | A step, or a list of steps. Cookies are kept for each actor. |
| `headers` | Sent with every request after sign-in. |
| `marker` | Text (or a list) found only in this actor's data, planted or already there. Six or more characters, no quotes. Case is ignored. |
| `sees` | Actors whose data this one may see, or `"*"`. Use it for admins and teammates. |

A step has `method`, `path`, `headers`, `body` (JSON) or `form`, and `save`. Steps in `setup`, `before` and `after` also need `as`. A step must answer 2xx or 3xx.

`save` puts part of the answer in a name you can use as `{name}`: `"data.token"` (JSON path), `"header:X-Id"`, `"cookie:csrftoken"` or `"regex:name=\"csrf\" value=\"([^\"]+)\""`. `{actor}` is the current actor. `{env:NAME}` reads your environment, which keeps test passwords out of the file.

Bearer token:
```json
{"login": {"method": "POST", "path": "/token", "body": {"user": "a"}, "save": {"t": "access_token"}},
 "headers": {"Authorization": "Bearer {t}"}}
```

CSRF form:
```json
{"login": [{"path": "/login", "save": {"csrf": "cookie:csrftoken"}},
           {"method": "POST", "path": "/login", "form": {"user": "a", "password": "test", "csrfmiddlewaretoken": "{csrf}"}}]}
```

Company chosen by address: `"headers": {"Host": "acme.localhost"}`. Hosted sign-in (OAuth, Clerk, Auth0) can't be driven. Use the app's own test sign-in or a locally signed test token.

## Requests

| Key | Meaning |
|---|---|
| `owner` | Whose data this is. Leave it out for "my own list" requests. |
| `expect` | An answer for every actor. `others` fills the rest. |
| `contains` | Text an allowed answer must have, when a marker doesn't fit. One text, or one per actor: `{"alice": "Acme", "others": "Welcome"}`. |
| `values` | Exact JSON values per actor: `{"alice": {"data.total": 300}, "others": {"data.total": 0}}`. Use it for totals, counts and averages, with a different number for each actor. |
| `may_show` | Actors whose markers are fine here, such as a public profile. |
| `read_only` | `true` for a POST that only reads, such as search. |
| `verify` | Needed for writes. A GET that shows the data, read as the owner or `as` someone. `ignore` lists field names that change by themselves. |
| `before`, `after` | Steps around every single actor's try. |
| `reset` | `"restart"` or a shell command, run before every actor's try. See below. |
| `nobody` | `true` when no actor may do it. A wrong path would pass too, so check the path by hand. |

What each answer means:

- `allow`: a 2xx with the owner's marker, `contains` or `values`. With no owner, a marker this actor may see. A write must show up in `verify`; a 3xx is fine there.
- `deny`: 401, 403 or 404, with no one else's marker in it. A write must leave `verify` unchanged.
- GraphQL errors sent with status 200 count as mismatches for `deny`. For reads, use `not-listed`.
- `not-listed`: a 2xx without the owner's marker.
- `only-own`: a 2xx with nobody else's marker. It doesn't need the actor's own marker, so use `allow` when they should see rows of their own.

`CHECK THESE NUMBERS` lists answers that passed but hold numbers no marker or `values` covers. It doesn't change the exit code.

Denied actors go first and the owner goes last. If the app refuses properly, nothing is used up before the owner's turn. Each signed-in actor needs one `allow` that works on a request anonymous is denied. Without it their denials may only mean a broken sign-in, and the run exits 2.

## Things that work once

Vouchers, invites, reset links, payments, votes and deletes. If a denied actor gets through, the item is gone and the owner's turn fails too. The report calls that a possible knock-on effect. To avoid it, start each actor fresh:

- `before`, when the app can make a new one. This is the fastest:
  ```json
  {"method": "POST", "path": "/vouchers/{v}/redeem", "owner": "alice", "verify": {"path": "/vouchers/{v}"},
   "before": {"as": "alice", "method": "POST", "path": "/vouchers", "body": {"value": 5}, "save": {"v": "id"}},
   "expect": {"alice": "allow", "others": "deny"}}
  ```
- `"reset": "restart"`, when data lives in memory or in a file inside the project. The app starts again from a new copy (with `in_place`, from the same folder). In a Python spec, define `reset()` and it is called instead.
- `"reset": "npm run db:seed"`, or any command that puts the test data back. It runs in the copy, with `env`.

After a reset, sign-in and `setup` run again. It also runs once after the row, so later requests start clean.

## Role change

```json
{"name": "reports after demotion", "path": "/reports", "contains": "Quarterly",
 "before": [
   {"as": "boss", "method": "PUT", "path": "/users/1/role", "body": {"role": "admin"}},
   {"as": "amy", "method": "POST", "path": "/login", "body": {"user": "amy", "password": "test"}},
   {"as": "boss", "method": "PUT", "path": "/users/1/role", "body": {"role": "member"}}],
 "expect": {"boss": "allow", "others": "deny"}}
```

## Data that already exists

No `setup` is needed. Put real ids in the paths and copy markers from the seed file or database:

```json
{"actors": {"anonymous": {}, "alice": {"headers": {"X-User": "1"}, "marker": "Acme renewal 2025"},
            "bob": {"headers": {"X-User": "2"}, "marker": "ops@globex.test"}},
 "requests": [{"path": "/deals/1", "owner": "alice", "expect": {"alice": "allow", "others": "deny"}}]}
```

A copied project includes a database file inside it. Any other database is shared, so use a test one.

## In process

Name the spec `.py`, define `SPEC` without `base` or `start`, and add `request`. It runs on a copy of the project. Set the test database first.

```python
import os
os.environ["DATABASE_URL"] = "sqlite:///test.db"
from shop import create_app
app = create_app()

def request(method, path, headers, body):     # returns status, headers, body
    r = app.test_client(use_cookies=False).open(path, method=method, headers=headers, data=body)
    return r.status_code, list(r.headers), r.data

SPEC = {"actors": {...}, "requests": [...]}
```

FastAPI: make a new client for each call, or actors will share cookies.
```python
def request(method, path, headers, body):
    r = TestClient(app).request(method, path, headers=headers, content=body, follow_redirects=False)
    return r.status_code, r.headers.multi_items(), r.content
```

## What the temporary copies leave out

The script says in one line each what it left out. Options:

| Left out | Why | To change it |
|---|---|---|
| Links that point outside the project | Code in the copy could write to your real files through them | Put the needed files inside the project |
| `.env`, `.env.*` and `.envrc`, except `.example`, `.sample` and `.template` | They hold real passwords and addresses | `--with-env-file` |
| Shell variables that look like logins or live services (names with KEY, TOKEN, SECRET, PASSWORD; `DATABASE_URL`, `PG*`, `REDIS_*`; addresses holding a password) | The code under test should not reach live systems by accident | `--env NAME=VALUE` for a test value, `--keep-env NAME` to pass yours on |
| Shell variables that name a real data file outside the project | The code would write to the real file | `--env NAME=VALUE` with a test file |
| Pipes, sockets, devices | Reading one can hang | |

Other variables that hold the project's path are pointed at the copy.

**"NAME is used by this project and was left out".** Pass a test value with `--env NAME=test`. If the output of a run names a variable that was left out, the result is exit 2, could not check, whatever else happened.

Prefer `env` in the spec, or `--env`, with a made-up or test value. Ask the user before `--with-env-file` or `--keep-env`.

**Size.** The script stops with exit 2 when the copies need over 2 GB or half the free disk, and names the biggest part. Pass `--leave-out PATH` to skip a folder, or `--big` to go ahead.

**Dependency folders are the real ones.** `node_modules` and virtual environments are linked, not copied. Never run an install in the copy, such as `npm install` or `pip install`: it would change the real folder.

**Not a sandbox.** Code in the copy can still use the network, services on this machine and files named by full path. Ask before running anything that could change a shared database.

With `in_place` there is no copy: the app reads your `.env` and may change your files. `{env:NAME}` in a spec still reads your own shell.
