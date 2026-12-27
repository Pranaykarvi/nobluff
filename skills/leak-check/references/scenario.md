# Writing a leak-check scenario

`leak.py template` prints a full example. A scenario is a Python file with `APP`, `CONTROL_IN`, `ALLOW` and `scenario(t)`. It may also have `TRACK`, `CLAIMS`, `VALUES` and `setup(t)`.

## APP

| Key | Meaning |
|---|---|
| `start` | Command that starts the app. Leave it out for a command-line tool. Use the project's own interpreter, such as `.venv/bin/python app.py` |
| `env` | Settings for the app. Made-up values only |
| `wait` | Seconds to wait for the port. Default 20 |
| `watch` | Extra folders the app writes to, such as `["~/.myapp"]`. Only files changed during the run are searched |
| `fresh` | `True` gives every path a fresh start. See below |
| `not_called` | Names in `env` that hold an outside address the app never connects to, such as a public URL |
| `ignore_hosts` | `{"host": "reason"}` for blocked HTTPS calls that don't matter |

Filled in for you, in `start`, `env` and commands: `{port}`, `{closed_port}` (nothing listens there), `{dir}` (the copy), `{fake:NAME}` (address of a local fake), `{value:NAME}` (a fake value, such as the app's own API key).

The app must read its database and service addresses from its settings. Addresses written in the code are not redirected, so read the code for them first. Use a throwaway database.

## Values

`t.name`, `t.email`, `t.phone`, `t.address`, `t.card`, `t.password`, `t.token`, `t.id_number`, and `t.control`.

They are made to belong to nobody, so strict checks may refuse them: the card fails its checksum. If a success path needs a valid one, use a published test number:

```python
VALUES = {"card": "4242424242424242", "diagnosis": "zqfictitis-8841"}   # new names work too: t.diagnosis
```

The email holds a dot, a `+` and a `-`, so a mask written as `\w+@` or `[\w.]+@` shows up. Pieces that two values share, such as a mail domain, are ignored.

## Secrets the app makes

Session tokens, reset links and one-time codes are new each time, so tell the search about them when a path gets one:

```python
TRACK = ["session", "reset"]
...
    r = t.request("POST", "/login", json=user, expect=200)
    t.track("session", r.json()["token"])                 # or t.cookies["sid"]
    t.track("reset", re.search(r"http\S+", t.fakes["mail"].calls[-1]["body"].decode()).group())
```

From then on it is searched for in everything collected, including this path's logs, files and tables. Answers received earlier in the path are not searched again. A link is reduced to its longest part. The names work in `ALLOW` and `CLAIMS`. A name in `TRACK` that is never tracked counts as a gap.

## Control

`t.control` is harmless. Send it in a field the app logs or stores, such as an order note or a request id. `CONTROL_IN` lists every place it must turn up.

A good fix often removes that field from the log. Then the control is missing and the run can't pass. Don't put the field back. Name a fixed line instead, one the app itself writes on that path:

```python
CONTROL_IN = [{"place": "file:app.log", "path": "mail service hangs", "line": "welcome mail failed"}, "db:orders.note"]
```

The line must turn up in what the app wrote during that path, so it proves this log was written and searched. Pick a line from the failing path, not a start-up message.

## Places

| Place | Where |
|---|---|
| `stdout:app`, `stderr:app` | the running app |
| `stdout:NAME`, `stderr:NAME` | a command from `t.run` |
| `response:GET /me 200` | method, path without the query, status. With `name="profile"`: `response:GET profile 200` |
| `outgoing:mail POST /send` | a call to a fake |
| `db:users.email` | table and column. SQLite files are found by themselves |
| `file:logs/app.log`, `temp:...`, `cache:...`, `watch:...` | files made or changed. `file:NAME (name)` is the file name itself |

`*` matches anything. A pattern that matches every place is refused. `ALLOW` entries take `values`, `place`, `why`, and `path` to limit them to one path.

## Claims

To check a privacy statement, write one entry per sentence:

```python
CLAIMS = [
    {"claim": "Phone numbers go to the SMS provider and nowhere else", "values": "phone",
     "never_in": ["outgoing:*", "file:*", "stderr:*"], "except": "outgoing:sms*"},
    {"claim": "We delete accounts after 30 days", "ask": "needs the clean-up job and a person"},
]
```

Each gets `BROKEN`, `NOT BROKEN` (in the paths tried), `NOT CHECKED` (a value never sent, or nothing searched there) or `ASK`. `ALLOW` does not hide a broken claim.

## Calls

```python
with t.path("name", env={...}, fresh=True):    # env restarts the app for this path only
    r = t.request("POST", "/x", json=, form=, body=, headers=, expect=, name=, timeout=20)
    r = t.run(["node", "cli.js"], input=, env=, expect=, name=, look_as=, timeout=60)
    t.look("db:users", rows_or_text)   # search something you fetched yourself
    t.fakes["mail"].answer(500, {"error": "x"})   # or .hang(), .drop(). Reset after each path
    t.kill(); t.restart(env={...})
```

`expect` is a status, a list, `"ok"`, `"error"` or `"no answer"` (the connection died). For commands it is an exit code, `"ok"` or `"error"`. Every path needs at least one, and at least one path must end in an expected error.

Cookies are kept between requests. `t.cookies.clear()` signs out. The app is started again if it died in an earlier path.

**Fresh start.** Paths share one app and one database, so a locked table or a used-up email can spoil later paths. `fresh=True` puts back the project files, SQLite databases, temp folders and cookies, and restarts the app. A database server is not reset. If paths need an account first, write `def setup(t)`. It runs before the first path and after each fresh start, and its steps don't count towards the path.

When a request gets no answer, the report shows the app's last line on stderr.

For background work, sleep inside the path until it is done.

**Postgres, MySQL and others:** use a local throwaway database and look at its contents yourself:

```python
t.run("psql -h 127.0.0.1 -d shop_test -c 'COPY users TO STDOUT CSV'", look_as="db:users", expect="ok")
```

**Built files:** `t.run("npm run build", env={"SERVER_KEY": t.token}, expect="ok")`. The key then turns up in `file:dist/...` if the build puts it in browser code or source maps.

## What the search finds

The value readable (also when JSON-escaped), in another case, with other punctuation, URL-encoded, HTML-escaped, base64, hex, up to three of these on top of each other, inside gzip, zip and xlsx. Also pieces of 7 to 12 characters or more, masks that show more than usual (card: first 6 and last 4), and plain unsalted hashes of values that can be guessed. A plain hash of a random token is fine and not reported.

## What the temporary copy leaves out

Nothing is left behind after a run, apart from the scenario, unless you pass `--keep`.

The script names each thing it leaves out. `.env` and `.env.*` files (not `.example`, `.sample`, `.template`), links that point outside the project, pipes and sockets are not copied. Shell variables that look like logins or live services, or name real data files, are not passed on. Put made-up values in `APP["env"]`, or pass `--env NAME=VALUE`. If the app's output names one that was left out, that is a gap. `--with-env-file` and `--keep-env NAME` pass real ones; ask the user first.

`node_modules` and virtual environments are linked, not copied. Never run an install in the copy: it would change the real folder. A project over 2 GB, or over half the free disk, stops with exit 2; `--leave-out PATH` skips a folder, `--big` goes ahead.
