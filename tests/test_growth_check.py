"""Everything here is judged on counts, never on time, so a busy machine doesn't change the results."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
PACK = HERE / "skills" / "growth-check" / "scripts"
GROWTH = (PACK if PACK.exists() else HERE / "scripts") / "growth.py"
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("growth", GROWTH)
growth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(growth)

APP = '''
import bisect, functools
def names_bad(db):
    out = []
    for i, cid in db.execute("SELECT id, customer_id FROM orders").fetchall():
        out.append(db.execute("SELECT name FROM customers WHERE id = %d" % cid).fetchone()[0])
    return out[:10]
def page(db):
    return db.execute("SELECT o.id, c.name FROM orders o JOIN customers c ON c.id = o.customer_id ORDER BY o.id LIMIT 10").fetchall()
def page_slow_load(db):
    return [r for r in db.execute("SELECT * FROM orders")][:10]
def find(db):
    return db.cursor().execute("SELECT name FROM customers WHERE email = ?", ("e3",)).fetchone()
def search(db, q):
    return db.execute("SELECT id FROM customers WHERE name LIKE ? ORDER BY id LIMIT 3", (q,)).fetchall()
def dashboard(db):
    n = sum(db.execute("SELECT count(*) FROM customers WHERE id = ?", (i,)).fetchone()[0] for i in range(22))
    return db.execute("SELECT sum(id) FROM orders WHERE customer_id = 3").fetchone()
def names_unindexed(db):
    out = []
    for i, cid in db.execute("SELECT id, customer_id FROM orders").fetchall():
        out.append(db.execute("SELECT name FROM customers WHERE email = ?", ("e%d" % cid,)).fetchone()[0])
    return out[:10]
def total(db):
    return db.execute("SELECT count(*) FROM orders").fetchone()
def everything(db):
    return db.execute("SELECT * FROM orders").fetchall()
def in_batches(db):
    ids, out = [r[0] for r in db.execute("SELECT id FROM orders")], 0
    for k in range(0, len(ids), 50):
        part = ids[k:k + 50]
        out += len(db.execute("SELECT id FROM customers WHERE id IN (%s)" % ",".join("?" * len(part)), part).fetchall())
    return out
def dedupe(items):
    seen = []
    for x in items:
        if x not in seen:
            seen.append(x)
    return len(seen)
def pairs(items):
    hits = 0
    for a in items:
        for b in items:
            hits += a == b
    return hits
def tidy(items):
    total = sum(items) + len([x for x in items if x])
    out = []
    for x in sorted(items):
        out.append(x / total)
    keep = set(items)
    return len([x for x in out if x in keep])
@functools.lru_cache(maxsize=128)
def cached(x):
    return bytes(500 + x % 7)
calls = iter(range(10**9))
def uses_cache(items):
    return len(cached(next(calls)))
def send(x):
    raise RuntimeError("the real service was called")
def notify(items):
    for x in items:
        send(x)
def deep(items):
    return 0 if not items else 1 + deep(items[1:])
'''
HIDDEN = '''
import functools
def slice_search(e): return len([x for i, x in enumerate(e) if x in e[:i]])
def count_each(e): return len({x: e.count(x) for x in e})
def insert_front(e):
    out = []
    for x in e:
        out.insert(0, x)
    return len(out)
def pop_front(e):
    q = list(e)
    while q:
        q.pop(0)
    return 0
def sorted_in_loop(e):
    out = []
    for x in e:
        out.append(x)
        low = sorted(out)[0]
    return low
class Page: text = ""
def text_on_object(e):
    p = Page()
    for x in e:
        p.text += x
    return len(p.text)
def reduce_lists(e): return len(functools.reduce(lambda a, b: a + [b], e, []))
def after_and(e):
    seen = []
    for x in e:
        if x and x not in seen:
            seen.append(x)
    return len(seen)
def chunks(e): return sum(len(e[i:i + 5]) for i in range(0, len(e), 5))
def once_each(e): return len(e[1:]) + e.count("x") + e.index(e[-1]) - len(e) + len(max(e)) - len(e)
def short_list(e): return sum(x in ("a", "b") or x[:3] in ["c", "d"] for x in e)
def sort_then_loop(e):
    n = 0
    for x in sorted(e):
        n += len(x) > 90
    return n
def ranks(e):
    out = 0
    for x in e:
        out += sorted(e).index(x)
    return out
def unseen_sort(e):
    out = 0
    for x in e:
        out += len(sorted(e, key=len, reverse=True))
    return out
def two_lines(xs):
    seen = []
    while xs:
        x = xs.pop(0)
        if x not in seen:
            seen.append(x)
    return len(seen)
def one(x): return x.upper()
def many(e): return [x.upper() for x in e]
def each(e):
    for x in e:
        yield x.upper()
def unseen(e):
    n = 0
    for x in e:
        n += len(set().union(e)) > 0
    return n
kept = []
def keeps(e):
    kept.append(list(e))
    return 1
'''
MIXED = 'def setup(n): return ["user%06d" % i for i in range(n)]\n'
SETUP = '''
import sqlite3
import app
def setup(n):
    db = sqlite3.connect("t.db")
    db.executescript("CREATE TABLE customers(id INTEGER PRIMARY KEY, name, email); CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id);")
    db.executemany("INSERT INTO customers VALUES (?,?,?)", [(i, f"c{i}", f"e{i}") for i in range(n)])
    db.executemany("INSERT INTO orders VALUES (?,?)", [(i, i * 7 % n) for i in range(n)])
    db.commit()
    return db
'''
LIST = "import app\ndef setup(n):\n    return list(range(n))\n"


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        (self.d / "app.py").write_text(APP)

    def growth(self, *a, code):
        out, here = io.StringIO(), os.getcwd()
        os.chdir(self.d)
        try:
            with mock.patch.object(sys, "argv", ["growth.py", *map(str, a)]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                got = growth.cli()
        finally:
            os.chdir(here)
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def scenario(self, text, *a, code, repeat=False, full=False):
        (self.d / "scale.py").write_text(text + f"\nREPEAT = {repeat}\n")
        fast = [] if repeat or full else ["--counts-only"]
        return self.growth("scale.py", *fast, *(a or ["--sizes", "20", "60", "180"]), code=code)

    def db(self, call, extra="", *a, code):
        return self.scenario(f"{SETUP}def run(db):\n    return app.{call}(db)\n{extra}", *a, code=code)

    def items(self, call, extra="", *a, **k):
        return self.scenario(f"{LIST}def run(items):\n    return app.{call}(items)\n{extra}", *a, **k)


class Database(Base):
    def test_n_plus_one(self):
        before = sorted(p.name for p in self.d.iterdir())
        out = self.db("names_bad", code=1)
        self.assertIn("(N+1): sent 180 times at size 180, 20 at size 20: SELECT name FROM customers WHERE id = ?", out)
        self.assertIn("app.py:6", out)
        self.assertIn("loads far more than it shows", out)
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), sorted(before + ["scale.py"]))

    def test_good_page(self):
        out = self.db("page", 'LIMITS = {"queries": 1, "rows": 10}\nPAGE = 10', code=0)
        self.assertIn("NO BAD GROWTH FOUND", out)
        self.assertNotIn("CHECK", out)

    def test_whole_table_for_a_page(self):
        out = self.db("page_slow_load", code=1)
        self.assertIn("180 rows fetched at size 180, for 10 items", out)

    def test_full_scan_and_allowed_scan(self):
        out = self.db("find", code=1)
        self.assertIn("full scan of a growing table: reads all 180 rows of customers", out)
        self.assertIn("app.py:13", out)
        self.db("find", 'ALLOW = {"scan": ["customers"]}', code=0)

    def test_count_and_export_are_not_problems(self):
        self.assertIn("CHECK    reads all 180 rows of orders", self.db("total", code=0))
        self.assertIn("CHECK    the answer itself grows", self.db("everything", code=0))
        self.db("everything", "PAGE = 10", code=1)

    def test_batches_are_not_n_plus_one(self):
        out = self.db("in_batches", code=0)
        self.assertIn("sent in batches, about one per 53 items", out)

    def test_limit_now_and_at_real_size(self):
        self.assertIn("Over the limit: queries is 181 at size 180", self.db("names_bad", "", "--sizes", 20, 60, 180, "--max", "queries=100", code=1))
        out = self.db("everything", "", "--sizes", 20, 60, 180, "--max", "rows=5000", "--real", 100000, code=1)
        self.assertIn("eading over the limit: rows fetched would be about 100,000", out)

    def test_other_driver_through_wrapper(self):
        text = '''
import types, sqlite3, app, nobluff
real = sqlite3.Connection                       # not counted by the sqlite3 hook
driver = types.SimpleNamespace(connect=lambda: real("t.db"))
nobluff.connects(driver)
''' + SETUP.replace("import sqlite3\nimport app\n", "").replace('sqlite3.connect("t.db")', "driver.connect()") + "def run(db):\n    return app.names_bad(db)\n"
        out = self.scenario(text, code=1)
        self.assertIn("(N+1): sent 180 times", out)
        self.assertIn("app.py:6", out)
        self.assertRegex(out, r"rows fetched +40 +120 +360")


    def test_query_log_from_a_driver(self):
        text = LIST + """
