import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import textwrap
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PACK = HERE.parent / "skills" / "rush-test"
SKILL = PACK if (PACK / "scripts").exists() else HERE.parent
SCRIPT = SKILL / "scripts" / "rush.py"

SHOP = '''
import fcntl, json, os, sqlite3, threading, time
def new(path):
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE items(stock); INSERT INTO items VALUES (1); CREATE TABLE orders(who); CREATE TABLE users(email UNIQUE)")
    c.close()
    return str(path)
def count(path, table="orders"):
    c = sqlite3.connect(path)
    n = c.execute("SELECT count(*) FROM " + table).fetchone()[0]
    c.close()
    return n
def buy(path, who):
    c = sqlite3.connect(path)
    if c.execute("SELECT stock FROM items").fetchone()[0] < 1:
        return False
    c.execute("UPDATE items SET stock = stock - 1")
    c.execute("INSERT INTO orders VALUES (?)", (who,))
    c.commit()
    return True
def buy_safe(path, who):
    c = sqlite3.connect(path)
    with c:
        if not c.execute("UPDATE items SET stock = stock - 1 WHERE stock > 0").rowcount:
            return False
        c.execute("INSERT INTO orders VALUES (?)", (who,))
    return True
def buy_locked(path, who):
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("BEGIN IMMEDIATE")
    ok = c.execute("SELECT stock FROM items").fetchone()[0] > 0
    if ok:
        c.execute("UPDATE items SET stock = stock - 1")
        c.execute("INSERT INTO orders VALUES (?)", (who,))
    c.execute("COMMIT")
    return ok
def signup(path, email, handle):
    c = sqlite3.connect(path)
    if handle:
        try:
            with c: c.execute("INSERT INTO users VALUES (?)", (email,))
            return "ok"
        except sqlite3.IntegrityError:
            return "taken"
    if c.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        return "taken"
    with c: c.execute("INSERT INTO users VALUES (?)", (email,))
    return "ok"
class Counter:
    def __init__(self): self.n, self.lock = 0, threading.Lock()
    def one_line(self): self.n += 1
    def two_lines(self):
        n = self.n
        self.n = n + 1
    def safe(self):
        with self.lock: self.two_lines()
class Account:
    def __init__(self): self.a, self.b, self.lock = 100, 0, threading.Lock()
    def move(self):
        self.a -= 10
        self.b += 10
    def move_safe(self):
        with self.lock: self.move()
    def total(self):
        with self.lock: return self.a + self.b
A = threading.Lock()
B = threading.Lock()
def ab():
    with A:
        with B: return 1
def ba():
    with B:
        with A: return 2
TOTAL = 0
def add_global():
    global TOTAL
    old = TOTAL
    TOTAL = old + 1
def bump_file(p):
    n = json.loads(open(p).read())
    with open(p, "w") as f: f.write(json.dumps(n + 1))
def bump_flock(p):
    with open(p + ".lock", "w") as l:
        fcntl.flock(l, fcntl.LOCK_EX)
        bump_file(p)
def save_by_rename(p):
    with open(p + ".tmp", "w") as f: f.write("5")
    os.replace(p + ".tmp", p)
def read(p): return json.loads(open(p).read())
flag, ready = [], threading.Condition()
def wait_flag():
    while not flag: time.sleep(.01)
def set_flag(): flag.append(1)
def take():
    with ready:
        while not flag: ready.wait(5)
        return flag.pop()
def give():
    with ready:
        flag.append(1)
        ready.notify()
def pay(gate, done):
    if not done:
        gate.charge(5)
        done.append(1)
def stuck():
    while True: time.sleep(.05)
def die(): os._exit(0)
'''

HEAD = '''
import rush, shop
def make(name, fns, rule=None, setup=None, outcome=None, **k):
    s = rush.scenario(name)
    if setup: s.setup(setup)
    for i, f in enumerate(fns): s.action("p%d" % (i + 1), **k)(f)
    if rule: s.rule("must hold")(rule)
    if outcome: s.outcome(outcome)
    return s
def db(w): w.db = shop.new(w.dir / "s.db")
def num(w):
    w.p = str(w.dir / "n")
    open(w.p, "w").write("0")
def cnt(w): w.c = shop.Counter()
fine = lambda w, r: all(x.ok for x in r.values())
'''

