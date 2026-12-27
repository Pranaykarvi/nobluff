import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import textwrap
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PACK = HERE.parent / "skills" / "crash-test" / "scripts"
SCRIPT = (PACK if PACK.exists() else HERE.parent / "scripts") / "crashtest.py"
PY = sys.executable

TABLE = """
import sqlite3
import app
def setup(w):
    db = sqlite3.connect("app.db")
    db.execute("CREATE TABLE payments (id TEXT PRIMARY KEY, state TEXT)")
    db.commit()
def rows(q="SELECT count(*) FROM payments"):
    return sqlite3.connect("app.db").execute(q).fetchone()[0]
"""
ONCE = """
def rule_once(w):
    "charged exactly once"
    n = len(w.ledger("bank").all())
    assert n == 1, f"{n} charges"
"""
FILE = """
import json, app
def setup(w): open("data.json", "w").write("[1, 1, 1]")
def operation(w): app.save([2] * 50)
def always_whole(w):
    "data.json is whole"
    json.load(open("data.json"))
def rule_new(w):
    "data.json has the new value"
    assert json.load(open("data.json"))[0] == 2
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, name, text):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))

    def tool(self, *a, code):
        r = subprocess.run([PY, str(SCRIPT), *a], cwd=str(self.dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, code, r.stdout)
        return r.stdout

    def scenario(self, app, text, *a, code):
        self.write("app.py", app)
        self.write(".nobluff/s.py", text)
        return self.tool("run", ".nobluff/s.py", *a, code=code)


class Payments(Base):
    BAD = """
        import sqlite3
        def charge(**k): raise RuntimeError("the real bank")
        def pay(id):
            c = sqlite3.connect("app.db")
            if c.execute("SELECT 1 FROM payments WHERE id=?", (id,)).fetchone():
                return
            charge(id=id)
            c.execute("INSERT INTO payments VALUES (?, 'paid')", (id,))
            c.commit()
        """
    GOOD = """
        import sqlite3
        def charge(**k): raise RuntimeError("the real bank")
        def pay(id):
            c = sqlite3.connect("app.db")
            with c:
                c.execute("INSERT OR IGNORE INTO payments VALUES (?, 'pending')", (id,))
            if c.execute("SELECT state FROM payments").fetchone()[0] == "paid":
                return
            charge(id=id, key=id)
            with c:
                c.execute("UPDATE payments SET state='paid'")
        """
    SAVED = "\ndef operation(w): app.pay('a')\ndef rule_saved(w):\n    'payment saved'\n    assert rows(\"SELECT count(*) FROM payments WHERE state='paid'\") == 1\n"

    def test_charge_then_crash_is_found(self):
        out = self.scenario(self.BAD, TABLE + ONCE + self.SAVED + "def wire(w): app.charge = w.fake('bank')\n", "--all", code=1)
        self.assertIn("charged exactly once  (2 charges)", out)
        self.assertIn("PROBLEM 1", out)
        self.assertNotIn("PROBLEM 2", out)
        self.assertIn("killed between step 1  app.py:8  call bank", out)
        self.assertIn("the reply was lost, at step 1", out)
        self.assertIn("and step 3  app.py:10  commit app.db", out)
        self.assertIn("bank: 1 call, (id='a')", out)
        self.assertIn("Tried 12 of 12 points: 6 kills, 6 errors, over 3 of 3 steps", out)
        self.assertIn("sql INSERT INTO payments", out)

    def test_idempotency_key_holds_and_files_untouched(self):
        out = self.scenario(self.GOOD, TABLE + ONCE + self.SAVED + "def wire(w): app.charge = w.fake('bank', key='key')\n", "--remote-db", code=0)
        self.assertIn("RULES HELD", out)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), [".nobluff", "app.py"])

    def test_key_the_service_ignores_is_found(self):
        out = self.scenario(self.GOOD, TABLE + ONCE + self.SAVED + "def wire(w): app.charge = w.fake('bank')\n", "--kinds", "kill", code=1)
        self.assertIn("charged exactly once", out)

    def test_memory_of_a_running_server(self):
        # The id is remembered before the work, so a retry in the same process skips it.
        app = """
            done = set()
            def push(x): pass
            def work(id):
                if id in done:
                    return
                done.add(id)
                push(id)
            """
        out = self.scenario(app, """
            import app
            def wire(w): app.push = w.fake("queue")
            def operation(w): app.work(1)
            def rule_sent(w):
                "message is sent"
                assert w.ledger("queue").all()
            """, code=1)
        self.assertIn("error, nothing happened, at step 1", out)
        self.assertNotIn("killed just before", out.split("PROBLEM 1")[1].split("Tried")[0])

    def test_hidden_error_is_only_a_check(self):
        app = """
            def push(x): pass
            def work():
                try:
                    push(1)
                except Exception:
                    pass
            """
        sc = """
            import app
            def wire(w): app.push = w.fake("queue", key="args")
            def operation(w): app.work()
            def rule_sent(w): assert w.ledger("queue").all()
            """
        out = self.scenario(app, sc, code=1)
        self.assertIn("CHECK THIS 1", out)
        self.assertIn("hid the error", out)
        self.assertNotIn("PROBLEM", out)

    def test_async(self):
        app = """
            async def send(x): pass
            async def work():
                await send(1)
                with open("sent", "w") as f: f.write("yes")
            """
        out = self.scenario(app, """
            import app, os
            def wire(w):
                async def fake(x): w.ledger("mail").add(x)
                app.send = w.external("mail", fake)
            async def operation(w):
                if not os.path.exists("sent"): await app.work()
            def rule_one(w): assert len(w.ledger("mail").all()) == 1
            """, code=1)
        self.assertIn("call mail", out)
        self.assertIn("failed: def rule_one", out)


class Fakes(Base):
    # Retries inside one run, but only for one kind of error.
    RETRIES = """
        import sqlite3
        class Declined(Exception): pass
        def charge(id, amount, key=None): raise RuntimeError("the real bank")
        def pay(id):
            c = sqlite3.connect("app.db")
            with c: c.execute("INSERT OR IGNORE INTO payments VALUES (?, 'sending')", (id,))
            if c.execute("SELECT state FROM payments").fetchone()[0] == "paid": return
            try:
                charge(id, 5%s)
            except %s:
                charge(id, 5%s)
            with c: c.execute("UPDATE payments SET state='paid'")
        """
    PAY = TABLE + ONCE + "def operation(w): app.pay('asha')\n"

    def test_both_kinds_of_lost_reply(self):
        for kind in ("ConnectionError", "TimeoutError"):
            with self.subTest(kind):
                out = self.scenario(self.RETRIES % ("", kind, ""), self.PAY + "def wire(w): app.charge = w.fake('bank')\n", "--kinds", "error", "--step", "3", code=1)
                self.assertIn("(ConnectionResetError)" if kind == "ConnectionError" else "(TimeoutError)", out)
                self.assertNotIn("UNTRIED ERROR", out)

    def test_warns_about_an_error_never_raised(self):
        app = self.RETRIES % (", id", "(Declined, ValueError)", ", id")
        out = self.scenario(app, self.PAY + "def wire(w): app.charge = w.fake('bank', key=2)\n", code=0)
        self.assertIn("UNTRIED ERROR: app.py:11 catches Declined, which the fake bank never raises", out)
        self.assertNotIn("catches ValueError", out)
        out = self.scenario(app, self.PAY + "def wire(w): app.charge = w.fake('bank', key=2, error=[app.Declined, TimeoutError])\n", code=0)
        self.assertNotIn("UNTRIED ERROR", out)
        self.assertIn("Tried 18 of 18", out)

    def test_key_by_position_or_name(self):
        app = self.RETRIES % (", id", "TimeoutError", ", id")
        for key in ("key=2", "key='key', like=app.charge", "key=lambda *a, **k: a[2]"):
            with self.subTest(key):
                self.scenario(app, self.PAY + f"def wire(w): app.charge = w.fake('bank', {key})\n", "--kinds", "error", code=0)
        for key, says in (("key='key'", "no call had that key"), ("key=7", "no call had that key"), ("key='nope', like=app.charge", "no argument called nope")):
            with self.subTest(key):
                self.assertIn(says, self.scenario(app, self.PAY + f"def wire(w): app.charge = w.fake('bank', {key})\n", code=2))

    def test_service_passed_in_and_changed_rows(self):
        out = self.scenario("""
            import sqlite3
            def pay(bank, id):
                c = sqlite3.connect("app.db")
                if c.execute("SELECT state FROM payments WHERE id=?", (id,)).fetchone()[0] != "new": return
                with c: c.execute("UPDATE payments SET state='sending' WHERE id=?", (id,))
                bank.transfer(id, 5)
                with c: c.execute("UPDATE payments SET state='paid' WHERE id=?", (id,))
            """, TABLE.replace("    db.commit()", "    db.execute(\"INSERT INTO payments VALUES ('asha', 'new'), ('ravi', 'new')\")\n    db.commit()") + """