import nobluff
nobluff.query_log("q.log")
def run(items):
    with open("q.log", "a") as f:
        for i in items:
            f.write(f"LOG: select name from users where id = {i}\\n")
    app.tidy(items)
"""
        self.assertIn("(N+1): sent 180 times at size 180, 20 at size 20: select name from users where id = ?", self.scenario(text, code=1))


    def test_index_tip_follows_the_real_pattern(self):
        for pattern, want in (("z1%", "is a prefix, so an index can work"), ("%z1%", "An index won't help")):
            text = f"{SETUP}def run(db):\n    return app.search(db, {pattern!r})\n"
            self.assertIn(want, self.scenario(text, code=1))

    def test_scan_cut_short_by_early_matches(self):
        text = f"{SETUP}def run(db):\n    return app.search(db, 'c%')\n"
        self.assertIn("Try a value with few or no matches", self.scenario(text, code=0))

    def test_scan_ranks_above_a_fixed_number_of_queries(self):
        out = self.db("dashboard", 'LIMITS = {"queries": 5}', "--sizes", 20, 60, 180, "--real", 200000, code=1)
        self.assertLess(out.index("full scan"), out.index("same query sent 22 times"))
        self.assertEqual(out.count("PROBLEM"), 2)  # the limit joins the queries that break it

    def test_one_cause_one_message(self):
        out = self.db("names_unindexed", "LIMITS = {'queries': 5}", code=1)
        self.assertEqual(out.count("PROBLEM"), 2, out)
        self.assertIn("Each one also reads all 180 rows of customers", out)

    def test_several_operations(self):
        text = SETUP + "def run_find(db): return app.find(db)\ndef run_page(db): return app.page(db)\nLIMITS = {'rows': 100, 'page': {'queries': 1}}\n"
        out = self.scenario(text, code=1)
        self.assertRegex(out, r"grows badly +find\nno bad growth found +page")
        self.assertNotIn("=== find", self.scenario(text, "--sizes", 20, 60, 180, "--only", "page", code=0))
        self.assertIn("no operation called", self.scenario(text, "--sizes", 20, 60, 180, "--only", "x", code=2))
        self.assertIn("unknown operation 'pge'", self.scenario(text.replace("'page':", "'pge':"), code=2))

    def test_leftovers_are_named(self):
        import sqlite3
        db = sqlite3.connect(str(self.d / "t.db"))
        db.executescript("CREATE TABLE customers(id); INSERT INTO customers VALUES (1);")
        db.close()
        out = self.db("page", code=2)
        self.assertIn("data that was already there: t.db", out)
        with tempfile.TemporaryDirectory() as t:
            text = SETUP.replace("t.db", t + "/shared.db") + "def run(db):\n    return app.page(db)\n"
            self.assertIn("The size before it used the same place", self.scenario(text, code=2))


class Hidden(Base):
    """Work inside one line, which a count of lines run can't see."""

    def test_every_pattern_is_caught(self):
        names = """slice_search count_each insert_front pop_front sorted_in_loop
                   text_on_object reduce_lists after_and ranks two_lines""".split()
        extra = "".join(f"def run_{n}(e): return hidden.{n}(list(e))\n" for n in names)
        (self.d / "hidden.py").write_text(HIDDEN)
        out = self.scenario(f"import hidden\n{MIXED}{extra}", code=1)
        summary = out.split("all operations")[1]
        self.assertIn("`sorted(e)` and `.index(x)` went through", out)
        self.assertRegex(out, r"Quadratic in the same function too: `x not in seen` on line \d+|Quadratic in the same function too: `xs.pop\(0\)`")
        for n in names:
            if n == "after_and":  # may not run every time, so counts alone can't settle it
                self.assertIn("CHECK    quadratic work in after_and", out)
            else:
                self.assertRegex(summary, rf"grows badly +{n}\n", out)

    def test_harmless_lines_stay_quiet(self):
        names = "chunks once_each short_list sort_then_loop".split()
        (self.d / "hidden.py").write_text(HIDDEN)
        out = self.scenario(f"import hidden\n{MIXED}" + "".join(f"def run_{n}(e): return hidden.{n}(e)\n" for n in names), code=0)
        self.assertNotIn("PROBLEM", out)
        self.assertNotIn("CHECK", out)

    def test_safety_net_for_work_nobody_spotted(self):
        (self.d / "hidden.py").write_text(HIDDEN)
        out = self.scenario(f"import hidden\n{MIXED}def run(e): return hidden.unseen(e)\n", "--sizes", 50, 150, 400, "--real", 1000000, code=2, full=True)
        self.assertIn("CHECK    time grows faster than anything counted", out)
        self.assertIn("in unseen", out)
        self.assertNotIn("NO BAD GROWTH", out)
        self.assertRegex(out, r"ESTIMATE: one run at size 1,000,000 would take about [\d,]+ (minute|hour|day)")
        self.assertIn("Stopped there because", out)

    def test_answer_collected_by_the_scenario(self):
        (self.d / "hidden.py").write_text(HIDDEN)
        start = f"import hidden\n{MIXED}"
        self.assertNotIn("answer itself", self.scenario(start + "def run(e): return [hidden.one(x) for x in e]\n", code=0))
        self.assertIn("answer itself", self.scenario(start + "def run(e): return hidden.many(e)\n", code=0))
        self.assertIn("answer itself", self.scenario(start + "def run(e): return list(hidden.each(e))\n", code=0))

    def test_summary_order(self):
        (self.d / "hidden.py").write_text(HIDDEN)
        text = f"import hidden\n{MIXED}def run_cheap(e): return hidden.insert_front(e)\ndef run_dear(e): return hidden.unseen_sort(e)\n"
        out = self.scenario(text, code=1)
        self.assertRegex(out.split("costliest first")[1], r"grows badly +dear\n.*cheap")

    def test_leak_is_scaled_to_the_real_size(self):
        (self.d / "hidden.py").write_text(HIDDEN)
        out = self.scenario(f"import hidden\n{MIXED}def run(e): return hidden.keeps(e)\n", "--sizes", 100, 400, 1600, "--real", 16000, code=1, repeat=True)
        self.assertRegex(out, r"more per call at size 100, 1\d\.\dKB at size 1,600, so about 1\d\d\.\dKB per call at size 16,000")
        self.assertIn("kept.append(list(e))", out)


