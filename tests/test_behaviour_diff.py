import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
SK = Path(__file__).resolve().parent.parent / "skills"
BEH = SK / "behaviour-diff/scripts/behave.py"
WEAK = "import unittest\nfrom app import grade\nclass T(unittest.TestCase):\n    def test_runs(self):\n        self.assertIsNotNone(grade(90))\n"
STRONG = "import unittest\nfrom app import grade\nclass T(unittest.TestCase):\n    def test_edges(self):\n        self.assertEqual([grade(x) for x in (49, 50, 51)], ['F', 'P', 'P'])\n"
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.fsync", GIT_CONFIG_VALUE_0="none")  # none of the user's own git setup

class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.d = Path(t.name) / "repo"; self.d.mkdir(); self.home = Path(t.name) / "home"; self.home.mkdir()
        self.w("app.py", "def grade(x):\n    return 'P' if x >= 50 else 'F'\n"); self.w("test_app.py", WEAK); self.commit("init", True)
    def w(self, f, s): (self.d / f).parent.mkdir(parents=True, exist_ok=True); (self.d / f).write_text(s)
    def sh(self, *a): return subprocess.run(a, cwd=self.d, check=True, capture_output=True)
    def commit(self, m, init=False):
        if init: self.sh("git", "init", "-q")
        self.sh("git", "add", "-A"); self.sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", m)
    def r(self, s, *a, code=0):
        p = subprocess.run([sys.executable, s, *map(str, a)], cwd=self.d, capture_output=True, text=True, env={**os.environ, "HOME": str(self.home)})
        self.assertEqual(p.returncode, code, p.stdout + p.stderr); return p.stdout + p.stderr