import types
def operation(w):
    bank = types.SimpleNamespace(transfer=w.fake("bank.transfer"))
    unused = w.fake("mail")
    for id in ("asha", "ravi"): app.pay(bank, id)
def rule_paid(w):
    "everyone is paid"
    assert rows("SELECT count(*) FROM payments WHERE state='paid'") == 2
""", code=1)
        self.assertIn("id='asha': state='sending' (was 'new')", out)
        self.assertIn("PROBLEM 1", out)
        self.assertNotIn("PROBLEM 2", out)
        self.assertIn("The fake mail was never called", out)

    def test_lost_and_doubled_are_two_problems(self):
        """One swallowed error loses the charge; one lost reply repeats it. Same rule and line, different fixes."""
        out = self.scenario("""
            import sqlite3
            charge = None
            def pay():
                c = sqlite3.connect("app.db")
                if c.execute("SELECT 1 FROM payments").fetchone(): return
                try: charge(5)
                except ConnectionRefusedError: pass
                with c: c.execute("INSERT INTO payments VALUES ('a', 'paid')")
            """, TABLE + "def wire(w): app.charge = w.fake('bank')\ndef operation(w): app.pay()\n" + ONCE, code=1)
        first, second = out.split("PROBLEM 2")
        self.assertIn("2 charges", first)
        self.assertNotIn("0 charges", first)
        self.assertIn("0 charges", second)
        self.assertNotIn("2 charges", second)
        self.assertIn("NOT SAFE TO RETRY: 2 problems", out)

    def test_reply_of_a_fake(self):
        app = """
            import sqlite3
            charge = None
            def pay():
                c = sqlite3.connect("app.db")
                ref = charge(5)
                with c: c.execute("INSERT INTO payments VALUES (?, 'paid')", (ref,))
            """
        text = TABLE + "def wire(w): app.charge = w.fake('bank'%s)\ndef operation(w): app.pay()\ndef rule_one(w): assert rows() >= 1\n"
        out = self.scenario(app, text % "", code=2)
        self.assertIn("w.fake('bank', reply=", out)
        self.scenario(app, text % ", reply=lambda n, *a: f'ch_{n}'", code=0)

    def test_two_causes_stay_apart(self):
        out = self.scenario("""
            import os
            def send(): pass
            def work():
                if not os.path.exists("a"):
                    send()
                    open("a", "w").close()
                if not os.path.exists("b"):
                    open("b", "w").close()
                    send()
            """, """
            import app
            def wire(w): app.send = w.fake("mail")
            def operation(w): app.work()
            def rule_not_more(w):
                "never more than two mails"
                assert len(w.ledger("mail").all()) <= 2
            def rule_not_fewer(w):
                "never fewer than two mails"
                assert len(w.ledger("mail").all()) >= 2
            """, code=1)
        self.assertIn("PROBLEM 2", out)
        self.assertNotIn("PROBLEM 3", out)

    def test_several_operations(self):
        sc = """
            import app
            def setup(w): open("shared", "w").close()
            class Bad:
                def setup(self, w): open("own", "w").close()
                def operation(self, w): open("log", "a").write("x")
                def rule_one(self, w): assert open("log").read() == "x" and open("own") and open("shared")
            class Good:
                def operation(self, w):
                    with open("log", "w") as f: f.write("x")
                def rule_one(self, w): assert open("log").read() == "x"
            class Broken:
                def operation(self, w): 1 / 0
                def rule_one(self, w): pass
            """
        out = self.scenario("", sc, code=1)
        self.assertIn("Bad: see above\n  Good: rules held\n  Broken: could not check", out)
        self.assertNotIn("=== ", self.scenario("", sc, "--only", "Good", code=0))
        self.assertIn("found Bad, Good", self.scenario("", sc, "--only", "Nope", code=2))


class Files(Base):
    def test_overwrite_in_place(self):
        for body in ("with open('data.json', 'w') as f: json.dump(x, f)", "pathlib.Path('data.json').write_text(json.dumps(x))",
                     "fd = os.open('data.json', os.O_WRONLY | os.O_TRUNC); os.write(fd, json.dumps(x).encode()); os.close(fd)"):
            with self.subTest(body):
                out = self.scenario(f"import json, os, pathlib\ndef save(x):\n    {body}\n", FILE, code=1)
                self.assertIn("Rule broken right after the crash: data.json is whole", out)
                self.assertIn("killed halfway through step 2", out)
                self.assertIn("(was 9), empty", out)
                self.assertIn("A retry repaired this", out)
                self.assertNotIn("never finished", out)

    def test_temp_then_rename_holds(self):
        out = self.scenario("""
            import json, os, tempfile
            def save(x):
                with tempfile.NamedTemporaryFile("w", dir=".", delete=False) as f:
                    json.dump(x, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(f.name, "data.json")
            """, FILE, code=0)
        self.assertIn("fsync tmp", out)
        self.assertIn("Files a clean run doesn't leave", out)
        self.assertNotIn("power cut", out)

    def test_missing_fsync_is_a_note(self):
        out = self.scenario("import json, os\ndef save(x):\n    with open('t', 'w') as f: json.dump(x, f)\n    os.rename('t', 'data.json')\n", FILE, code=0)
        self.assertIn("not in a power cut", out)

    def test_leftover_lock_file(self):
        out = self.scenario("""
            import os
            def work():
                os.close(os.open("lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                try:
                    with open("out", "w") as f: f.write("done")
                finally:
                    os.unlink("lock")
            """, """
            import app
            def operation(w): app.work()
            def rule_done(w): assert open("out").read() == "done"
            """, code=1)
        self.assertIn("FileExistsError", out)
        self.assertIn("lock: created", out)

    def test_file_calls_behave_as_usual(self):
        self.scenario("""
            import csv, gzip, io, os, shutil, sqlite3, zipfile
            def work():
                os.makedirs("a/b", exist_ok=True); os.makedirs("a/b", exist_ok=True)
                with open("a/x", "w", encoding="utf-8", newline="") as f:
                    assert f.mode == "w" and f.name == "a/x" and isinstance(f, io.TextIOWrapper)
                    csv.writer(f).writerow(["é", 1])
                with open("a/x", "a+") as f:
                    f.write("more"); f.seek(0); assert f.read().endswith("more")
                with open("a/x", "r+b") as f:
                    f.seek(1); f.write(b"ZZ"); f.truncate(4)
                assert os.path.getsize("a/x") == 4
                with open("big", "wb") as f: f.write(b"x" * 300000)
                assert os.path.getsize("big") == 300000
                with gzip.open("g.gz", "wt") as f: f.write("hi")
                assert gzip.open("g.gz", "rt").read() == "hi"
                with zipfile.ZipFile("z.zip", "w") as z: z.writestr("n", "v")
                shutil.copy("big", "big2"); assert os.path.getsize("big2") == 300000
                shutil.rmtree("a")
                for bad in ("q", "rw"):
                    try: open("n", bad)
                    except ValueError: pass
                    else: raise SystemExit("no ValueError")
                try: open("nodir/x", "w")
                except FileNotFoundError: pass
                c = sqlite3.connect("s.db")
                c.executescript("CREATE TABLE IF NOT EXISTS t (a); DELETE FROM t; INSERT INTO t VALUES ('x;y');")
                c.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)])
                c.commit()
                a = sqlite3.connect("s2.db", isolation_level=None)
                a.execute("CREATE TABLE IF NOT EXISTS t (a)")
                assert a.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)]).rowcount == 2
                with c: c.execute("INSERT INTO t VALUES (3)")
                m = sqlite3.connect(":memory:"); m.execute("CREATE TABLE z (a)")
            """, """
            import app, sqlite3
            def operation(w): app.work()
            def rule_rows(w): assert sqlite3.connect("s.db").execute("SELECT count(*) FROM t").fetchone()[0] == 4
            """, "--kinds", "kill", "--max-points", "12", code=0)

    def test_rows_saved_one_by_one(self):
        out = self.scenario("""
            import sqlite3
            def work():
                c = sqlite3.connect("app.db", isolation_level=None)
                if c.execute("SELECT count(*) FROM payments").fetchone()[0]: return
                c.executemany("INSERT INTO payments VALUES (?, 'x')", [("a",), ("b",), ("c",)])
            """, TABLE + "def operation(w): app.work()\ndef rule_all(w):\n    'all three rows'\n    assert rows() == 3\n", code=1)
        self.assertIn("payments: 0 to 1 rows, added (id='a', state='x')", out)
        self.assertNotIn("PROBLEM 2", out)
        self.assertIn("killed between step 2", out)


class Runs(Base):
    def test_command_steps(self):
        out = self.scenario("""
            import subprocess
            def work(): subprocess.run(["sh", "-c", "echo hi >> log.txt"], check=True, timeout=9)
            """, """
            import app
            def operation(w): app.work()
            def rule_one(w):
                "one line"
                assert open("log.txt").read() == "hi\\n"
            """, code=1)
        self.assertIn("run sh -c echo hi", out)
        self.assertIn("finished with no crash, then retried", out)

    def test_retry_that_hangs(self):
        out = self.scenario("""
            import os, time
            def work():
                while os.path.exists("busy"): time.sleep(0.01)
                open("busy", "w").close()
                os.unlink("busy")
            """, "import app\ndef operation(w): app.work()\ndef rule_free(w): return True\n", "--timeout", "0.7", "--kinds", "kill", code=1)
        self.assertIn("a retry finishes", out)
        self.assertIn("WEAK RULES", out)

    def test_refuses_outside_and_network(self):
        victim = self.dir / "victim"
        victim.write_text("safe")
        rule = "\ndef rule_x(w): return True\n"
        out = self.scenario(f"def work():\n    try: open({str(victim)!r}, 'w').write('x')\n    except Exception: pass\n", "import app\ndef operation(w): app.work()" + rule, code=2)
        self.assertIn("outside the test folder", out)
        self.assertEqual(victim.read_text(), "safe")
        out = self.scenario("import socket\ndef work(): socket.create_connection(('127.0.0.1', 9))\n", "import app\ndef operation(w): app.work()" + rule, code=2)
        self.assertIn("w.fake", out)

    def test_bad_input(self):
        op = "def operation(w): open('x', 'w').write('1')\n"
        rule = "def rule_x(w): return True\n"
        self.tool("run", "missing.py", code=2)
        for text, says in (("def (", "not valid Python"), (op, "no rules"), (rule, "operation(w)"), ("import nope\n", "nope"),
                           ("def operation(w): pass\n" + rule, "made no step"), (op + "def rule_x(w): return False\n", "no crash at all"),
                           ("def operation(w): 1/0\n" + rule, "ZeroDivisionError"), ("def setup(w): 1/0\n" + op + rule, "setup failed")):
            with self.subTest(says):
                self.assertIn(says, self.scenario("", text, code=2))
        self.assertIn("no such step", self.scenario("", op + rule, "--step", "9", code=2))

    def test_nothing_ran_is_not_a_pass(self):
        out = self.scenario("def pay(): open('x', 'w').write('1')\n", "import app\ndef wire(w): app.other = w.fake('bank')\ndef operation(w): app.pay()\ndef rule_x(w): open('x')\n", code=2)
        self.assertIn("no fake was ever called (bank)", out)
        self.assertIn("nothing was tested", self.tool("cmd", "--run", "sleep 0.05", "--check", "true", "--tries", "2", code=2))
        self.tool("cmd", "--setup", "false", "--run", "true", "--check", "true", code=2)
        self.write("env.sh", 'sleep 0.1; echo "$PORT" > out\n')
        self.tool("cmd", "--run", "PORT=3 sh env.sh", "--check", "grep -q 3 out", "--tries", "2", code=0)

    def test_sampling_ignore_and_step(self):
        app = "def work():\n    for i in range(30):\n        with open(f'f{i}', 'w') as f: f.write('ab')\n    open('a.log', 'w').write('x')\n"
        sc = "import app, os\nIGNORE = ['*.log']\ndef operation(w): app.work()\ndef rule_all(w): assert len(os.listdir('.')) == 31\n"
        out = self.scenario(app, sc, "--max-points", "9", code=0)
        self.assertIn("Tried 9 of 210 points", out)
        self.assertIn("Points were sampled", out)
        self.assertNotIn("a.log\n", out)
        self.assertIn("Ignored on request: *.log", out)
        self.assertIn("Tried 7 of 7", self.scenario("", "def operation(w): open('x', 'w').write('12')\ndef rule_x(w): open('x')\n", code=0))

    def test_template(self):
        self.write("shop/pay.py", self.shop)
        self.write("shop/__init__.py", "")
        self.write(".nobluff/t.py", self.tool("template", code=0))
        self.assertIn("2 charges", self.tool("run", ".nobluff/t.py", code=1))

    shop = """
        import sqlite3
        charge = None
        def pay_order(db, order, amount):
            c = sqlite3.connect(db)
            if not c.execute("SELECT 1 FROM payments").fetchone():
                charge(order=order, amount=amount)
                c.execute("INSERT INTO payments VALUES (?, ?)", (order, amount))
                c.commit()
        """


@unittest.skipUnless(shutil.which("sh"), "needs sh")
class Commands(Base):
    def test_partial_work_repeated(self):
        self.write("job.sh", "for i in 1 2 3; do echo $i >> out; echo row $i; sleep 0.05; done\n")
        out = self.tool("cmd", "--run", "[ -s out ] || sh job.sh", "--check", "wc -l < out; [ $(wc -l < out) -eq 3 ]", "--by", "lines", code=1)
        self.assertIn("killed after line 1", out)
        self.assertIn("NOT SAFE TO RETRY", out)
        self.assertFalse((self.dir / "out").exists())

    def test_safe_command_by_time(self):
        self.write("job.sh", "echo start > tmp; sleep 0.15; echo done > tmp; mv tmp out\n")
        out = self.tool("cmd", "--run", "sh job.sh", "--check", "grep -q done out", "--tries", "4", code=0)
        self.assertRegex(out, r"Killed it [1-4] times \(4 planned")
        self.assertIn("samples in time", out)

    def test_cannot_check(self):
        for run, check, says in (("false", "true", "fails with no kill"), ("true", "false", "check fails with no kill"), ("sleep 5", "true", "did not finish")):
            with self.subTest(run):
                self.assertIn(says, self.tool("cmd", "--run", run, "--check", check, "--timeout", "0.5", "--tries", "2", code=2))
        self.assertIn("printed no lines", self.tool("cmd", "--run", "true", "--check", "true", "--by", "lines", code=2))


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
        r = subprocess.run([PY, str(SCRIPT), *a], cwd=str(self.dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                           env={**os.environ, "STRIPE_KEY": "sk", "DB_HOST": "prod.example", "MY_URL": "http://bob:pw@x.example/", "PLAIN": "1"})
        self.assertEqual(r.returncode, code, r.stdout)
        return r.stdout

    def test_real_files_and_secrets_stay_out_of_reach(self):
        out = self.outside()
        note = Path(tempfile.gettempdir(), "nobluff-note-" + self.dir.name)
        self.addCleanup(lambda: note.exists() and note.unlink())
        self.write("probe.py", PROBE)
        cmd = ["cmd", "--run", f"{PY} -c \"import probe; probe.probe({str(note)!r})\"; echo hi; sleep 0.3", "--check", "true", "--tries", "1", "--by", "lines"]
        self.safe(out, self.run_it(*cmd, code=0), json.loads(note.read_text()))
        self.run_it(*cmd, "--with-env-file", "--keep-env", "STRIPE_KEY", "--env", "MY_FLAG=2", code=0)
        self.assertEqual(json.loads(note.read_text()), {"env": True, "example": True, "vars": ["MY_FLAG", "PLAIN", "STRIPE_KEY"]})

    def test_scenario_runs_from_the_copy(self):
        out = self.outside()
        self.write(".nobluff/s.py", "import os, subprocess\nfrom pathlib import Path\nROOT = Path(__file__).resolve().parent.parent\ndef operation(w):\n"
                   "    subprocess.run('echo bad > data/keep.txt; echo bad > store/in.txt', shell=True, cwd=str(ROOT), stderr=subprocess.DEVNULL)\n    open('x', 'w').write('1')\ndef rule_x(w): open('x')\n")
        text = self.run_it("run", ".nobluff/s.py", code=0)
        self.assertEqual((out / "keep.txt").read_text(), "real")
        self.assertEqual((self.dir / "store" / "in.txt").read_text(), "mine")
        self.assertIn("Left out 3 links", text)
        self.assertNotIn("prod.example", text)

    def test_too_big_to_copy(self):
        with open(str(self.dir / "film"), "wb") as f:
            f.truncate(300 << 20)
        self.assertIn("(25 in all)", self.run_it("cmd", "--run", "true", "--check", "true", code=2))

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
        self.write("hang.py", HANG)
        self.write(".nobluff/s.py", "import subprocess, time\ndef operation(w):\n    subprocess.run('echo $PPID > \"$UP\"', shell=True)\n    time.sleep(60)\ndef rule_x(w): pass\n")
        self.stop("run", ".nobluff/s.py", "--timeout", "50")
        self.stop("cmd", "--run", f"{PY} -c 'import hang; hang.hang()'", "--check", "true", "--timeout", "50")
        self.write(".nobluff/s.py", "import hang, os\ndef operation(w):\n    if os.path.exists('x'): hang.needs()\n    open('x', 'w').write('12')\ndef rule_x(w): assert open('x').read() == '12'\n")
        with mock.patch.dict(os.environ, PAY_TOKEN="x"):
            self.assertIn("--env PAY_TOKEN=test", self.run_it("run", ".nobluff/s.py", code=2))

    def test_project_python_is_found_or_asked_for(self):
        text = "import os%s\nprint(1)\nassert os.environ.get('WHICH') == %r\ndef operation(w): open('x', 'w').write('1')\ndef rule_x(w): open('x')\n"
        self.write("s.py", text % (", not_there", ""))
        self.assertIn("--python .venv/bin/python", self.run_it("run", "s.py", code=2))
        for folder in ".venv", "other":  # a stand-in: the real Python, behind the files that mark a virtual environment
            (self.dir / folder / "bin").mkdir(parents=True)
            (self.dir / folder / "pyvenv.cfg").write_text("")
            (self.dir / folder / "bin" / "python").write_text(f"#!/bin/sh\nWHICH={folder} exec {sys.executable} \"$@\"\n")
            (self.dir / folder / "bin" / "python").chmod(0o755)
        with mock.patch.dict(os.environ):
            os.environ.pop("VIRTUAL_ENV", None)
            if sys.prefix == sys.base_prefix:  # else the tests' own environment is used
                self.write("s.py", text % ("", ".venv"))
                self.assertIn("Using ", self.run_it("run", "s.py", code=0))
            self.write("s.py", text % ("", "other"))
            self.run_it("run", "s.py", "--python", "other/bin/python", code=0)


if __name__ == "__main__":
    unittest.main()