APP = '''
import json, sqlite3, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, code, d):
        b = json.dumps(d).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        c = sqlite3.connect("app.db", timeout=60)
        try:
            if self.path == "/reset":
                c.executescript("DROP TABLE IF EXISTS items; CREATE TABLE items(stock, sold); INSERT INTO items VALUES (1, 0)")
                return self.reply(200, {})
            if self.path == "/sold":
                return self.reply(200, c.execute("SELECT sold FROM items").fetchone()[0])
            if self.path == "/buy":
                left = c.execute("SELECT stock FROM items").fetchone()[0]
                time.sleep(.05)
                n = left > 0 and c.execute("UPDATE items SET stock = stock - 1, sold = sold + 1").rowcount
            else:
                n = c.execute("UPDATE items SET stock = stock - 1, sold = sold + 1 WHERE stock > 0").rowcount
            c.commit()
            self.reply(200 if n else 409, {})
        finally:
            c.close()
import socket; socket.getfqdn = lambda name="": name  # HTTPServer looks its name up, which can take half a minute on a Mac
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
'''


MEM = '''
import json, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
items, lock = [1], threading.Lock()
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        with lock:
            code, d = 200, {}
            if self.path == "/new":
                items.append(1)
                d = {"id": len(items) - 1, "token": "t%d" % (len(items) - 1)}
            else:
                what, i = self.path.strip("/").split("/")
                if self.headers.get("X-Token") != "t" + i: code = 401
                elif what == "buy":
                    if items[int(i)] < 1: code = 409
                    else: items[int(i)] -= 1
        b = json.dumps(d).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
import socket; socket.getfqdn = lambda name="": name  # HTTPServer looks its name up, which can take half a minute on a Mac
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        (self.dir / ".nobluff").mkdir()
        (self.dir / "shop.py").write_text(SHOP)

    def go(self, spec, *args, code=None, head=HEAD):
        (self.dir / ".nobluff" / "rush.py").write_text(head + textwrap.dedent(spec))
        r = subprocess.run([sys.executable, str(SCRIPT), ".nobluff/rush.py", "--schedules", "18", *args], cwd=str(self.dir),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        if code is not None:
            self.assertEqual(r.returncode, code, r.stdout)
        return r.stdout

    def part(self, out, name):
        m = re.search(r"(?ms)^%s$(.*?)(?=^\w|\Z)" % re.escape(name), out)
        self.assertTrue(m, out)
        return m.group(1)


class Finds(Base):
    def test_last_item_timeline_and_replay(self):
        out = self.go('make("last item", [lambda w: shop.buy(w.db, "a"), lambda w: shop.buy(w.db, "b")], lambda w, r: shop.count(w.db) == 1, db)', code=1)
        self.assertIn("RACE  rule broken: must hold", out)
        self.assertIn("this one has 1 forced switch\n", out)
        self.assertRegex(out, r"p1  shop\.py:\d+ +SELECT stock FROM items")
        self.assertRegex(out, r"p2  shop\.py:\d+ +COMMIT")
        self.assertRegex(out, r"tried \d+ schedules: 2 with no forced switch, \d+ with one, \d+ with two, \d+ random \(seed 1\)")
        plan = re.search(r"--replay (\S+)", out).group(1)
        again = self.go('make("last item", [lambda w: shop.buy(w.db, "a"), lambda w: shop.buy(w.db, "b")], lambda w, r: shop.count(w.db) == 1, db)',
                        "--only", "last item", "--replay", plan, code=1)
        rows = lambda t: re.findall(r"(?m)^ +p[12]  .*$", t)
        self.assertEqual(rows(out), rows(again))
        self.assertTrue(rows(out))

    def test_same_seed_same_answer(self):
        spec = 'make("c", [lambda w: w.c.two_lines()] * 2, lambda w, r: w.c.n == 2, cnt)'
        self.assertEqual(self.go(spec, "--seed", "5", code=1), self.go(spec, "--seed", "5", code=1))

    def test_lost_updates_files_globals_payments(self):
        out = self.go('''
        make("two lines", [lambda w: w.c.two_lines()], lambda w, r: w.c.n == 2, cnt, times=2)
        make("one line", [lambda w: w.c.one_line()], lambda w, r: w.c.n == 2, cnt, times=2)
        make("global", [lambda w: shop.add_global()] * 2, lambda w, r: shop.TOTAL == 2)
        make("file", [lambda w: shop.bump_file(w.p)] * 2, None, num, lambda w, r: open(w.p).read())
        class Gate:
            def __init__(self): self.n = 0
            def charge(self, x): self.n += 1
        def pay(w):
            w.gate, w.done = Gate(), []
            rush.watch(w.gate, "charge")
        make("pay", [lambda w: shop.pay(w.gate, w.done)], lambda w, r: w.gate.n == 1, pay, times=2)
        ''', code=1)
        self.assertIn("RACE", self.part(out, "two lines"))
        self.assertRegex(self.part(out, "two lines"), r"p1 #2")
        if (3, 10) <= sys.version_info and getattr(sys, "_is_gil_enabled", lambda: True)():
            self.assertIn("CHECK THIS  rule broken", self.part(out, "one line"))
        self.assertIn("second half of: ", self.part(out, "one line"))
        self.assertIn("RACE", self.part(out, "global"))
        self.assertIn("can't happen one at a time", self.part(out, "file"))
        self.assertIn('allowed: "2"', self.part(out, "file"))
        self.assertIn("call charge()", self.part(out, "pay"))

    def test_deadlock_names_both_waits(self):
        out = self.go('make("locks", [lambda w: shop.ab(), lambda w: shop.ba()], fine)', code=1)
        self.assertRegex(out, r"DEADLOCK  nobody can go on: p\d waits for lock from shop\.py:\d+ at shop\.py:\d+; p\d waits for")

    def test_error_only_when_overlapping_is_check_this(self):
        spec = '''
        import sqlite3
        make("signup", [lambda w: shop.signup(w.db, "a@x", False)] * 2, lambda w, r: shop.count(w.db, "users") == 1, db%s)
        '''
        out = self.go(spec % "", code=1)
        self.assertRegex(out, r"CHECK THIS  only when they overlap, p\d ends with IntegrityError")
        self.assertNotIn("RACE", out)
        self.go(spec % ", allow=[sqlite3.IntegrityError]", code=0)


    def test_one_timeline_for_rules_broken_together(self):
        out = self.go('''
        s = make("both", [lambda w: shop.buy(w.db, "a"), lambda w: shop.buy(w.db, "b")], lambda w, r: shop.count(w.db) == 1, db, lambda w, r: shop.count(w.db))
        s.rule("raises")(lambda w, r: {1: True}[shop.count(w.db)])
        ''', "--schedules", "400", code=1)
        self.assertEqual(out.count("replay: "), 1, out)
        self.assertRegex(out, r"RACE  rule broken: must hold\n    in \d+ of")
        self.assertIn("CHECK THIS  rule broken: raises", out)
        self.assertIn("Both of these happen", out)
        self.assertIn("end states were not compared in runs where a rule had already failed", out)
        tried = int(re.search(r"stopped at (\d+) of 400 schedules: a failure was confirmed", out).group(1))
        self.assertLess(tried, 100)
        steps = re.findall(r"(?m)^ +p[12]  .*$", out)
        self.assertFalse([x for x in steps if "connect(" in x or "c.execute" in x or "c.commit" in x], out)
        self.assertEqual(sum("INSERT" in x for x in steps), 2)

    def test_reader_halfway_through_a_write(self):
        spec = '''
        def setup(w): w.a = shop.Account()
        make("reader", [lambda w: w.a.%s(), lambda w: w.a.total()], lambda w, r: r["p2"].value == 100, setup)
        '''
        self.assertIn("done: returned 90", self.go(spec % "move", code=1))
        self.go(spec % "move_safe", code=0)

    def test_all_keeps_looking_and_quick_says_so(self):
        spec = 'make("last", [lambda w: shop.buy(w.db, "a"), lambda w: shop.buy(w.db, "b")], lambda w, r: shop.count(w.db) == 1, db)'
        self.assertIn("tried 45 schedules", self.go(spec, "--all", "--schedules", "45", code=1))
        out = self.go('make("c", [lambda w: w.c.safe()] * 2, lambda w, r: w.c.n == 2, cnt)', "--quick", "--schedules", "400", code=0)
        self.assertIn("tried 60 schedules", out)
        self.assertIn("quick look", out)


class HoldsQuietly(Base):
    def test_correct_code_is_not_accused(self):
        out = self.go('''
        one = lambda w, r: shop.count(w.db) == 1
        end = lambda w, r: [shop.count(w.db), [x.value for x in r.values()]]
        make("conditional update", [lambda w: shop.buy_safe(w.db, "a"), lambda w: shop.buy_safe(w.db, "b")], one, db, end)
        make("begin immediate", [lambda w: shop.buy_locked(w.db, "a"), lambda w: shop.buy_locked(w.db, "b")], one, db, end)
        make("unique", [lambda w: shop.signup(w.db, "a@x", True)] * 3, lambda w, r: sorted(x.value for x in r.values()) == ["ok", "taken", "taken"], db)
        make("lock", [lambda w: w.c.safe()] * 2, lambda w, r: w.c.n == 2, cnt)
        make("flock", [lambda w: shop.bump_flock(w.p)] * 2, lambda w, r: open(w.p).read() == "2", num)
        make("rename", [lambda w: shop.save_by_rename(w.p), lambda w: shop.read(w.p)], lambda w, r: r["p2"].value in (0, 5), num)
        ''', code=0)
        self.assertEqual(out.count("isn't proof"), 6, out)
        self.assertIn("6 scenarios: 0 with a problem, 0 could not be checked, 6 held", out)

    def test_sqlite_connect_gives_no_warnings(self):
        out = self.go('''
        import sqlite3, warnings
        def setup(w):
            db(w)
            warnings.simplefilter("error")
            class Mine(sqlite3.Connection): pass
            c = sqlite3.connect(w.db, timeout=3, isolation_level=None, factory=Mine)
            assert isinstance(c, Mine) and c._patience == 3 and c.isolation_level is None
            c.close()
        make("w", [lambda w: shop.buy_safe(w.db, "a")] * 2, lambda w, r: shop.count(w.db) == 1, setup)
        ''', "--output", code=0)
        self.assertNotIn("Warning", out)

    def test_waiting_for_each_other_is_not_a_deadlock(self):
        out = self.go('''
        make("sleep loop", [lambda w: shop.wait_flag(), lambda w: shop.set_flag()], fine)
        make("condition", [lambda w: shop.take(), lambda w: shop.give()], fine)
        ''', "--hang", "1", code=0)
        self.assertRegex(out, r"stopped at \d+ of \d+ schedules: hardly any new schedules left")
        self.assertIn("1 more can't finish, because one action waits for another", out)

    def test_project_is_untouched(self):
        (self.dir / "shop.py").write_text(SHOP + 'def make_file(): open("made.txt", "w").write("x")\n')
        self.go('make("x", [lambda w: shop.make_file()] * 2, fine)', code=0)
        self.assertEqual([p.name for p in (self.dir / ".nobluff").iterdir()], ["rush.py"])
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), [".nobluff", "shop.py"])


class Refuses(Base):
    def refuse(self, spec, text, *args):
        out = self.go(spec, *args, code=2)
        self.assertIn("COULD NOT CHECK", out)
        self.assertIn(text, out)

    def test_bad_scenarios(self):
        self.refuse("x = 1", "defines no scenario")
        self.refuse("raise ValueError('boom')", "boom")
        self.refuse('make("a", [lambda w: 1], fine)', "two or more actions")
        self.refuse('make("a", [lambda w: 1] * 2)', "no rules")
        self.refuse("async def f(w): pass\nmake('a', [f, f], fine)", "async")
        self.refuse('make("a", [lambda w: 1] * 2, fine)', "no switch points")

    def test_scenarios_that_prove_nothing(self):
        out = self.go('''
        def forgot(w, r): w.c.n == 2
        make("no return", [lambda w: w.c.safe()] * 2, forgot, cnt)
        make("plain bug", [lambda w: w.c.safe()] * 2, lambda w, r: w.c.n == 3, cnt)
        make("always fails", [lambda w: w.c.nope()] * 2, lambda w, r: True, cnt)
        import os
        make("random end", [lambda w: w.c.safe()] * 2, None, cnt, lambda w, r: os.urandom(8).hex())
        make("dies", [lambda w: shop.die()] * 2, fine)
        make("never ends", [lambda w: shop.stuck()] * 2, fine)
        ''', "--hang", "1", code=2)
        for name, text in (("no return", "can never fail"), ("plain bug", "NOT A RACE"), ("always fails", "tests nothing"),
                           ("random end", "changes between two identical runs"), ("dies", "killed its own process"),
                           ("never ends", "no one-at-a-time order finishes")):
            self.assertIn(text, self.part(out, name))

    def test_settings_before_a_command(self):
        (self.dir / "app.py").write_text(APP.replace("int(sys.argv[1])", "int(os.environ['PORT'])") if "import os" in APP or ", os" in APP else "import os\n" + APP.replace("int(sys.argv[1])", "int(os.environ['PORT'])"))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.go(f'''
        import sys
        s = rush.scenario("app", url="http://127.0.0.1:{port}", start="PORT={port} MODE='a b' " + sys.executable + " app.py")
        s.setup(lambda w: w.post("/reset"))
        s.request("click", "POST", "/buy-safe", times=2, allow=[409])
        s.rule("sold once")(lambda w, r: w.post("/sold").json() == 1)
        s = rush.scenario("command")
        for n in "ab": s.command(n, "MODE='a b' sh -c 'test ${{#MODE}} = 3'")
        s.rule("ok")(lambda w, r: all(x.ok for x in r.values()))
        ''', "--rounds", "2", code=0)

    def test_nothing_of_the_project_ran(self):
        out = self.go('make("empty", [lambda w: None] * 2, fine)\nmake("own file", [lambda w: open("made.txt", "w").write("x")] * 2, fine)\ndef boom(w): 1 / 0\ns = rush.scenario("setup dies")\ns.setup(boom)\ns.action("a")(lambda w: 1)\ns.action("b")(lambda w: 1)\ns.rule("ok")(fine)\n'
                      's = rush.scenario("all refused")\nfor n in "ab": s.command(n, ["false"], allow=[1])\ns.rule("ok")(lambda w, r: True)', code=2)
        self.assertIn("found no switch points", self.part(out, "empty"))
        self.assertIn("nothing of the project was tested", self.part(out, "own file"))
        self.assertIn("ZeroDivisionError", self.part(out, "setup dies"))
        self.assertIn("no action succeeds", self.part(out, "all refused"))
        self.assertIn("4 could not be checked", out)

    def test_only_local_hosts(self):
        urls = ["http://example.com", "http://localhost.evil.com", "http://localhost@example.com", "http://10.0.0.1", "https://localhost",
                "http://127.0.0.1:99999", "http://0.0.0.0:80"]
        out = self.go(f"""
        let_in = []
        for url in {urls}:
            try: rush.scenario(url, url=url)
            except rush.Bad: continue
            let_in.append(url)
        raise ValueError("let in: %s" % let_in)
        """, code=2)
        self.assertIn("let in: []", out)
        self.refuse('rush.scenario("a", url="http://127.0.0.1:1", restart=True)', "needs start=")
        self.refuse('rush.scenario("a", url="http://localhost:1").request("x", "GET", "http://example.com/")', "bad request")

    def test_missing_file_and_bad_replay(self):
        r = subprocess.run([sys.executable, str(SCRIPT), "nope.py"], cwd=str(self.dir), stdout=subprocess.PIPE)
        self.assertEqual(r.returncode, 2)
        spec = 'make("a", [lambda w: w.c.safe()] * 2, fine, cnt)'
        self.refuse(spec, "bad schedule", "--only", "a", "--replay", "1,x")
        self.refuse(spec, "no scenario called", "--only", "b")


class Live(Base):
    def test_http_app(self):
        (self.dir / "app.py").write_text(APP)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        out = self.go(f'''
        import sys
        for path in "/buy", "/buy-safe", "/gone":
            s = rush.scenario(path[1:], url="http://127.0.0.1:{port}", start=sys.executable + " app.py {port}")
            s.setup(lambda w: w.post("/reset"))
            s.request("click", "POST", path, json={{"a": 1}}, times=5, allow=[409])
            s.rule("sold once")(lambda w, r: w.post("/sold").json() == 1 and sum(x.ok for x in r.values()) == 1)
            s.outcome(lambda w, r: [x.status for x in r.values()])
        ''', "--rounds", "8", code=1)
        self.assertIn("RACE  rule broken: sold once", self.part(out, "buy"))
        self.assertIn("rounds: a failure came up in three rounds", self.part(out, "buy"))
        self.assertRegex(self.part(out, "buy"), r"ms  click #\d  HTTP 200")
        self.assertIn("HELD in 8 rounds. No failure found isn't proof", self.part(out, "buy-safe"))
        with socket.socket() as s:
            self.assertNotEqual(s.connect_ex(("127.0.0.1", port)), 0, "the app was left running")
        self.assertFalse((self.dir / "app.db").exists())

    def app(self, code):
        (self.dir / "mem.py").write_text(code)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        return f'url="http://127.0.0.1:{port}", start=sys.executable + " mem.py {port}"'

    def test_requests_built_from_setup(self):
        where = self.app(MEM)
        out = self.go(f'''
        import sys
        s = rush.scenario("tokens", {where})
        @s.setup
        def setup(w):
            d = w.post("/new").json()
            w.id, w.token = d["id"], d["token"]
        s.request("buy", "POST", lambda w: "/buy/%d" % w.id, json=lambda w: {{"id": w.id}}, headers={{"X-Token": lambda w: w.token}}, times=2, allow=[409])
        s.request("look", "POST", lambda w: "/look/%d" % w.id, data=lambda w: "x", headers=lambda w: {{"X-Token": w.token}})
        s.rule("one winner")(lambda w, r: r["buy #1"].ok and not r["buy #2"].ok and r["look"].ok)
        s = rush.scenario("typo", {where})
        s.request("a", "POST", lambda w: w.nope, times=2)
        s.rule("r")(fine)
        s = rush.scenario("bad path", {where})
        s.request("a", "POST", lambda w: "http://example.com/", times=2)
        s.rule("r")(fine)
        ''', "--rounds", "4", code=2)
        self.assertIn("HELD in 4 rounds", self.part(out, "tokens"))
        self.assertIn("could not build the request 'a'", self.part(out, "typo"))
        self.assertIn("bad request", self.part(out, "bad path"))

    def test_leftover_state_and_restart(self):
        where = self.app(MEM)
        spec = f'''
        import sys
        for name, k in ("stale", {{}}), ("fresh", {{"restart": True}}):
            s = rush.scenario(name, {where}, **k)
            s.request("buy", "POST", "/buy/0", headers={{"X-Token": "t0"}}, times=2, allow=[409])
            s.rule("one winner")(lambda w, r: sum(x.ok for x in r.values()) == 1)
        s = rush.scenario("nobody wins", {where})
        s.setup(lambda w: w.post("/buy/0", headers={{"X-Token": "t0"}}))
        s.request("buy", "POST", "/buy/0", headers={{"X-Token": "t0"}}, times=2, allow=[409])
        s.rule("at most one")(lambda w, r: sum(x.ok for x in r.values()) <= 1)
        s = rush.scenario("refused", {where})
        s.request("buy", "POST", "/buy/0", times=2)
        s.rule("at most one")(lambda w, r: sum(x.ok for x in r.values()) <= 1)
        '''
        out = self.go(spec, "--rounds", "3", code=2)
        stale = self.part(out, "stale")
        self.assertIn("though the same order held a moment ago", stale)
        self.assertLess(stale.index("state left over from an earlier round"), stale.index("plain bug"))
        self.assertIn("restart=True", stale)
        self.assertIn("HELD in 3 rounds", self.part(out, "fresh"))
        self.assertIn("no action succeeds in any order", self.part(out, "nobody wins"))
        self.assertIn("state left over", self.part(out, "refused"))

    def test_app_not_running(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        out = self.go(f's = rush.scenario("a", url="http://127.0.0.1:{port}")\ns.request("x", "GET", "/", times=2)\ns.rule("r")(fine)', code=2)
        self.assertIn("nothing answers", out)

    def test_commands(self):
        (self.dir / "bump.py").write_text("import time\nn = int(open('n.txt').read())\ntime.sleep(.5)\nopen('n.txt', 'w').write(str(n + 1))\n")
        out = self.go('''
        import sys
        for name, argv in ("bump", [sys.executable, "bump.py"]), ("missing", ["no-such-program-x"]):
            s = rush.scenario(name)
            s.setup(lambda w: open("n.txt", "w").write("0"))
            s.command("job", argv, times=2)
            s.rule("both count")(lambda w, r: open("n.txt").read() == "2")
        ''', "--rounds", "2", code=1)
        self.assertIn("RACE  rule broken: both count", self.part(out, "bump"))
        self.assertIn("cannot run", self.part(out, "missing"))


PROBE = '\nimport json, os\ndef probe(out):\n    seen = {"env": os.path.exists(".env"), "example": os.path.exists(".env.example"), "vars": sorted(k for k in os.environ if k.startswith(("STRIPE", "DB_", "MY_", "PLAIN")))}\n    for name in ("data/keep.txt", "data/new.txt", "one.txt", "via.txt", "inner/in.txt"):\n        try:\n            with open(name, "w") as f: f.write("overwritten")\n        except OSError: pass\n    with open(out, "w") as f: json.dump(seen, f)\n    return 1\n'

HANG = 'import os, time\ndef hang():\n    open(os.environ["UP"], "w").write(str(os.getpid()))\n    time.sleep(60)\ndef needs(): return os.environ["PAY_TOKEN"]\n'


class Safety(Base):
    def outside(self):
        """Links that lead out of the project, links that stay in it, an env file, and a pipe."""
        out = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, str(out), True)
        (out / "keep.txt").write_text("real")
        root = self.dir
        (root / "store").mkdir()
        (root / "store" / "in.txt").write_text("mine")
        (root / "data").symlink_to(out)
        (root / "one.txt").symlink_to(out / "keep.txt")
        (root / "via.txt").symlink_to(root / "data" / "keep.txt")
        (root / "inner").symlink_to(root / "store")
        (root / ".env").write_text("A=hunter2")
        (root / ".env.example").write_text("A=")
        os.mkfifo(str(root / "pipe"))
        return out

    def safe(self, out, text, seen):
        self.assertEqual((out / "keep.txt").read_text(), "real")
        self.assertEqual([p.name for p in out.iterdir()], ["keep.txt"])
        self.assertEqual((self.dir / "store" / "in.txt").read_text(), "mine")
        self.assertIn("Left out 3 links that point outside the project: data, one.txt, via.txt", text)
        self.assertIn("may hold secrets: .env (", text)
        self.assertRegex(text, r"(?i)left out \d+ (variables )?that may be logins|not passed.*STRIPE_KEY")
        for secret in ("prod.example", "bob:pw", "hunter2"):
            self.assertNotIn(secret, text)
        self.assertEqual(seen, {"env": False, "example": True, "vars": ["PLAIN"]})

    def run_it(self, *a, code):
        r = subprocess.run([sys.executable, str(SCRIPT), ".nobluff/rush.py", "--schedules", "10", *a], cwd=str(self.dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                           env={**os.environ, "STRIPE_KEY": "sk", "DB_HOST": "prod.example", "MY_URL": "http://bob:pw@x.example/", "PLAIN": "1"})
        self.assertEqual(r.returncode, code, r.stdout)
        return r.stdout

    def test_real_files_and_secrets_stay_out_of_reach(self):
        out = self.outside()
        note = Path(tempfile.gettempdir(), "nobluff-note-" + self.dir.name)
        self.addCleanup(lambda: note.exists() and note.unlink())
        (self.dir / "probe.py").write_text(PROBE)
        code = f"import probe; probe.probe({str(note)!r})"
        (self.dir / ".nobluff" / "rush.py").write_text("import rush, sys\nfrom probe import probe\ns = rush.scenario('x')\n@s.setup\ndef setup(w): w.n = 0\n"
            f"s.command('a', [sys.executable, '-c', {code!r}])\ns.command('b', ['true'])\n@s.rule('fine')\ndef fine(w, results): return all(r.ok for r in results.values())\n")
        self.safe(out, self.run_it("--rounds", "1", code=0), json.loads(note.read_text()))
        self.run_it("--rounds", "1", "--with-env-file", "--keep-env", "STRIPE_KEY", "--env", "MY_FLAG=2", code=0)
        self.assertEqual(json.loads(note.read_text()), {"env": True, "example": True, "vars": ["MY_FLAG", "PLAIN", "STRIPE_KEY"]})
        with open(str(self.dir / "film"), "wb") as f:
            f.truncate(3 << 30)
        self.assertIn("3.0 GB", self.run_it(code=2))

    def stop(self, *cmd):
        """SIGTERM while project code runs: no copy and no process may be left."""
        box = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(box), True)
        (box / "t").mkdir()
        p = subprocess.Popen([sys.executable, str(SCRIPT), *cmd], cwd=str(self.dir), env={**os.environ, "TMPDIR": str(box / "t"), "UP": str(box / "up")}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.monotonic() + 20
        while p.poll() is None and not (box / "up").exists() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertIsNone(p.poll())
        p.terminate()
        self.assertEqual(p.wait(15), 2)
        self.assertEqual(os.listdir(str(box / "t")), [])
        time.sleep(0.2)
        state = subprocess.run(["ps", "-o", "stat=", "-p", (box / "up").read_text().strip()], stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertIn(state[:1], ("", "Z"))

    def test_signal_and_left_out_variable(self):
        (self.dir / "hang.py").write_text(HANG)
        spec, head = self.dir / ".nobluff" / "rush.py", "import rush, sys, hang\ns = rush.scenario('x')\n@s.setup\ndef setup(w): w.n = 0\n@s.rule('ok')\ndef ok(w, results): return %s\n"
        spec.write_text(head % "True" + "for n in 'ab': s.command(n, [sys.executable, '-c', 'import hang; hang.hang()'])\n")
        self.stop(".nobluff/rush.py")
        spec.write_text(head % "all(r.ok for r in results.values()) or len(set(map(str, results))) == 2 and w.n" + "for n in 'ab': s.action(n)(lambda w: hang.needs())\n")
        with mock.patch.dict(os.environ, PAY_TOKEN="x"):
            self.assertIn("PAY_TOKEN", self.run_it(code=2))
            self.run_it("--env", "PAY_TOKEN=test", code=0)

    def test_project_python_is_found_or_asked_for(self):
        spec = self.dir / ".nobluff" / "rush.py"
        text = "import os, rush, shop%s\nassert os.environ.get('WHICH') == %r\ns = rush.scenario('x')\n@s.setup\ndef setup(w): w.db = shop.new(w.dir / 'a.db')\nfor n in 'ab': s.action(n)(lambda w: shop.buy_safe(w.db, 'x'))\n@s.rule('ok')\ndef ok(w, results): return True\n"
        spec.write_text(text % (", not_there", ""))
        self.assertIn("--python .venv/bin/python", self.run_it(code=2))
        for folder in ".venv", "other":  # a stand-in: the real Python, behind the files that mark a virtual environment
            (self.dir / folder / "bin").mkdir(parents=True)
            (self.dir / folder / "pyvenv.cfg").write_text("")
            (self.dir / folder / "bin" / "python").write_text(f"#!/bin/sh\nWHICH={folder} exec {sys.executable} \"$@\"\n")
            (self.dir / folder / "bin" / "python").chmod(0o755)
        with mock.patch.dict(os.environ):
            os.environ.pop("VIRTUAL_ENV", None)
            if sys.prefix == sys.base_prefix:  # else the tests' own environment is used
                spec.write_text(text % ("", ".venv"))
                self.assertIn("Using ", self.run_it(code=0))
            spec.write_text(text % ("", "other"))
            self.run_it("--python", "other/bin/python", code=0)


if __name__ == "__main__":
    unittest.main()
