import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent.parent
PACK = HERE / "skills" / "flaky-hunt" / "scripts"
SCRIPT = (PACK if PACK.exists() else HERE / "scripts") / "flaky.py"


def have(module):
    return subprocess.run([sys.executable, "-c", f"import {module}"], stderr=subprocess.DEVNULL).returncode == 0


PYTEST = have("pytest")


class Together(unittest.TestSuite):
    """Two or three tests at a time, because each one waits for processes of its own."""
    ALONE = "test_short_budget"  # swaps the clock and the output of this process

    def run(self, result, debug=False):
        def one(test):
            r = unittest.TestResult()
            test.run(r)
            return r
        tests = list(self)
        with ThreadPoolExecutor(min(3, 1 + (os.cpu_count() or 1))) as pool:
            done = list(pool.map(one, [t for t in tests if self.ALONE not in t.id()]))
        for r in done + [one(t) for t in tests if self.ALONE in t.id()]:
            result.testsRun += r.testsRun
            for kind in ("failures", "errors", "skipped"):
                getattr(result, kind).extend(getattr(r, kind))
        return result


def load_tests(loader, suites, pattern):
    return Together(t for s in suites for t in s)


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name) / "proj"
        self.dir.mkdir()

    def write(self, name, body):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body))

    def flaky(self, *args, runs=3, env=None):
        out = Path(self.dir).parent / "out.json"
        if out.exists():
            out.unlink()
        r = subprocess.run([sys.executable, str(SCRIPT), "--runs", str(runs), "--vary", "1", "--confirm", "2", "--seeds", "5", "--json", str(out), *args], cwd=self.dir,
                           env={**os.environ, "VIRTUAL_ENV": "x", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", **(env or {})}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=400)
        self.text = r.stdout.decode() + r.stderr.decode()
        self.data = json.loads(out.read_text()) if out.exists() else None
        return r.returncode

    def one(self, name):
        got = [f for f in self.data["findings"] if name in f["test"]]
        self.assertEqual(len(got), 1, self.text)
        return got[0]


POLLUTED = """
    import unittest
    import app
    class Early(unittest.TestCase):
        def test_1(self): pass
        def test_2(self): self.assertEqual(app.MODE, "live")
    class Late(unittest.TestCase):
        def test_3(self): pass
        def test_4(self): app.MODE = "debug"
        def test_5(self): pass
"""


class Unittest(Base):
    def test_finds_the_polluting_test(self):
        self.write("app.py", "MODE = 'live'\n")
        self.write("test_app.py", POLLUTED)
        self.assertEqual(self.flaky("--runner", "unittest", "--only", "reverse,alone"), 1, self.text)
        f = self.one("test_2")
        self.assertIn("polluted", f["why"])
        self.assertEqual(f["caused_by"], ["test_app.Late.test_4"])
        self.assertIn("Green in the default order", f["detail"])
        self.assertIn("-m unittest test_app.Late.test_4 test_app.Early.test_2", f["reproduce"])
        self.assertTrue(f["reproduced"])
        self.assertEqual(len(self.data["findings"]), 1)
        cmd = f["reproduce"].replace("python3", sys.executable, 1)
        self.assertEqual(subprocess.run(cmd, shell=True, cwd=self.dir, stderr=subprocess.DEVNULL).returncode, 1)

    def test_tests_folder_without_init(self):
        self.write("tests/test_a.py", """
            import os, unittest
            class A(unittest.TestCase):
                def test_zone(self): self.assertNotEqual(os.environ.get("TZ"), "UTC")
        """)
        self.assertEqual(self.flaky("--runner", "unittest", "--only", "tz", env={"TZ": "Europe/Paris"}), 1, self.text)
        f = self.one("test_zone")
        self.assertEqual(f["why"], "time zone")
        self.assertIn("TZ=UTC PYTHONPATH=tests python3 -m unittest test_a.A.test_zone", f["reproduce"])
        self.assertEqual(self.data["tried"][0], "TZ=UTC")
        self.assertIn("Europe/Paris (UTC+0", self.text)

    def test_two_polluters_are_both_needed(self):
        self.write("app.py", "SEEN = []\n")
        self.write("test_a.py", "import app, unittest\nclass A(unittest.TestCase):\n"
                   + "".join(f"    def test_n{i}(self): {'app.SEEN.append(1)' if i in (1, 5) else 'pass'}\n" for i in range(7))
                   + "    def test_victim(self): self.assertLess(len(app.SEEN), 2)\n")
        self.assertEqual(self.flaky("--runner", "unittest", "--only", "alone"), 1, self.text)
        f = self.one("victim")
        self.assertEqual(f["caused_by"], ["test_a.A.test_n1", "test_a.A.test_n5"])
        self.assertTrue(f["reproduced"])
        self.assertTrue(f["red_in_default_order"])
        self.assertIn("Always red in the default order", f["detail"])

    def test_needs_an_earlier_test(self):
        self.write("app.py", "CACHE = {}\n")
        self.write("test_a.py", """
            import app, unittest
            class A(unittest.TestCase):
                def test_a_fill(self): app.CACHE["a"] = 1
                def test_b(self): pass
                def test_use(self): app.CACHE["a"]
        """)
        self.assertEqual(self.flaky("--runner", "unittest", "--only", "alone"), 1, self.text)
        f = self.one("test_use")
        self.assertIn("needs an earlier test", f["why"])
        self.assertEqual(f["caused_by"], ["test_a.A.test_a_fill"])

    def test_hash_seed_and_leftover_files(self):
        self.write("test_a.py", """
            import os, unittest
            class A(unittest.TestCase):
                def test_order(self): self.assertEqual(os.environ["PYTHONHASHSEED"], "0")
                def test_file(self): open("made.txt", "x").close()
        """)
        self.assertEqual(self.flaky("--runner", "unittest", "--only", "hash,leftover"), 1, self.text)
        f = self.one("test_order")
        self.assertIn("hash order", f["why"])
        self.assertIn("PYTHONHASHSEED=1 ", f["reproduce"])
        self.assertIn("4 of 5 seeds", f["detail"])
        self.assertIn("fix PYTHONHASHSEED=0", self.text)
        self.assertEqual(self.one("test_file")["why"], "leftover files")
        self.assertFalse((self.dir / "made.txt").exists())

    def test_same_offset_zone_is_skipped(self):
        self.write("test_a.py", "import unittest\nclass A(unittest.TestCase):\n    def test_a(self): pass\n")
        self.assertEqual(self.flaky("--runner", "unittest", "--only", "tz", env={"TZ": "Asia/Calcutta"}), 0, self.text)
        self.assertEqual(self.data["tried"], ["TZ=UTC", "TZ=Pacific/Kiritimati", "TZ=Pacific/Pago_Pago", "TZ=America/St_Johns"])

    def test_short_budget_gives_every_kind_a_turn_or_exits_two(self):
        self.write("test_a.py", "import unittest\nclass A(unittest.TestCase):\n" + "".join(f"    def test_{i}(self): pass\n" for i in range(12)))
        spec = importlib.util.spec_from_file_location("flaky_under_test", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out = self.dir.parent / "o.json"
        argv = ["flaky.py", "--root", str(self.dir), "--runner", "unittest", "--only", "reverse,random,hash,cwd,leftover,alone", "--json", str(out)]
        # Stand in for the clock: 0.6 is the share kept for the first normal runs, 0.85 for the first turn.
        for open_until, code in ({0.6, 0.85}, 0), ({0.6}, 2):
            text, err = io.StringIO(), io.StringIO()
            with mock.patch.object(mod.Lab, "room", lambda lab, share=1.0, need=0: share in open_until), mock.patch.object(sys, "argv", argv), \
                    contextlib.redirect_stdout(text), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
                mod.main()
            self.assertEqual(stop.exception.code, code, text.getvalue() + err.getvalue())
            data = json.loads(out.read_text())
            if code:
                self.assertIn("most kinds of variation never ran", data["verdict"])
                self.assertEqual(len(data["kinds_not_tried"]), 5)
            else:
                self.assertEqual(data["kinds_not_tried"], [])
                self.assertEqual(data["tried"], ["reversed order", "a second run in the same folder", "PYTHONHASHSEED=1", "another current directory", "5 tests alone"])
                self.assertIn("7 of 12 tests alone (out of time)", data["not_tried"])
                self.assertRegex(err.getvalue(), r"\[\d+s left\] first turn: 4 kinds")

    def test_process_death_names_the_test(self):
        self.write("test_a.py", """
            import os, unittest
            class A(unittest.TestCase):
                def test_a(self): pass
                def test_die(self):
                    if os.environ["PYTHONHASHSEED"] == "2": os._exit(3)
        """)
        self.assertEqual(self.flaky("--runner", "unittest", "--only", "hash"), 1, self.text)
        self.assertIn("died", self.one("test_die")["error"])

    def test_class_setup_failure_and_expected_failure(self):
        self.write("test_a.py", """
            import unittest
            class A(unittest.TestCase):
                @classmethod
                def setUpClass(cls): raise OSError("no database")
                def test_x(self): pass
            class B(unittest.TestCase):
                @unittest.expectedFailure
                def test_known(self): self.fail()
                def test_ok(self): pass
        """)
        self.assertEqual(self.flaky("--runner", "unittest", "--only", "reverse"), 1, self.text)
        self.assertEqual(self.one("test_x")["why"], "BROKEN")
        self.assertEqual(len(self.data["findings"]), 1)


@unittest.skipUnless(PYTEST, "pytest not installed")
class Pytest(Base):
    def test_random_is_not_blamed_on_order(self):
        # Fails on every second start, whatever the settings.
        self.write("test_a.py", """
            import pathlib
            def test_coin():
                p = pathlib.Path(%r); n = int(p.read_text()) if p.exists() else 0
                p.write_text(str(n + 1)); assert n %% 2 == 0
            def test_ok(): pass
        """ % str(self.dir.parent / "count"))
        self.assertEqual(self.flaky("--only", "reverse,random,alone"), 1, self.text)
        self.assertEqual(self.one("test_coin")["why"], "random or timing")
        self.assertEqual(len(self.data["findings"]), 1)

    def test_single_unrepeated_failure_blames_nothing(self):
        # Fails on the fourth start only: the first run after the three normal ones.
        self.write("test_a.py", """
            import pathlib
            def test_once():
                p = pathlib.Path(%r); n = int(p.read_text()) if p.exists() else 0
                p.write_text(str(n + 1)); assert n != 3
            def test_ok(): pass
        """ % str(self.dir.parent / "count"))
        self.assertEqual(self.flaky("--only", "reverse"), 1, self.text)
        self.assertEqual(self.one("test_once")["why"], "rare, cause not found")

    def test_always_failing_is_called_broken(self):
        self.write("test_a.py", "def test_no(): assert 1 == 2\ndef test_ok(): pass\n")
        self.assertEqual(self.flaky("--only", "reverse"), 1)
        self.assertIn("not flaky", self.one("test_no")["detail"])

    def test_clean_suite_and_files_untouched(self):
        self.write("src/app.py", "def f(): return 1\n")
        self.write("test_a.py", "import app, pytest\n@pytest.mark.parametrize('x', ['a b $ é'])\ndef test_p(x): assert app.f()\n"
                                "@pytest.mark.xfail\ndef test_x(): assert 0\n")
        before = sorted(str(p) for p in self.dir.rglob("*"))
        self.assertEqual(self.flaky(), 0, self.text)
        self.assertEqual(self.data["findings"], [])
        self.assertEqual(self.data["closer_look"], [])
        self.assertIn("rule of three", self.data["confidence"])
        self.assertIn("1 with no failure in 3 normal runs", self.text)
        self.assertNotIn("steady", self.text)
        self.assertRegex(self.data["verdict"], r"^None found, \d kinds? not tried")
        self.assertEqual(sorted(str(p) for p in self.dir.rglob("*")), before)

    def test_unsettled_result_still_has_a_command(self):
        self.write("data.txt", "x")
        self.write("sub dir/test_a.py", "def test_r(): open('data.txt').close()\n")
        self.assertEqual(self.flaky("--only", "cwd", "--confirm", "1"), 1, self.text)
        f = self.one("test_r")
        self.assertEqual(f["why"], "not settled")
        r = subprocess.run(f["reproduce"].replace("python3", sys.executable, 1), shell=True, cwd=self.dir, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, stdout=subprocess.PIPE)
        self.assertIn(b"FileNotFoundError", r.stdout)
        self.assertIn(b"1 failed", r.stdout)

    def test_relative_paths_are_only_a_note(self):
        self.write("data.txt", "x")
        self.write("test_a.py", "def test_r(): open('data.txt').close()\n")
        self.assertEqual(self.flaky("--only", "cwd"), 0, self.text)
        self.assertFalse(self.one("test_r")["counts_as_problem"])

    def test_module_fixture_is_not_an_order_problem(self):
        self.write("test_a.py", """
            import pytest
            @pytest.fixture(scope="module")
            def box(): return {"n": 1}
            def test_1(box): assert box["n"] == 1
            def test_2(box): assert box["n"] == 1
        """)
        self.write("test_b.py", "def test_3(): pass\n")
        self.assertEqual(self.flaky("--only", "reverse,random,alone"), 0, self.text)

    def test_rare_failure_one_call_deep_is_rerun(self):
        # Passes the first 3 starts, then fails now and then. Only the source shows the risk.
        self.write("app.py", """
            import pathlib, random
            def pick():
                p = pathlib.Path(%r); n = int(p.read_text()) if p.exists() else 0
                p.write_text(str(n + 1)); random.random(); return n
        """ % str(self.dir.parent / "count"))
        self.write("test_a.py", "import app\ndef test_pick(): assert app.pick() % 6 != 5\ndef test_ok(): pass\n")
        self.assertEqual(self.flaky("--only", "rerun", "--rerun", "5"), 1, self.text)
        f = self.one("test_pick")
        self.assertEqual(f["why"], "random or timing")
        self.assertIn("app.py", f["worth_a_look"][0])
        self.assertIn("for i in", f["reproduce"])

    def test_risky_code_that_never_fails_is_only_listed(self):
        self.write("test_a.py", """
            import random, time
            SEEN = []
            def test_wait(): time.sleep(0.001)
            def test_join(): ",".join({"a"})
            def test_shared(): SEEN.append(1)
            def test_seeded(): assert random.Random(4).random() < 1
            def test_sorted(): assert sorted({2, 1}) == [1, 2]
            def test_local(): seen = []; seen.append(1)
        """)
        self.assertEqual(self.flaky("--only", "rerun", "--rerun", "2"), 0, self.text)
        self.assertEqual({c["test"].split("::")[1]: c["kinds"] for c in self.data["closer_look"]},
                         {"test_wait": ["a fixed wait or time limit"], "test_join": ["set order"], "test_shared": ["shared module state"]})
        self.assertEqual({c["more_runs"] for c in self.data["closer_look"]}, {0, 2})
        self.assertEqual(len(self.data["rerun"]), 2)

    def test_deselected_tests_are_reported(self):
        self.write("pytest.ini", "[pytest]\naddopts = -m 'not stress'\nmarkers =\n    stress: slow races\n")
        self.write("test_a.py", "import os, pytest\ndef test_ok(): pass\n@pytest.mark.stress\n@pytest.mark.parametrize('n', range(30))\ndef test_race(n): assert n < 29\n")
        self.assertEqual(self.flaky("--only", "cwd"), 0, self.text)
        self.assertEqual((self.data["deselected"]["count"], self.data["deselected"]["markers"]), (30, {"stress": 30}))
        self.assertIn("-m pytest -m stress", self.data["deselected"]["command"])
        self.assertIn("30 deselected tests never run", self.data["verdict"])
        self.assertEqual(self.flaky("--only", "cwd", "--mark", "stress"), 1, self.text)
        self.assertIn("-m stress", self.one("test_race[29]")["reproduce"])

    def test_fakes_and_undone_changes_are_not_clues(self):
        self.write("test_a.py", """
            import os, time, pytest
            STATE = {}
            class FakeClock:
                def now(self): return time.time()
                def sleep(self, s): time.sleep(0)
            @pytest.fixture
            def lang():
                os.environ["L"] = "x"
                yield
                del os.environ["L"]
            def test_clock(): c = FakeClock(); c.sleep(5); c.now()
            def test_finally():
                os.environ["A"] = "1"
                try: pass
                finally: os.environ.pop("A")
            def test_patch(monkeypatch):
                monkeypatch.setenv("B", "1"); os.environ["B"] = "2"
            def test_inner(monkeypatch):
                monkeypatch.delenv("D", raising=False)
                def callback(on):
                    os.environ["D"] = "1" if on else "0"
                callback(True)
            def test_fixture(lang): pass
            def test_words(): "time.sleep(1) random.random()"
            def test_state(monkeypatch): monkeypatch.setitem(STATE, "a", 1); STATE["a"] = 2
            def test_left(): os.environ["C"] = "1"
        """)
        self.assertEqual(self.flaky("--only", "rerun", "--rerun", "0"), 0, self.text)
        self.assertEqual([c["test"] for c in self.data["closer_look"]], ["test_a.py::test_left"], self.text)

    def test_test_filter(self):
        self.write("test_a.py", "def test_no(): assert 0\ndef test_ok(): pass\n")
        self.assertEqual(self.flaky("--only", "reverse", "--test", "test_ok"), 0, self.text)
        self.assertEqual(self.flaky("--test", "nothing_like_this"), 2)

    @unittest.skipUnless(have("freezegun"), "freezegun not installed")
    def test_leap_day(self):
        self.write("test_a.py", "import datetime\ndef test_next_year():\n    d = datetime.date.today()\n    d.replace(year=d.year + 1)\ndef test_type(): assert datetime.datetime.__module__ == 'datetime'\n")
        self.assertEqual(self.flaky("--only", "date"), 1, self.text)
        self.assertEqual(self.one("test_next_year")["why"], "date")
        if not shutil.which("faketime"):  # freezegun swaps the class, which is not a date problem
            self.assertEqual(len(self.data["findings"]), 1, self.text)
            self.assertTrue(any("test_type" in m and "freezegun" in m for m in self.data["not_tried"]), self.text)

    def test_file_that_fails_to_load(self):
        self.write("test_a.py", "def test_ok(): pass\n")
        self.write("test_b.py", "import not_a_module\n")
        self.assertEqual(self.flaky("--only", "reverse"), 1, self.text)
        self.assertEqual(self.one("test_b")["why"], "BROKEN")


class Generic(Base):
    def test_seed_and_clean(self):
        self.assertEqual(self.flaky("--cmd", "test {seed} != 2"), 1, self.text)
        self.assertEqual([f["why"] for f in self.data["findings"]], ["order"])
        self.assertEqual(self.flaky("--cmd", "true", "--skip", "load"), 0, self.text)
        self.assertTrue(any("test order" in m for m in self.data["not_tried"]))

    def test_always_failing_and_missing_command(self):
        self.assertEqual(self.flaky("--cmd", "echo boom; false", "--only", "leftover"), 1)
        self.assertEqual(self.data["findings"][0]["why"], "BROKEN")
        self.assertEqual(self.flaky("--cmd", "no-such-tool-here"), 2)


class BadInput(Base):
    def test_command_that_runs_no_tests_is_not_fine(self):
        self.assertEqual(self.flaky("--cmd", "echo no tests ran in 0.01s"), 2, self.text)
        self.assertIn("ran no tests", self.text)

    def test_exit_two(self):
        self.assertEqual(self.flaky("--runner", "unittest"), 2)
        self.assertIn("no tests ran", self.text)
        self.assertEqual(self.flaky("missing.py"), 2)
        self.assertEqual(self.flaky("--only", "moon"), 2)
        self.assertEqual(self.flaky("--runs", "1"), 2)

    def test_hang_is_not_success(self):
        self.write("test_a.py", "import time, unittest\nclass A(unittest.TestCase):\n    def test_h(self): time.sleep(60)\n")
        self.assertEqual(self.flaky("--runner", "unittest", "--timeout", "2"), 2)
        self.assertIn("test_h", self.text)


class Safe(Base):
    def test_failure_that_names_a_left_out_variable_is_not_called_broken(self):
        self.write("test_a.py", "import os, unittest\nclass A(unittest.TestCase):\n    def test_a(self): os.environ['AA_PAY_KEY']\n")
        self.assertEqual(self.flaky("--runner", "unittest", "--only", "reverse", env={"AA_PAY_KEY": "hush"}), 2, self.text)
        self.assertIn("--env AA_PAY_KEY=test", self.text)

    def test_copies_cannot_reach_out_and_secrets_stay_behind(self):
        far = self.dir.parent / "far"
        far.mkdir()
        (self.dir / "data").symlink_to(far)
        (self.dir / "up").symlink_to("../far")
        self.write("real/in.txt", "kept")
        (self.dir / "near").symlink_to(self.dir / "real")
        os.mkfifo(self.dir / "pipe")
        self.write(".env", "SHOP_TOKEN=from-file")
        self.write("test_a.py", """
            import os, pathlib, unittest
            class A(unittest.TestCase):
                def test_a(self):
                    for d in ("data", "up"):
                        try: pathlib.Path(d, "hit").write_text("x")
                        except OSError: pass
                    self.assertTrue(os.path.exists("near/in.txt"))
                    pathlib.Path("near/made").write_text("x")
                    self.assertEqual([k for k in sorted(os.environ) if k.startswith("AA_")], ["AA_KEEP_TOKEN", "AA_PLAIN", "AA_SET_KEY"])
                    self.assertFalse(os.path.exists(".env"))
        """)
        given = {"AA_API_KEY": "hush-1", "AA_URL": "postgres://u:hush-2@db/x", "AA_KEEP_TOKEN": "a", "AA_PLAIN": "b"}
        code = self.flaky("--runner", "unittest", "--only", "leftover", "--keep-env", "AA_KEEP_TOKEN", "--env", "AA_SET_KEY=c", "--show-env", env=given)
        self.assertEqual(code, 0, self.text)
        self.assertEqual((list(far.iterdir()), [p.name for p in (self.dir / "real").iterdir()]), ([], ["in.txt"]))
        self.assertIn("Left out 2 links that point outside the project: data, up", self.text)
        self.assertIn("Left out files that may hold secrets: .env (", self.text)
        self.assertRegex(self.text, r"Not passed to the code being run: .*AA_API_KEY.*AA_URL")
        self.assertNotIn("hush", self.text)

    def test_stops_before_copying_or_writing_somewhere_wrong(self):
        self.write("test_a.py", "import unittest\nclass A(unittest.TestCase):\n    def test_a(self): pass\n")
        self.write("notes.txt", "mine")
        self.assertEqual(self.flaky("--json", "notes.txt"), 2, self.text)
        self.assertEqual((self.dir / "notes.txt").read_text(), "mine")
        far = self.dir.parent / "far"
        far.mkdir()
        (self.dir / ".nobluff").symlink_to(far)
        self.assertEqual(self.flaky("--json", ".nobluff/out.json"), 2, self.text)
        self.assertEqual(list(far.iterdir()), [])
        with open(self.dir / "huge.bin", "wb") as f:
            f.truncate(3 * 10**9)  # takes no room on disk
        self.assertEqual(self.flaky(), 2, self.text)
        self.assertRegex(self.text, r"GB.*huge\.bin.*--big")


if __name__ == "__main__":
    unittest.main()