class Code(Base):
    def test_hidden_list_search(self):
        out = self.items("dedupe", code=1)
        self.assertIn("quadratic work in dedupe", out)
        self.assertIn("if x not in seen:", out)

    def test_nested_loop(self):
        out = self.items("pairs", code=1)
        self.assertIn("this line ran 32,600 times", out)
        self.assertRegex(out, r"app\.py:4[34]")

    def test_one_time_sort_and_sum_are_fine(self):
        out = self.items("tidy", code=0, full=True)
        self.assertNotIn("CHECK", out)

    def test_async_and_generators(self):
        out = self.scenario("import app\nasync def setup(n): return list(range(n))\nasync def run(x): return app.pairs(x)\n", code=1)
        self.assertIn("quadratic work in pairs", out)
        out = self.scenario("import app\ndef setup(n): return list(range(n))\ndef run(x):\n    for _ in x: yield app.pairs(x[:2])\n", code=0)
        self.assertRegex(out, r"lines run +\S+ +\S+ +\S+  linear")

    def test_bounded_cache_is_not_a_leak(self):
        self.assertIn("memory held steady", self.items("uses_cache", code=0, repeat=True))

    def test_faked_external_calls(self):
        out = self.items("notify", 'import nobluff\nnobluff.watch(app, "send", returns=1)', code=1)
        self.assertIn("one external call per item: app.send called 180 times", out)
        self.assertIn("send(x)", out)

    def test_fails_only_when_large(self):
        out = self.items("deep", "", "--sizes", 20, 200, 5000, code=1)
        self.assertIn("run() works at size 200 and fails at size 5,000: RecursionError", out)


