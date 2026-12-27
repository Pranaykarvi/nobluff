import contextlib
import importlib.util
import io
import json
import os
import re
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
PACK = HERE.parent / "skills" / "break-it"
SKILL = PACK if (PACK / "scripts").exists() else HERE.parent
SCRIPT = SKILL / "scripts" / "breakit.py"
PY = sys.executable
sys.dont_write_bytecode = True
loader = importlib.util.spec_from_file_location("breakit_controller", SCRIPT)
breakit = importlib.util.module_from_spec(loader)
loader.loader.exec_module(breakit)

CODE = '''
import os, time
def enc(xs): return ",".join(xs)
def dec(s): return s.split(",") if s else []
def good_enc(xs): return "".join(f"{len(x)}:{x}" for x in xs)
def good_dec(s):
    out = []
    while s:
        n, s = s.split(":", 1)
        out.append(s[:int(n)]); s = s[int(n):]
    return out
def first(s):
    return s.split()[0]
def age(n):
    if n < 0:
        raise ValueError("negative")
    return n
def spin(n):
    while n >= 700: time.sleep(.01)
    return n
def die(n):
    if n > 40: os._exit(3)
    return n
CALLS = []
def stateful(n):
    CALLS.append(n)
    if len(CALLS) == 30: raise RuntimeError("thirtieth call")
    return n
def writes(n):
    open("made.txt", "w").write(str(n))
    return n
'''
ADAPTER = '''
import json, sys
print("hello from the program")
def half(n):
    if n == 13: sys.exit(4)
    if n > 100: raise KeyError("big")
    return float("nan") if n == 50 else n // 2 * 2
for line in sys.stdin:
    q = json.loads(line)
    r = {"id": q["id"]}
    if not q.get("ping"):
        try:
            r["out"] = {"half": half, "same": lambda x: x}[q["fn"]](*q["args"])
            if r["out"] != r["out"]: r["out"] = {"$float": "NaN"}
        except Exception as e:
            r = {"id": q["id"], "error": type(e).__name__, "message": str(e)}
    print(json.dumps(r), flush=True)
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        (self.dir / ".nobluff").mkdir()
        (self.dir / "code_.py").write_text(CODE)

    def go(self, spec, *args, code=None, head="import breakit as b\nfrom code_ import *\n"):
        (self.dir / ".nobluff" / "spec.py").write_text(head + textwrap.dedent(spec))
        extra = [] if "--seed" in args or "--replay" in args else ["--seed", "7"]
        # In this process: starting Python for the controller each time would double the time of these tests.
        out, here = io.StringIO(), os.getcwd()
        os.chdir(str(self.dir))
        try:
            with mock.patch.object(sys, "argv", ["breakit.py", ".nobluff/spec.py", "--cases", "300", *extra, *args]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    got = breakit.cli()
                except SystemExit as e:
                    got = e.code
        finally:
            os.chdir(here)
        if code is not None:
            self.assertEqual(got, code, out.getvalue())
        return out.getvalue()


class Finds(Base):
    def test_round_trip_shrinks_and_test_can_be_pasted(self):
        out = self.go('b.round_trip("list round trip", b.lists(b.text()), enc, dec)', code=1)
        self.assertRegex(out, r"smallest input found: \[('', '|'')")
        self.assertIn("1 separate failures", out)
        self.assertIn("each run once and seen to fail", out)
        test = out.split("```python\n")[1].split("```")[0]
        f = self.dir / "pasted.py"
        f.write_text(test + "\ntest_list_round_trip()\n")
        run = lambda: subprocess.run([PY, str(f)], cwd=str(self.dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertIn("AssertionError", run().stdout)
        token = re.search(r"replay: (\S+)", out).group(1)
        self.assertIn("still fails", self.go('b.round_trip("list round trip", b.lists(b.text()), enc, dec)', "--replay", token, code=1))
        (self.dir / "code_.py").write_text(CODE + "\nenc, dec = good_enc, good_dec\n")
        self.assertEqual(run().returncode, 0)
        self.assertIn("now passes", self.go('b.round_trip("list round trip", b.lists(b.text()), enc, dec)', "--replay", token, code=0))

    def test_one_crash_in_two_properties_is_one_failure(self):
        out = self.go('''
            b.never_crashes("first a", b.text(), first)
            b.never_crashes("first b", b.lists(b.text()).map(" ".join), first)
            ''', code=1)
        self.assertIn("1 separate failures", out)
        self.assertIn("CRASH: IndexError", out)
        self.assertIn("smallest input found: ''", out)
        self.assertRegex(out, r"first a \(\d+ cases\), first b \(\d+ cases\)")

    def test_crash_hang_death_and_wrong_answer_are_told_apart(self):
        out = self.go('''
            b.never_crashes("spins", b.ints(0, 1500), spin)
            b.within("limit", b.ints(0, 100), age, hi=60)
            ''', "--timeout", "0.3", "--shrink-seconds", "0.3", "--cases", "25", code=1)
        out += self.go('b.never_crashes("dies", b.ints(0, 60), die)', "--cases", "20", code=1)
        self.assertIn("HANG", out)
        self.assertLess(int(re.search(r"HANG.*\n   smallest input found: (\d+)", out).group(1)), 1500)
        self.assertIn("exit code 3", out)
        self.assertIn("smallest input found: 41\n", out)
        self.assertIn("WRONG ANSWER: above the limit", out)
        self.assertIn("smallest input found: 61\n", out)
        self.assertEqual(out.count("def test_"), 3, out)

    def test_functions_from_a_loop_get_a_test(self):
        out = self.go('''
            from code_ import first as other
            def own(s): return first(s)
            for f in (first, own):
                b.never_crashes("loop " + f.__name__, b.just(None), f)
            def state(rule):
                b.never_crashes("in a function", b.just(None), rule, allow=[ValueError])
            state(dec if False else other)
            for g in (first,):
                b.never_crashes("in a lambda", b.just(""), lambda s: g(s))
            @b.prop(b.just(None))
            def out_is_text(s):
                f = first(s)
                assert f
            ''', code=1, head="import breakit as b\nfrom code_ import first\n")
        self.assertIn("from code_ import first\n", out)
        self.assertIn("first(value)", out)
        self.assertIn("the rule uses g, a loop variable", out)
        self.assertEqual(out.count("no test could be written"), 1, out)

    def test_numbers_in_text_shrink_to_the_fewest_digits(self):
        (self.dir / "code_.py").write_text("import re\ndef days(s):\n    m = re.fullmatch(r'(-?)(\\d+) s', s)\n    if m and int(m.group(2)) >= 86400 * 10 ** 4: raise OverflowError('too many')\n")
        out = self.go('b.never_crashes("big", b.near(["10000000000000 s", "\uff11234567890123 s"]), days)', code=1)
        self.assertIn("smallest input found: '900000000 s'\n", out)

    def test_project_python_is_found_or_asked_for(self):
        out = self.go("import not_there", code=2)
        self.assertIn("--python .venv/bin/python", out)
        self.assertIn(f"'not_there' can't be imported by {PY}", out)
        for folder in ".venv", "other":  # a stand-in: the real Python, behind the files that mark a virtual environment
            (self.dir / folder / "bin").mkdir(parents=True)
            (self.dir / folder / "pyvenv.cfg").write_text("")
            (self.dir / folder / "bin" / "python").write_text(f"#!/bin/sh\nWHICH={folder} exec {PY} \"$@\"\n")
            (self.dir / folder / "bin" / "python").chmod(0o755)
        spec = "import os\nassert os.environ.get('WHICH') == %r\nb.never_crashes('x', b.ints(0, 9), age)"
        with mock.patch.dict(os.environ):
            os.environ.pop("VIRTUAL_ENV", None)
            if sys.prefix == sys.base_prefix:  # else the tests' own environment is used
                self.assertIn("Using ", self.go(spec % ".venv", code=0))
            self.go(spec % "other", "--python", "other/bin/python", code=0)
            os.environ["VIRTUAL_ENV"] = str(self.dir / "other")
            if sys.prefix == sys.base_prefix:
                self.go(spec % "other", code=0)
        self.go(spec % "x", "--python", "no/such", code=2)

    def test_shrinking_keeps_the_same_failure(self):
        (self.dir / "code_.py").write_text("def f(n):\n    if n > 500: raise KeyError(n)\n    if n > 20: raise IndexError(n)\n    return n\n")
        out = self.go('b.never_crashes("two bugs", b.ints(0, 1000), f)', code=1)
        self.assertRegex(out, r"KeyError: 501.*\n   smallest input found: 501")
        self.assertRegex(out, r"IndexError: 21.*\n   smallest input found: 21")

    def test_other_rules(self):
        (self.dir / "code_.py").write_text(textwrap.dedent('''
            def uniq(xs):
                out = []
                for x in xs:
                    if not out or out[-1] != x: out.append(x)
                return out
            def grow(s): return s + "!"
            def sort_(xs): xs.sort(); return xs
            def lax(n): return n
            async def later(n): return n if n < 9 else 0
            '''))
        out = self.go('''
            b.same_as("unique", b.lists(b.ints()), uniq, lambda xs: list(dict.fromkeys(xs)))
            b.order_free("last", b.lists(b.ints()), lambda xs: xs[-1])
            b.idempotent("grow", b.text(), grow)
            b.keeps_input("sort", b.lists(b.ints()), sort_)
            b.rejects("negatives", b.ints(hi=-1), lax, error=ValueError)
            b.same_as("later", b.ints(0, 99), later, lambda n: n)
            @b.prop(b.lists(b.ints(), min=2, max=2))
            def ordered(xs):
                b.tag("pair")
                assert xs[0] <= xs[1]
                return xs
            ''', code=1)
        for want in ("[0, 1, 0]", "([0, 1], [1, 0])", "smallest input found: ''", "[1, 0]", "input found: -1\n", "input found: 9\n"):
            self.assertIn(want, out)
        self.assertIn("0 held, 7 broke", out)
        self.assertEqual(out.count("def test_"), 7, out)

    def test_failure_that_does_not_repeat_is_flagged(self):
        out = self.go('b.never_crashes("stateful", b.ints(), stateful)', code=1)
        self.assertIn("CHECK THIS", out)
        self.assertNotIn("Regression test", out)


    def test_big_numbers_shrink_to_short_round_ones(self):
        (self.dir / "code_.py").write_text("def big(n):\n    return float(n) * 0\ndef odd(n):\n    if n > 10**30: raise KeyError\ndef low(n):\n    if n < -2**64: raise IndexError\n")
        out = self.go('''
            b.never_crashes("big", b.ints(), big)
            b.never_crashes("odd", b.ints(), odd)
            b.never_crashes("low", b.ints(), low)
            ''', code=1)
        for want in ("2**1024 - 1\n", "10**30 + 1\n", "-2**64 - 1\n"):
            self.assertIn("smallest input found: " + want, out)
        self.assertEqual(out.count("def test_"), 3, out)

    def test_output_is_short_and_shared(self):
        out = self.go('''
            b.never_crashes("one", b.text(), first)
            b.round_trip("two", b.lists(b.text()), lambda xs: enc(xs), lambda s: dec(s))
            b.within("three", b.ints(0, 99), lambda n: age(n) + 1, hi=lambda n: n)
            @b.prop(b.ints(0, 99))
            def four(n):
                b.assume(n)
                assert b.run(age, n) < 50
            ''', code=1)
        self.assertEqual(out.count("from code_ import"), 1, out)
        self.assertIn("assert dec(packed) == value", out)
        self.assertIn("out = (age(value) + 1)", out)
        self.assertNotIn("lambda", out)
        self.assertLess(len(out.splitlines()), 95, out)

    def test_hints_at_a_shared_cause(self):
        spec = '''
            b.never_crashes("a", b.ints(0, 99), broken)
            b.within("b", b.ints(0, 99), age, hi=60)
            b.same_as("c", b.ints(0, 99), age, lambda n: min(n, 60))
            '''
        (self.dir / "code_.py").write_text(CODE + "\ndef broken(n):\n    return 1 // (n - 61)\n")
        self.assertRegex(self.go(spec, code=1), r"\n2 and 3 may share a cause \(age\)")


class CanFail(Base):
    def test_blind_property_is_caught(self):
        out = self.go('''
            b.within("blind", b.ints(0, 9), age, hi=10**9)
            b.round_trip("good", b.lists(b.text()), good_enc, good_dec)
            b.round_trip("bad code", b.lists(b.text()), enc, dec)
            b.never_crashes("crash", b.ints(0), age)
            b.rejects("invalid", b.ints(hi=-1), age, error=ValueError)
            b.order_free("order", b.lists(b.ints()), sorted)
            b.keeps_input("input", b.lists(b.ints(), min=1), sorted)
            @b.prop(b.ints(0, 9))
            def useless(n):
                out = age(n)
                assert n == n
            @b.prop(b.ints(0, 9))
            def useful(n):
                assert age(n) == n
            ''', "--can-fail", code=1)
        for want in ("good: notices", "bad code: already fails", "crash: notices", "invalid: notices", "order: notices answers that change", "input: notices", "useful: notices"):
            self.assertIn("yes  " + want, out)
        self.assertIn("NO   useless: misses", out)
        self.assertRegex(out, r"blind: notices empty answers; misses slightly wrong")

    def test_exit_codes(self):
        self.go('b.same_as("x", b.ints(0), age, lambda n: n)', "--can-fail", code=0)
        self.go('@b.prop(b.ints())\ndef x(n): assert n == n', "--can-fail", code=2)


class Quiet(Base):
    def test_no_assert_note_only_when_there_is_none(self):
        (self.dir / ".nobluff" / "helpers.py").write_text("def check(a, b):\n    assert a == b\n")
        out = self.go('''
            import helpers
            def same_age(n): inner(n)
            @b.prop(b.ints(0))
            def through_helper(n): same_age(n)
            @b.prop(b.ints(0))
            def through_module(n): helpers.check(age(n), n)
            def inner(n): assert age(n) == n
            ''', code=0)
        self.assertNotIn("no assert", out)
        out = self.go('@b.prop(b.ints(0))\ndef bare(n): age(n)', code=0)
        self.assertIn("no assert", out)

    def test_unrelated_failures_get_no_hint(self):
        out = self.go('''
            b.never_crashes("first", b.text(), first)
            b.within("limit", b.ints(0, 100), age, hi=60)
            ''', code=1)
        self.assertNotIn("may share", out)

    def test_clean_code_passes_and_seed_repeats(self):
        spec = '''
            b.round_trip("lists", b.lists(b.text()), good_enc, good_dec)
            b.never_crashes("age", b.ints(), age, allow=[ValueError])
            '''
        out = self.go(spec, code=0)
        self.assertIn("2 held, 0 broke", out)
        self.assertIn("not proof", out)
        self.assertEqual(out, self.go(spec, code=0))

    def test_no_false_alarm_for_nan_rounding_or_in_place_sort(self):
        self.go('''
            import json
            b.round_trip("floats", b.floats(nan=True, inf=True), json.dumps, json.loads)
            b.order_free("sum", b.lists(b.floats(-1e6, 1e6)), sum)
            b.idempotent("sort", b.lists(b.ints()), lambda xs: (xs.sort(), xs)[1])
            b.never_crashes("huge", b.just(5000), lambda n: 10 ** n)
            ''', code=0)

    def test_slow_case_is_not_a_hang(self):
        (self.dir / "code_.py").write_text("import os, time\ndef f(n):\n    if n and not os.path.exists('once'):\n        open('once', 'w').close(); time.sleep(1.2)\n    return n\n")
        out = self.go('b.never_crashes("slow", b.ints(), f)', "--timeout", "0.7", code=0)
        self.assertIn("finished on a second try", out)

    def test_project_is_not_touched(self):
        self.go('b.never_crashes("writes", b.ints(), writes)', code=0)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), [".nobluff", "code_.py"])

    def test_generators_respect_limits(self):
        self.go('''
            import datetime as dt
            @b.prop(b.ints(5, 9), b.text("xyz", min=2, max=4), b.floats(1, 2), b.dates(dt.date(2024, 2, 1), dt.date(2024, 3, 1)),
                    b.lists(b.ints(0, 9), min=3, max=5, unique=True), b.decimals(0, 1), b.nested(b.ints(), b.lists), b.json_values())
            def limits(i, t, f, d, u, m, n, j):
                assert 5 <= i <= 9 and 2 <= len(t) <= 4 and set(t) <= set("xyz") and 1 <= f <= 2
                assert dt.date(2024, 2, 1) <= d <= dt.date(2024, 3, 1) and 3 <= len(u) == len(set(u)) <= 5 and 0 <= m <= 1
                json.dumps(j)
                return i, t, f
            ''', code=0, head="import breakit as b\nimport json\n")

    def test_nasty_values_do_turn_up(self):
        seen = '''
            seen = set()
            @b.prop(b.text(), b.ints(), b.dates(), b.nested(b.ints(), b.lists))
            def look(s, i, d, n):
                assert s is not None
                deep = 0
                while isinstance(n, list) and n: n = n[0]; deep += 1
                for k, hit in {"empty": s == "", "space": s != "" and not s.strip(), "mark": "\\u0301" in s, "rtl": "\\u0645" in s, "emoji": "\\u200d" in s,
                          "long": len(s) > 1000, "zero": i == 0, "neg": i < 0, "huge": abs(i) > 2 ** 60, "leap": (d.month, d.day) == (2, 29),
                          "newyear": (d.month, d.day) == (1, 1), "deep": deep > 20}.items():
                    if hit: b.tag(k)
                if abs(i) >= 10 ** 400: b.tag("400 digits")
            '''
        out = self.go(seen, "--cases", "1500", code=0)
        tags = re.search(r"tags: (.*)", out).group(1)
        self.assertEqual(len(tags.split(", ")), 13, out)

    @unittest.skipIf(sys.version_info < (3, 9), "zoneinfo")
    def test_clock_changes(self):
        try:
            import zoneinfo
            zoneinfo.ZoneInfo("America/New_York")
        except Exception:
            self.skipTest("no time zone data")
        out = self.go('''
            import datetime as dt
            b.same_as("add a day", b.datetimes(zone="America/New_York"), lambda t: (t + dt.timedelta(days=1)).timestamp(), lambda t: t.timestamp() + 86400, tol=0)
            ''', code=1)
        self.assertIn("results differ", out)
        self.assertIn("seen to fail", out)


class CannotCheck(Base):
    def test_nothing_checked_is_never_a_pass(self):
        for spec, want in [
            ("", "no properties"),
            ("import nope", "did not load"),
            ("def (", "did not load"),
            ('b.never_crashes("x", b.text(), first, allow=[Exception])', "hides every crash"),
            ('b.never_crashes("x", b.ints(0, 10**9).filter(lambda n: n % 997 == 5), age)', "thrown away"),
            ('b.never_crashes("x", b.ints(hi=-1), age, allow=[ValueError])', "every input was refused"),
            ('b.never_crashes("x", (b.ints(), b.ints()), age)', "cannot take these arguments"),
            ('b.never_crashes("x", b.ints().map(lambda n: n.nope), age)', "generator raised AttributeError"),
            ('@b.prop(b.ints())\ndef x(n): assert age(abs(n)).nope', "inside the spec itself"),
            ('@b.prop(b.ints())\ndef x(n): pass', "calls no project function"),
            ('b.same_as("x", b.ints(), age, age)', "with itself"),
            ('b.never_crashes("x", b.ints(), b.command("no-such-program-here"))', "cannot start"),
            ('b.never_crashes("x", b.ints(), b.command(["true"]))', "before answering"),
        ]:
            with self.subTest(spec=spec):
                self.assertIn(want, self.go(spec, code=2))

    def test_docs_show_promises_and_not_code(self):
        (self.dir / "m.py").write_text('"""About m."""\ndef f(a, b=(1, 2),  # secret\n      *, c: int = 3) -> int:\n    """Adds.\n\n    Raises ValueError."""\n    return hidden\nclass K:\n    def go(self): return hidden\ndef _p(): pass\n')
        go = lambda *a: subprocess.run([PY, str(SCRIPT), "--docs", *a], cwd=str(self.dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        r = go("m.py")
        self.assertEqual(r.returncode, 2)
        for want in ("About m.", "def f(a, b=(1, 2), *, c: int = 3) -> int\n", "Raises ValueError.", "class K", "def go(self)", "(no docstring)"):
            self.assertIn(want, r.stdout)
        for no in ("hidden", "secret", "_p"):
            self.assertNotIn(no, r.stdout)
        self.assertIn("Python files only", go("m.js").stdout)

    def test_bad_arguments(self):
        self.go('b.never_crashes("x", b.ints(0), age)', "--only", "zzz", code=2)
        self.go('b.never_crashes("x", b.ints(0), age)', "--replay", "junk", code=2)
        out = self.go('b.never_crashes("x", b.ints(0), age)', "--sample", "3", code=2)
        self.assertIn("nothing was checked", out)
        r = subprocess.run([PY, str(SCRIPT), "missing.py"], cwd=str(self.dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(r.returncode, 2)


class OtherLanguages(Base):
    def test_command(self):
        (self.dir / ".nobluff" / "adapter.py").write_text(ADAPTER)
        out = self.go(f'''
            half = b.command([{PY!r}, ".nobluff/adapter.py"], fn="half")
            same = b.command([{PY!r}, ".nobluff/adapter.py"], fn="same")
            b.same_as("half", b.ints(0, 60), half, lambda n: n)
            b.never_crashes("listed", b.ints(14, 999), half, allow=["KeyError"])
            b.never_crashes("unlisted", b.ints(14, 999), half)
            b.round_trip("wire", b.lists(b.one_of(b.dates(), b.text(), b.floats(nan=True))), same, same)
            ''', code=1)
        self.assertIn("2 held, 2 broke", out)
        self.assertIn("CRASH: ProcessDied: the command exited with code 4", out)
        self.assertIn("CRASH: KeyError", out)
        self.assertIn("smallest input found: 101", out)
        self.assertRegex(out, r"WRONG ANSWER: code and simple version disagree: results differ\n   smallest input found: 1\n")
        self.assertEqual(out.count("def test_"), 3, out)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_node_adapter_from_the_reference(self):
        js = re.search(r"```js\n(.*?)```", (SKILL / "references" / "spec.md").read_text(encoding="utf-8"), re.S).group(1)
        (self.dir / ".nobluff" / "adapter.mjs").write_text(js.replace("../src/slug.js", "../slug.mjs"))
        (self.dir / "slug.mjs").write_text('export function slug(s) {\n  if ([...s].length > 3) return s.at(9).trim();\n  return s === "ab" ? NaN : s;\n}\n')
        out = self.go('''
            slug = b.command(["node", ".nobluff/adapter.mjs"], fn="slug")
            b.never_crashes("slug", b.text(), slug)
            b.same_as("short", b.pick(["a", "ab"]), slug, lambda s: s)
            ''', code=1)
        self.assertIn("CRASH: TypeError", out)
        self.assertIn("at slug.mjs:2", out)
        self.assertIn("smallest input found: 'aaaa'", out)
        self.assertIn("float('nan')", out)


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
        r = subprocess.run([PY, str(SCRIPT), ".nobluff/spec.py", "--cases", "3", *a], cwd=str(self.dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                           env={**os.environ, "STRIPE_KEY": "sk", "DB_HOST": "prod.example", "MY_URL": "http://bob:pw@x.example/", "PLAIN": "1"})
        self.assertEqual(r.returncode, code, r.stdout)
        return r.stdout

    def spec(self):
        self.note = Path(tempfile.gettempdir(), "nobluff-note-" + self.dir.name)
        self.addCleanup(lambda: self.note.exists() and self.note.unlink())
        (self.dir / "probe.py").write_text(PROBE)
        (self.dir / ".nobluff" / "spec.py").write_text(f"import breakit as b\nfrom probe import probe\nb.never_crashes('x', b.ints(), lambda n: probe({str(self.note)!r}) and n)\n")

    def test_real_files_and_secrets_stay_out_of_reach(self):
        out = self.outside()
        self.spec()
        self.safe(out, self.run_it(code=0), json.loads(self.note.read_text()))
        self.run_it("--with-env-file", "--keep-env", "STRIPE_KEY", "--env", "MY_FLAG=2", code=0)
        self.assertEqual(json.loads(self.note.read_text()), {"env": True, "example": True, "vars": ["MY_FLAG", "PLAIN", "STRIPE_KEY"]})

    def test_too_big_to_copy(self):
        self.spec()
        (self.dir / "media").mkdir()
        with open(str(self.dir / "media" / "film"), "wb") as f:
            f.truncate(3 << 30)
        text = self.run_it(code=2)
        self.assertIn("3.0 GB", text)
        self.assertIn("media", text)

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
        spec = self.dir / ".nobluff" / "spec.py"
        spec.write_text("import breakit as b, hang\nb.never_crashes('x', b.ints(), lambda n: hang.hang())\n")
        self.stop(".nobluff/spec.py", "--timeout", "50")
        spec.write_text("import breakit as b, hang\nb.never_crashes('x', b.ints(), lambda n: hang.needs())\n")
        with mock.patch.dict(os.environ, PAY_TOKEN="x"):
            self.assertIn("--env PAY_TOKEN=test", self.run_it(code=2))
            self.run_it("--env", "PAY_TOKEN=test", code=0)


if __name__ == "__main__":
    unittest.main()
