# Scenario files

`import rush` works inside the file; there is nothing to install. One file can hold many scenarios.

## Every scenario

| Piece | Meaning |
|---|---|
| `s = rush.scenario("name")` | Start one. Names must differ. |
| `@s.setup` `fn(w)` | Runs before every try. Put things on `w`. `w.dir` is an empty temporary folder. |
| `@s.rule("text")` `fn(w, results)` | Return True or False, or use `assert ..., "why"`. A rule that does neither is refused. |
| `@s.outcome` `fn(w, results)` | Return the end state as plain data. It must equal the end state of some one-at-a-time order. Leave out ids, times and random values. |

`results["alice buys"]` has `.ok`, `.value` and `.error` (text such as `"SoldOut: none left"`). Count winners with `sum(r.ok for r in results.values())`.

`times=2` makes two copies, `click #1` and `click #2`.

Before forcing overlap, the script runs every order one at a time, twice. If a rule already fails there, or an action fails in every order, it stops with exit 2: that is a plain bug or a wrong scenario, not a race. End states are compared for up to 5 Python actions; with more, only rules are checked.

An error seen only when actions overlap is reported as CHECK THIS. If it is a fine way to end, allow it: `s.action("bob buys", allow=[SoldOut])`.

## Python actions

`s.action(name, times=1, allow=())` takes `fn(w)`. Each runs in its own thread, but only one moves at a time. The script can switch before each line of project code, each sqlite3 statement and commit, file open, read and close, `threading` lock, `time.sleep`, and halfway through lines like `x.n += 1`.

- Each try is a separate process, so module globals start the same every time.
- Open a database connection inside the action, as each real request would.
- A waiting `sqlite3` call or `threading` lock gives way to the others. Its timeout runs out only when nobody else can move.
- For a call that matters but isn't project code, add points around it: `rush.watch(payments, "charge")`. Replace a real payment or mail service with a fake first, then watch the fake.
- `rush.mark("text")` adds a point inside the scenario file. Don't add it to product code.

```python
class FakePay:
    def __init__(self): self.charges = []
    def charge(self, amount): self.charges.append(amount)

@s.setup
def setup(w):
    w.pay = FakePay()
    rush.watch(w.pay, "charge")
    w.db = new_db(w.dir / "t.db")

s.action("click pay", times=2)(lambda w: checkout(w.db, w.pay, order=1))
s.rule("charged once")(lambda w, results: len(w.pay.charges) == 1)
```

A reader halfway through a write. The rule looks at what the reader got, not at the end state:

```python
s.action("move money")(lambda w: transfer(w.db, "a", "b", 10))
s.action("read total")(lambda w: total(w.db))
s.rule("the total never changes")(lambda w, results: results["read total"].value == 100)
```

Rules broken by the same schedule share one timeline. End states are not compared in a run where a rule already failed; the output says so.

Reading the timeline: rows are in the order things happened, and a dashed line is a switch. Connection setup and other plumbing is left out. "second half of" means the line was paused after it read and before it wrote.

`--replay 1,14:2` means: start with action 1, and at step 14 switch to action 2.

## HTTP requests

```python
s = rush.scenario("last ticket", url="http://127.0.0.1:8000", start="python3 app.py --port 8000")

@s.setup
def setup(w):
    assert w.post("/test/reset", json={"tickets": 1}).ok

for user in "ann", "ben":
    s.request(f"{user} books", "POST", "/book", json={"user": user}, allow=[409])

@s.rule("one ticket, one booking")
def one(w, results):
    return len(w.get("/bookings").json()) == 1
```

- `url` must be http on localhost, 127.0.0.1, ::1, `*.localhost` or `*.test`. There is no override. Setup and rules are ordinary Python, so keep them local too.
- Tokens or ids made in setup: `path`, `json`, `data`, `headers` and single header values can be functions of `w`. They run after setup, before anything is released.
  ```python
  @s.setup
  def setup(w):
      w.token = w.post("/login", json={"user": "ann"}).json()["token"]
      w.item = w.post("/items", json={"stock": 1}).json()["id"]

  s.request("buy", "POST", lambda w: f"/items/{w.item}/buy", json=lambda w: {"item": w.item},
            headers={"Authorization": lambda w: "Bearer " + w.token}, times=2, allow=[409])
  ```
- `start=` runs the app in the temporary copy and stops it afterwards. Settings may come first, as in a shell: `start="PORT=3987 node app.js"`. Without it, the app must be running already. Use the server and worker count that production uses.
- Setup must reset the data, through a test route or by writing to the app's test database. New ids each round work too.
- An app that keeps state in memory and has no reset: add `restart=True` next to `start=`. The app starts afresh before every round, which is slower. Files and databases it wrote are not reset.
- If every request fails even one at a time, look for state left over from an earlier round before you call it a bug.
- `s.request(name, method, path, json=, data=, headers=, times=, allow=)`. Give each user their own session header. Redirects aren't followed.
- Results also have `.status`, `.text` and `.json()`. A status of 400 or more is not ok.
- Each request is sent except for its last byte, then all last bytes go at once.
- Copies made with `times=` are sorted before rules run, winners first. Don't write a rule about `#1`.

### The usual Node bug

One thread doesn't help: every `await` lets another request in.

```js
if (seats < 1) return res.sendStatus(409);   // both requests pass
await charge(user);                          // the other one gets in here
seats -= 1;
```

Check and reserve with no `await` between them, and give it back on failure:

```js
if (seats < 1) return res.sendStatus(409);
seats -= 1;
try { await charge(user); } catch (e) { seats += 1; throw e; }
```

This holds for one process only. With several workers, or state that must survive a restart, reserve in the database. `n = await get(); await set(n + 1)` has the same gap: use an atomic update.

## Commands

`s.command("import", ["python3", "import.py", "data.csv"], times=2)` runs from the project copy and all copies start together. Results have `.code` and `.text`. Reset files or data in setup. The files are in the current folder.

## Options

`--quick` (at most 60 schedules, 10 rounds, 15 seconds), `--all` (keep looking after a confirmed failure), `--schedules 400`, `--rounds 50`, `--seed 1`, `--seconds 60` per scenario, `--hang 10`, `--limit 900` for the whole run, `--only NAME`, `--output` to see prints. If a run ends below its limit, the output says why.

If a run is slow and says waits were outside the script's control, the code waits on something it can't see, such as another database driver. Use the HTTP way for that.