class CannotCheck(Base):
    def test_nothing_grew(self):
        out = self.scenario("import app\ndef setup(n):\n    return [1]\ndef run(x):\n    return app.tidy(x)\n", code=2)
        self.assertIn("nothing grew with n", out)

    def test_queries_that_find_nothing(self):
        text = SETUP + "def run(db): return db.execute('SELECT id FROM orders WHERE customer_id = -1 AND id < 5').fetchall()\n"
        self.assertIn("came back empty", self.scenario(text, code=2))
        self.assertIn("setup failed", self.scenario("import app\ndef setup(n): 1 / 0\ndef run(s): return app.many(s)\n", code=2))

    def test_no_project_code(self):
        self.assertIn("nothing was checked", self.scenario("def setup(n):\n    return [1] * n\ndef run(x):\n    return len(x)\n", code=2))

    def test_broken_scenarios(self):
        self.assertIn("needs a run()", self.scenario("def setup(n): pass\n", code=2))
        self.assertIn("setup failed", self.scenario("def setup(n): 1 / 0\ndef run(s): pass\n", code=2))
        self.assertIn("run failed at size 20", self.scenario("def setup(n): pass\ndef run(s): 1 / 0\n", code=2))
        self.assertIn("unknown limit", self.items("tidy", 'LIMITS = {"querys": 1}', code=2))

    def test_timeout(self):
        text = "import time, app\ndef setup(n): return n\ndef run(n): time.sleep(600)\n"
        self.assertIn("took more than 1s", self.scenario(text, "--timeout", 1, code=2))

    def test_command_line(self):
        for a, code in (["--help"], 0), (["missing.py"], 2):
            self.assertEqual(subprocess.run([sys.executable, str(GROWTH), *a], cwd=self.d, capture_output=True).returncode, code)

    def test_bad_arguments(self):
        self.growth(code=2)
        self.growth("missing.py", code=2)
        self.items("tidy", "", "--sizes", 10, 20, 30, code=2)
        self.growth("--from", "10", code=2)