class Behave(Base):
    C = "import json\nfrom app import grade\nfor x in range(100):\n    print(json.dumps({'case': f'x={x}', 'out': grade(x)}))\n"
    MANY = ("import json, app\nfor n in sorted(k for k in dir(app) if k[0] == 'f'):\n    for x in range(1, 61):\n"
            "        try: r = {'out': getattr(app, n)(x)}\n        except Exception as e: r = {'error': f'{type(e).__name__}: {e}'}\n        print(json.dumps({'case': f'{n} x={x}', **r}))\n")
    def go(self, *a, code=0): return self.r(BEH, ".nobluff/c.py", "--old", "HEAD", *a, code=code)
    def pair(self, old, new, cases=None):
        self.w("app.py", old); self.commit("old"); self.w("app.py", new); self.w(".nobluff/c.py", cases or self.MANY)
    def test_same_and_changed(self):
        self.w(".nobluff/c.py", self.C)
        out = self.go(); self.assertIn("0 unexpected", out); self.assertIn("no tracked file differs", out)
        self.w("app.py", "def grade(x):\n    return 'P' if x > 50 else 'F'\n")
        out = self.go(code=1); self.assertIn("x=50", out); self.assertNotIn("similar", out); self.assertIn("1 unexpected", out)
        self.assertIn("1 intended", self.go("--expect", "^x=50$"))
    def test_unstable_and_cannot_check(self):
        self.w(".nobluff/c.py", "import json,time\nprint(json.dumps({'case':'t','out':time.time()}))\n")
        self.assertIn("1 unstable", self.go(code=1))
        self.w(".nobluff/c.py", "raise SystemError\n"); self.assertIn("crashed", self.go(code=2))
        self.w(".nobluff/c.py", self.C); self.assertIn("unknown version", self.r(BEH, ".nobluff/c.py", "--old", "nope", code=2))
        self.go("--expect", "(", code=2); self.go("--expect-change", "a=>b", "--expect", "x", code=2)
    def test_setup_and_same_error(self):
        self.w(".gitignore", "_v.py\n")
        src = "def f(x):\n    from _v import V\n    return x * V\n"
        self.pair(src, src + "# tidy\n"); self.w("_v.py", "V = 2\n"); self.commit("new")
        run = lambda *a, code: self.r(BEH, ".nobluff/c.py", "--old", "HEAD~1", "--new", "HEAD", *a, code=code)
        out = run(code=2); self.assertIn("NOT A VALID", out); self.assertIn("_v.py", out)
        self.assertIn("0 unexpected", run("--setup", 'cp "$NOBLUFF_REPO/_v.py" .', code=0))
        self.assertIn("--setup failed", run("--setup", "exit 3", code=2))
    def test_some_errors_and_paths_are_fine(self):
        self.pair("def f(x):\n    if x % 3: raise ValueError(f'bad {x}')\n    return __file__ + str(x)\n", "def f(x):\n    if x % 3: raise ValueError(f'bad {x}')\n    return __file__ + f'{x}'\n")
        out = self.go(); self.assertIn("0 unstable", out); self.assertNotIn("WARNING", out)
    def test_worst_first_and_short(self):
        noisy = "".join(f"def f{i}(x): return [x, 'took {{}} ms'.format(x + {{0}})]\n" for i in range(40))
        self.pair(noisy.replace("{0}", "0") + "def fz(x): return x\ndef fy(x): return x * 1.0\ndef fgone(x): return x\n",
                  noisy.replace("{0}", "1") + "def fz(x):\n    if x == 7: raise KeyError(x)\n    return x\ndef fy(x): return x * (100.0 if x == 9 else 1.0)\n")
        out = self.go("--json", ".nobluff/o.json", code=1); lines = out.splitlines()
        self.assertLess(len(lines), 61); self.assertIn("value became an error] fz x=7", lines[0]); self.assertIn("10x or more] fy x=9", lines[3])
        self.assertIn("digits only", out); self.assertIn("60 cases exist only on HEAD", out)
        d = json.loads((self.d / ".nobluff/o.json").read_text())
        self.assertEqual((sum(g["count"] for g in d["unexpected"]), len(d["only_old"]), d["exit"]), (2402, 60, 1))
    def test_expect_change(self):
        self.pair("def f(x): return x + 0.25\n", "def f(x): return round(x + 0.25, 1) if x != 5 else 525.0\n")
        self.assertIn("60 intended", self.go("--expect", "^f"))
        rule = ("--expect", "^f", "--expect-change", r"^(\d+)\.25$=>^\1\.[23]$")
        out = self.go(*rule, code=1); self.assertIn("1 unexpected differences, 59 intended", out); self.assertIn("f x=5", out)
        self.assertIn("60 unexpected", self.go("--expect", "^other", *rule[2:], code=1))
    def test_kinds(self):
        sys.path.insert(0, str(BEH.parent)); self.addCleanup(sys.path.remove, str(BEH.parent)); sys.dont_write_bytecode = True
        import behave
        for o, n, kind in (("1.5 MB", "1500 MB", "number changed 10x or more"), ("due 2024-01-02", "due 2024-01-03", "digits only"), ("$-5", "$5", "sign changed"), ("two files", "two items", "wording only"),
                           ([1, 2], [2, 1], "order changed"), ({"a": 1}, {"a": None}, "value became empty"), ({"a": [1, True]}, {"a": [2, False]}, "true/false flipped"), (1, "1", "different type or structure"),
                           ("ValueError: a", "TypeError: a", "different error type"), ({"error": "Bad: a"}, 3, "error became a value"), (0, 5, "number changed 10x or more"), (1, 1.0, "digits only"),
                           ("$20.00", "$0.00", "number became 0"), (20, 0, "number became 0"), (40, 20, "number changed"), ("fee 40", "fee 20", "number changed"), (0.25, 0.2, "digits only"), (0.4, 0, "digits only"), ("at 09:00", "at 00:00", "digits only"), (10**400, 0, "number became 0")):
            self.assertEqual(behave.compare(o, n)[0], kind, (o, n))
    def test_plain_inputs_first(self):
        self.pair("def fee(d): return f'{20 * int(d) if d < 8 else 40}.00'\n", "def fee(d):\n    if d < 0 or d != int(d): raise ValueError(d)\n    return f'{20 * (int(d) - 1) if d < 8 else 20 if d == 8 else 40}.00'\n",
                  self.MANY.replace("k[0] == 'f'", "k == 'fee'").replace("range(1, 61)", "[-6, 2.5, -1, 0.5, *range(1, 61)]"))
        lines = [l for l in self.go(code=1).splitlines() if l.startswith("[")]
        self.assertIn("[number became 0] fee x=1 ", lines[0]); self.assertIn("[number changed] fee x=2 ", lines[1]); self.assertIn("became an error", lines[-1]); self.assertIn("fee x=2.5", lines[-1])
    def test_old_tests(self):
        self.w("test_app.py", STRONG); self.commit("strong"); cmd = ("--old-tests", "test_app.py", "--test-cmd", f"{sys.executable} -m unittest -q test_app")
        self.assertIn("pass on HEAD and", self.r(BEH, "--old", "HEAD", *cmd))
        self.w("app.py", "def grade(x):\n    return 'P'\n"); self.w("test_app.py", "")
        self.assertIn("FAIL on working", self.r(BEH, "--old", "HEAD", *cmd, code=1)); self.assertEqual((self.d / "test_app.py").read_text(), "")
        self.assertIn("old code itself", self.r(BEH, "--old", "HEAD", *cmd[:3], "exit 1", code=2))
    def leaves(self):
        out = self.d.parent / "outside"; (out / "tests").mkdir(parents=True); (out / "tests/real.txt").write_text("mine"); return out
    def test_old_tests_never_reach_through_a_link(self):
        out = self.leaves(); self.w("pkg/tests/t.txt", "x"); self.commit("pkg"); subprocess.run(["rm", "-r", self.d / "pkg"], check=True)
        for target in (out, "../outside"):
            (self.d / "pkg").symlink_to(target)
            self.assertIn("must be inside the project", self.r(BEH, "--old", "HEAD", "--old-tests", "pkg/tests", "--test-cmd", "true", code=2))
            self.assertEqual([p.name for p in (out / "tests").iterdir()], ["real.txt"]); (self.d / "pkg").unlink()
        self.r(BEH, "--old", "HEAD", "--old-tests", "../x", "--test-cmd", "true", code=2)
    def test_links_in_copies(self):
        out = self.leaves(); self.w("real/v.txt", "keep"); (self.d / "data").symlink_to(out); (self.d / "inner").symlink_to(self.d / "real"); (self.d / "near").symlink_to("real/v.txt")
        self.commit("links")
        self.w(".nobluff/c.py", "import json, os, pathlib\nos.makedirs('data/tests', exist_ok=True)\nfor f in ('data/tests/real.txt', 'inner/v.txt'): pathlib.Path(f).write_text('changed')\n"
               "print(json.dumps({'case': 'near', 'out': pathlib.Path('near').read_text()}))\n")
        for new in ("working", "HEAD"):
            said = self.go("--new", new); self.assertIn("Left out 1 link that points outside the project: data", said); self.assertEqual(said.count("Left out 1 link"), 1)
            self.assertEqual(((out / "tests/real.txt").read_text(), (self.d / "real/v.txt").read_text()), ("mine", "keep"))
    def test_secrets_stay_out(self):
        self.w(".env", "K=1"); self.w(".env.example", "K="); self.commit("env"); os.mkfifo(self.d / "pipe")
        self.w(".nobluff/c.py", "import json, os\nprint(json.dumps({'case': 'seen', 'out': [os.path.exists('.env'), os.path.exists('.env.example'), os.environ.get('GITHUB_PAT'), os.environ.get('SVC')]}))\n")
        os.environ.update(GITHUB_PAT="ghp_zzz", SVC="amqp://u:hunter2@h"); self.addCleanup(lambda: [os.environ.pop(k) for k in ("GITHUB_PAT", "SVC")])
        see = lambda *a: (self.go("--json", ".nobluff/o.json", "--expect", "x", *a), json.loads((self.d / ".nobluff/o.json").read_text()))[0]
        out = see("--show-env"); self.assertIn("Left out files that may hold secrets: .env ", out); self.assertIn("GITHUB_PAT", out); self.assertNotIn("hunter2", out)
        probe = "test ! -e .env && test -e .env.example && test -z \"$GITHUB_PAT$SVC\""
        self.go("--setup", probe); self.go("--setup", probe, code=2, *("--with-env-file",)); self.go("--setup", probe, "--keep-env", "SVC", code=2); self.go("--setup", probe, "--env", "SVC=1", code=2)
    def test_size_and_report_path(self):
        self.w(".nobluff/c.py", self.C)
        self.w("big/a", ""); os.truncate(self.d / "big/a", 3 * 1024 ** 3)
        out = self.go(code=2); self.assertIn("3.0 GB", out); self.assertIn("--leave-out big", out)
        self.go("--leave-out", "big"); self.go("--leave-out", "/etc", code=2)
        self.go("--leave-out", "big", "--json", "app.py", code=2); self.assertIn("def grade", (self.d / "app.py").read_text())
    BILL = "def bill(n, tax=19): return {'currency': 'EUR', 'lines': [f'EUR {n}.00', f'fee EUR {n}'], 'tax': 19 * n}\n"
    BILLS = "import json\nfrom app import bill\nfor n in range(1, 61): print(json.dumps({'case': f'bill n={n}', 'out': bill(n)}))\n"
    def test_expected_change_must_explain_everything(self):
        rule = ("--expect", "^bill", "--expect-change", "EUR=>USD"); usd = self.BILL.replace("EUR", "USD")
        self.pair(self.BILL, usd, self.BILLS); self.assertIn("0 unexpected differences, 60 intended", self.go(*rule))
        self.w("app.py", usd.replace("19 * n", "19 * n if n % 2 else 21 * n")); out = self.go(*rule, "--json", ".nobluff/o.json", code=1)
        self.assertIn("30 unexpected differences, 30 intended", out); self.assertIn("at .tax", out); self.assertIn("changed: .tax 38 -> 42", out)
        self.w("app.py", usd.replace("fee USD", "fee  USD")); self.assertIn("60 unexpected", self.go(*rule, code=1))
        self.w("app.py", usd); self.assertIn("60 unexpected", self.go("--expect", "^other", *rule[2:], code=1))
        self.assertIn("0 unexpected", self.go(*rule[:2], "--expect-change", "^EUR$=>^USD$", "--expect-change", r"^(fee )?EUR (.*)$=>^\1USD \2$"))
        out = self.go(*rule[:2], "--expect-change", "^EUR 1$=>USD", code=1); self.assertIn("explained no difference. It is tried on each changed value, such as 'EUR'", out)
    def test_groups_follow_the_changed_fields(self):
        self.pair(self.BILL, "def bill(n): return {'currency': 'USD' if n % 3 else 'EUR', 'lines': [f'EUR {n}.00', f'fee EUR {n}'], 'tax': 19 * n if n % 2 else 23 * n}\n", self.BILLS)
        self.go("--json", ".nobluff/o.json", code=1); found = json.loads((self.d / ".nobluff/o.json").read_text())["unexpected"]
        self.assertEqual({(tuple(g["fields"]), g["count"]) for g in found}, {((".currency",), 20), ((".tax",), 10), ((".currency", ".tax"), 20)})
    def test_old_test_failures_are_named(self):
        self.w("test_app.py", "import unittest, app\nclass T(unittest.TestCase):\n    def test_one(self): self.assertEqual(app.grade(1), 'F')\n    def test_two(self): app.gone()\n    def test_three(self): app.gone()\n")
        self.w("app.py", "def gone(): pass\ndef grade(x): return 'F'\n"); self.commit("three"); self.w("app.py", "def grade(x): return 'P'\n" + "#\n" * 9)
        out = self.r(BEH, "--old", "HEAD", "--old-tests", str(self.d / "test_app.py"), "--test-cmd", f"{sys.executable} -m unittest -q test_app", code=1)
        for part in ("FAIL: test_one", "AssertionError: 'P' != 'F'", "ERROR: test_two", "ERROR: test_three", "AttributeError: module 'app' has no attribute 'gone'", "errors=2"): self.assertIn(part, out)
    def test_state_outside_the_copies_is_not_blamed_on_a_version(self):
        db = self.d.parent / "real.db"
        crash = f"import json, sqlite3\nc = sqlite3.connect({str(db)!r})\nc.execute('create table if not exists t(a unique)')\nc.execute('insert into t values (1)')\nc.commit()\nprint(json.dumps({{'case': 'a', 'out': 1}}))\n"
        self.w(".nobluff/c.py", crash)
        out = self.go(code=2); self.assertIn("UNIQUE constraint failed", out); self.assertIn("crashed on their second run", out); self.assertIn("says nothing about HEAD", out)
        self.assertIn("left by an earlier run", self.go(code=2)); db.unlink()
        self.w("t.py", crash); self.commit("t"); self.assertIn("could not check", self.r(BEH, "--old", "HEAD", "--old-tests", "t.py", "--test-cmd", f"{sys.executable} t.py", code=2))
    def test_a_missing_key_is_not_a_result(self):
        self.w("app.py", "import os\ndef grade(x): return os.environ['PAY_KEY'] and x\n"); self.commit("key"); os.environ["PAY_KEY"] = "x"; self.addCleanup(os.environ.pop, "PAY_KEY")
        self.w(".nobluff/c.py", self.C); self.assertIn("--env PAY_KEY=test", self.go(code=2)); self.go("--env", "PAY_KEY=test")
        self.w(".nobluff/c.py", self.C.replace("print(json", "try: grade(x)\n    except KeyError as e: print(json").replace("grade(x)})", "str(e) + str(x)})")); self.assertIn("NOT A VALID", self.go("--max-same-error", "100", code=2))
    def test_submodule_in_the_old_version(self):
        lib = self.d.parent / "lib"; lib.mkdir(); (lib / "lib.py").write_text("v = 5\n"); here, self.d = self.d, lib; self.commit("lib", True); self.d = here
        self.sh("git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "lib"); self.w("app.py", "from lib.lib import v\ndef grade(x): return v\n"); self.commit("sub")
        self.w(".nobluff/c.py", self.C); self.assertIn("0 unexpected", self.go())

if __name__ == "__main__": unittest.main()