class Logs(Base):
    def files(self, make, code, sizes=(10, 100, 1000), extra=()):
        a = []
        for n in sizes:
            (self.d / f"{n}.log").write_text(make(n))
            a += ["--from", f"{n}={n}.log"]
        return self.growth(*a, *extra, code=code)

    def test_postgres_log(self):
        def make(n):
            row = "2026-01-02 10:00:00 UTC [1] LOG:  statement: SELECT *\n\tFROM users\n\tWHERE id = {}\n"
            return "2026-01-02 LOG:  connection received\n" + "".join(row.format(i) for i in range(n))
        self.assertIn("sent 1,000 times at size 1,000, 10 at size 10: SELECT * FROM users WHERE id = ?", self.files(make, 1))

    def test_rails_log_names_the_line(self):
        def make(n):
            row = '  \x1b[1mUser Load (0.2ms)\x1b[0m  SELECT "users".* FROM "users" WHERE "users"."id" = $1 LIMIT $2  [["id", {}], ["LIMIT", 1]]\n  ↳ app/views/show.erb:4:in `x\'\n'
            return "".join(row.format(i) for i in range(n))
        out = self.files(make, 1)
        self.assertIn("from app/views/show.erb:4", out)
        self.assertIn('WHERE "users"."id" = ? LIMIT ?\n', out)

    def test_steady_log(self):
        self.files(lambda n: f"Query\tselect a from t where n = {n}\n", 0)

    def test_counters(self):
        self.files(lambda n: json.dumps({"queries": 3, "jobs": n}), 0)
        self.assertIn("Over the limit", self.files(lambda n: json.dumps({"queries": 3 + n}), 1, extra=["--max", "queries=10"]))
        self.assertIn("external calls grow", self.files(lambda n: json.dumps({"calls": n}), 1))

    def test_unreadable_input(self):
        self.assertIn("no SQL", self.files(lambda n: "please select an option\n", 2))
        self.files(lambda n: '{"queries": 0}', 2)
        self.files(lambda n: '{"queries": "many"}', 2)


class Rules(unittest.TestCase):
    def test_growth_names(self):
        import math
        sizes = [50, 150, 450, 1350]
        for want, f in {"constant": lambda n: 7, "log": lambda n: 3 + int(math.log2(n)) * 4, "linear": lambda n: 900 + 2 * n,
                        "n log n": lambda n: int(n * math.log2(n)), "quadratic": lambda n: n * n // 2 + 30 * n,
                        "worse than quadratic": lambda n: n ** 3, "levels off": lambda n: min(n, 100)}.items():
            for some in (sizes, sizes[1:]):
                if want in ("levels off", "log") and some != sizes:
                    continue
                self.assertEqual(growth.fit(some, [f(n) for n in some])[0], want)

    def test_estimate(self):
        self.assertAlmostEqual(growth.fit([10, 100, 1000], [21, 201, 2001])[1](10000), 20001, delta=1)

    def test_small_but_growing_is_not_constant(self):
        name, guess, _ = growth.fit([50, 150, 450, 1350], [568, 1536, 3789, 11366], *growth.ROW["memory"][1:])
        self.assertEqual(name, "linear")
        self.assertTrue(700e3 < guess(100000) < 950e3)
        self.assertEqual(growth.fit([50, 150, 450, 1350], [883, 883, 915, 915], *growth.ROW["memory"][1:])[0], "constant")

    def test_figures_and_durations(self):
        self.assertEqual([growth.big(v) for v in (1350, 911925, 40022222560, 999999)], ["1,350", "912,000", "40 billion", "1 million"])
        self.assertEqual([growth.duration(t) for t in (0.0123, 1, 45, 2400, 7300)], ["10ms", "1 second", "40 seconds", "40 minutes", "2 hours"])

    def test_projected_time(self):
        clock = {"sizes": [100, 1000, 10000], "times": [0.001, 0.01, 1.0], "power": 2.0}
        self.assertAlmostEqual(growth.project(clock, 100000), 100, delta=5)
        clock = {"sizes": [100, 1000, 10000], "times": [0.001, 0.01, 0.1], "power": 1.0}
        self.assertAlmostEqual(growth.project(clock, 100000), 1.0, delta=0.05)
        self.assertIsNone(growth.project(clock, 5000))

    def test_shape(self):
        for a, b in {"SELECT * FROM t1 WHERE a = 'it''s' AND b=-3.5;": "SELECT * FROM t1 WHERE a = ? AND b=?",
                     "select x from t where id in (1, 2,3)": "select x from t where id in (?, ...)",
                     "select x from t where id in (9)": "select x from t where id in (?, ...)",
                     "insert into t values (1,'a'), (2,'b')": "insert into t values (?, ...), ...",
                     "select a::int /* id=9 */ from t where b = %(b)s and c = :c": "select a::int from t where b = ? and c = ?"}.items():
            self.assertEqual(growth.shape(a), b)


PROBE = '\nimport json, os\ndef probe(out):\n    seen = {"env": os.path.exists(".env"), "example": os.path.exists(".env.example"), "vars": sorted(k for k in os.environ if k.startswith(("STRIPE", "DB_", "MY_", "PLAIN")))}\n    for name in ("data/keep.txt", "data/new.txt", "one.txt", "via.txt", "inner/in.txt"):\n        try:\n            with open(name, "w") as f: f.write("overwritten")\n        except OSError: pass\n    with open(out, "w") as f: json.dump(seen, f)\n    return 1\n'

HANG = 'import os, time\ndef hang():\n    open(os.environ["UP"], "w").write(str(os.getpid()))\n    time.sleep(60)\ndef needs(): return os.environ["PAY_TOKEN"]\n'


class Safety(Base):
    def outside(self):
        """Links that lead out of the project, links that stay in it, an env file, and a pipe."""
        out = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, str(out), True)
        (out / "keep.txt").write_text("real")
        root = self.d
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
        self.assertEqual((self.d / "store" / "in.txt").read_text(), "mine")
        self.assertIn("Left out 3 links that point outside the project: data, one.txt, via.txt", text)
        self.assertIn("may hold secrets: .env (", text)
        self.assertRegex(text, r"(?i)left out \d+ (variables )?that may be logins|not passed.*STRIPE_KEY")
        for secret in ("prod.example", "bob:pw", "hunter2"):
            self.assertNotIn(secret, text)
        self.assertEqual(seen, {"env": False, "example": True, "vars": ["PLAIN"]})

    def test_real_files_and_secrets_stay_out_of_reach(self):
        note = Path(tempfile.gettempdir(), "nobluff-note-" + self.d.name)
        self.addCleanup(lambda: note.exists() and note.unlink())
        (self.d / "probe.py").write_text(PROBE + "def many(xs): return [str(x) for x in xs]\n")
        text = f"import app, probe\ndef setup(n):\n    probe.probe({str(note)!r})\n    return list(range(n))\ndef run(items): return probe.many(items)\n"
        env = {**os.environ, "STRIPE_KEY": "sk", "DB_HOST": "prod.example", "MY_URL": "http://bob:pw@x.example/", "PLAIN": "1"}
        out = self.outside()
        for tracked in False, True:
            if tracked:  # git lists files behind a folder that has become a link
                (self.d / "data").unlink()
                (self.d / "data").mkdir()
                (self.d / "data" / "keep.txt").write_text("old")
                for a in ["init", "-q"], ["add", "."]:
                    subprocess.run(["git", *a], cwd=str(self.d), check=True)
                shutil.rmtree(str(self.d / "data"))
                (self.d / "data").symlink_to(out)
            with mock.patch.dict(os.environ, env):
                self.safe(out, self.scenario(text, code=0), json.loads(note.read_text()))
        with mock.patch.dict(os.environ, env):
            self.scenario(text, "--with-env-file", "--keep-env", "STRIPE_KEY", "--env", "MY_FLAG=2", "--sizes", 20, 60, 180, code=0)
            self.assertEqual(json.loads(note.read_text()), {"env": True, "example": True, "vars": ["MY_FLAG", "PLAIN", "STRIPE_KEY"]})
            self.assertIn("inside the project", self.scenario(text, "--data", "data", code=2))
        with open(str(self.d / "film"), "wb") as f:
            f.truncate(1 << 30)
        self.assertIn("(4 in all)", self.scenario(text, code=2))

    def stop(self, *cmd):
        """SIGTERM while project code runs: no copy and no process may be left."""
        box = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(box), True)
        (box / "t").mkdir()
        p = subprocess.Popen([sys.executable, str(GROWTH), *cmd], cwd=str(self.d), env={**os.environ, "TMPDIR": str(box / "t"), "UP": str(box / "up")}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
        (self.d / "hang.py").write_text(HANG)
        (self.d / "scale.py").write_text("import hang\ndef setup(n): hang.hang()\ndef run(s): pass\n")
        self.stop("scale.py")
        text = "import hang\ndef setup(n): return n\ndef run(n):\n    for i in range(n): str(i)\n    if n > 100: hang.needs()\n"
        with mock.patch.dict(os.environ, PAY_TOKEN="x"):
            self.assertIn("--env PAY_TOKEN=test", self.scenario(text, code=2))

    def test_submodules_and_ignored_files(self):
        lib = self.d / "lib"
        lib.mkdir()
        (lib / "part.py").write_text("def many(xs): return [str(x) for x in xs]\n")
        (self.d / ".gitignore").write_text("big\nout/\n")
        (self.d / "big").write_text("x")
        (self.d / "out").mkdir()
        (self.d / "out" / "y").write_text("x")
        for where in lib, self.d:
            for a in ["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]:
                subprocess.run(["git", "-c", "advice.addEmbeddedRepo=false", *a], cwd=str(where), check=True, stderr=subprocess.DEVNULL)
        text = "import os\nfrom lib import part\nassert (os.path.exists('big'), os.path.exists('out/y')) == (%s)\ndef setup(n): return list(range(n))\ndef run(s): return part.many(s)\n"
        self.scenario(text % "False, False", code=0)
        self.scenario(text % "False, True", "--data", "out/", "--sizes", 20, 60, 180, code=0)

    def test_project_python_is_found_or_asked_for(self):
        (self.d / "app.py").write_text(APP + "def many(xs): return [str(x) for x in xs]\n")
        text = "import os, app%s\nassert os.environ.get('WHICH') == %r\ndef setup(n): return list(range(n))\ndef run(items): return app.dedupe(items[:9]) + sum(1 for x in app.many(items))\n"
        self.assertIn("--python .venv/bin/python", self.scenario(text % (", not_there", ""), code=2))
        for folder in ".venv", "other":  # a stand-in: the real Python, behind the files that mark a virtual environment
            (self.d / folder / "bin").mkdir(parents=True)
            (self.d / folder / "pyvenv.cfg").write_text("")
            (self.d / folder / "bin" / "python").write_text(f"#!/bin/sh\nWHICH={folder} exec {sys.executable} \"$@\"\n")
            (self.d / folder / "bin" / "python").chmod(0o755)
        with mock.patch.dict(os.environ):
            os.environ.pop("VIRTUAL_ENV", None)
            if sys.prefix == sys.base_prefix:  # else the tests' own environment is used
                self.assertIn("Using ", self.scenario(text % ("", ".venv"), code=0))
            self.scenario(text % ("", "other"), "--python", "other/bin/python", "--sizes", 20, 60, 180, code=0)


if __name__ == "__main__":
    unittest.main()
