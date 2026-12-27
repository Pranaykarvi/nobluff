import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
PACK = HERE.parent / "skills" / "fix-proof" / "scripts"
SCRIPT = (PACK if PACK.exists() else HERE.parent / "scripts") / "fixproof.py"
PY = sys.executable
UNIT = f"{PY} -m unittest"
HAS_PYTEST = subprocess.run([PY, "-m", "pytest", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0

BUGGY = "def total(prices):\n    t = 0\n    for p in prices[1:]:\n        t += p\n    return t\n"
FIXED = BUGGY.replace("prices[1:]", "prices")
OLD_TEST = "import unittest\nfrom shop import total\nclass T(unittest.TestCase):\n    def test_empty(self):\n        self.assertEqual(total([]), 0)\n"
NEW_TEST = OLD_TEST + "    def test_first(self):\n        self.assertEqual(total([5, 1]), 6)\n"


class Together(unittest.TestSuite):
    """A few tests at a time, because each one waits for processes of its own."""

    def run(self, result, debug=False):
        def one(test):
            r = unittest.TestResult()
            test.run(r)
            return r
        with ThreadPoolExecutor(min(4, 1 + (os.cpu_count() or 1))) as pool:
            for r in pool.map(one, list(self)):
                result.testsRun += r.testsRun
                for kind in ("failures", "errors", "skipped"):
                    getattr(result, kind).extend(getattr(r, kind))
        return result


def load_tests(loader, suites, pattern):
    return Together(t for s in suites for t in s)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.git("init", "-q", "-b", "main")

    def git(self, *a):
        r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *a],
                           cwd=self.dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def write(self, files):
        for name, text in files.items():
            p = self.dir / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

    def commit(self, files, msg="change"):
        self.write(files)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def tool(self, *a, code=None, cwd=None, env=None):
        r = subprocess.run([PY, str(SCRIPT), *a], cwd=cwd or self.dir, env={**os.environ, **(env or {})},
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        if code is not None:
            self.assertEqual(r.returncode, code, r.stdout)
        return r.stdout

    def prove(self, code, *a, cmd=UNIT, suite=False, **k):
        return self.tool("prove", "--old", "HEAD", "--cmd", cmd, "--repeat", "1", *([] if suite else ["--no-suite"]), *a, code=code, **k)


class Unittest(Base):
    def setUp(self):
        super().setUp()
        self.commit({"shop.py": BUGGY, "tests/__init__.py": "", "tests/test_shop.py": OLD_TEST})

    def test_real_fix(self):
        self.write({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST})
        before = self.git("status", "--porcelain")
        out = self.prove(0, "--repeat", "2", suite=True)
        self.assertIn("test_first", out)
        self.assertIn("1 != 6", out)
        self.assertIn("The suite passes", out)
        self.assertIn("Shown for the cases in these tests only", out)
        self.assertNotIn("WARNING", out)
        self.assertEqual(before, self.git("status", "--porcelain"))
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)

    def test_fix_between_commits(self):
        self.commit({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST})
        self.write({"shop.py": BUGGY})
        self.tool("prove", "--old", "HEAD~1", "--new", "HEAD", "--cmd", UNIT, "--repeat", "1", "--no-suite", code=0)

    def test_test_that_misses_the_bug(self):
        self.write({"shop.py": FIXED, "tests/test_shop.py": OLD_TEST + "    def test_zero(self):\n        self.assertEqual(total([0, 1]), 1)\n"})
        out = self.prove(1)
        self.assertIn("NOT PROVEN", out)
        self.assertIn("New here: tests.test_shop.T.test_zero", out)
        self.assertEqual(out.count("on the old code too"), 1)

    def test_import_error_is_not_proof(self):
        self.write({"shop.py": FIXED + "def helper():\n    return 1\n", "tests/test_shop.py": NEW_TEST.replace("import total", "import total, helper")})
        out = self.prove(2)
        self.assertIn("COULD NOT TELL", out)
        self.assertIn("cannot import name 'helper'", out)
        self.assertIn("does not tell you whether the bug is fixed", out)

    def test_syntax_error_on_both(self):
        self.write({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST + "def (:\n"})
        self.assertIn("COULD NOT CHECK", self.prove(2))

    def test_missing_function_inside_test_is_not_proof(self):
        body = "import unittest, shop\nclass T(unittest.TestCase):\n    def test_new(self):\n        self.assertEqual(shop.grand_total([5]), 5)\n"
        self.write({"shop.py": FIXED + "grand_total = total\n", "tests/test_new.py": body})
        self.assertIn("the test stopped before checking", self.prove(2))

    def test_crash_in_project_code_is_proof(self):
        self.commit({"shop.py": "def first(x):\n    return x[0]\n", "tests/test_shop.py": ""})
        self.write({"shop.py": "def first(x):\n    return x[0] if x else None\n",
                    "tests/test_shop.py": "import unittest, shop\nclass T(unittest.TestCase):\n    def test_e(self):\n        self.assertIsNone(shop.first([]))\n"})
        self.assertIn("crash, check it is the bug", self.prove(0))
        self.assertIn("COULD NOT TELL", self.prove(2, "--expect", "KeyError"))
        self.prove(0, "--expect", "IndexError.*out of range")

    def test_still_failing(self):
        self.write({"shop.py": BUGGY + "# tidy\n", "tests/test_shop.py": NEW_TEST})
        out = self.prove(1)
        self.assertIn("NOT FIXED", out)
        self.assertIn("old: the same failure", out)
        self.write({"shop.py": BUGGY.replace("return t", "return t + 1")})
        out = self.prove(1)
        self.assertIn("old: a different failure: 1 != 6", out)
        self.assertIn("test_empty", out)
        self.assertIn("passed, so the change broke this", out)

    def test_fails_differently_or_newly_broken(self):
        self.write({"shop.py": BUGGY.replace("return t", "return t * 2"), "tests/test_shop.py": NEW_TEST})
        out = self.prove(1)
        self.assertIn("STILL FAILS, BUT DIFFERENTLY", out)
        self.assertNotIn("NOT FIXED", out)
        self.write({"shop.py": BUGGY.replace("t = 0", "t = 1"), "tests/test_shop.py": OLD_TEST + "# x\n"})
        self.assertIn("THE CHANGE BROKE SOMETHING", self.prove(1))

    def test_edited_expectation_is_shown(self):
        weak = OLD_TEST + "    def test_two(self):\n        self.assertEqual(total([5, 1]), 1)\n"
        self.commit({"tests/test_shop.py": weak})
        self.write({"shop.py": FIXED, "tests/test_shop.py": weak.replace("[5, 1]), 1", "[5, 1]), 6").replace("total([]), 0)", "total([]),\n            0)")})
        out = self.prove(0)
        self.assertIn("tests/test_shop.py: T.test_two\n      old: self.assertEqual(total([5, 1]), 1)\n      new: self.assertEqual(total([5, 1]), 6)", out)
        self.assertNotIn("T.test_empty\n      old", out)
        self.assertIn("Existing tests were edited", out)

    def test_unrelated_support_files_are_summarised(self):
        extra = {f"tests/p{i}/__init__.py": "" for i in range(9)}
        self.write({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST + "# uses rows.json\n", "tests/NOTES.md": "x", "tests/rows.json": "[]", **extra})
        out = self.prove(0)
        self.assertIn("with their helpers and data: tests/rows.json, 10 other changed files from test folders", out)
        self.assertNotIn("NOTES.md", out)

    def test_outside_test_file(self):
        self.commit({"shop.py": FIXED})
        with tempfile.TemporaryDirectory() as d:
            mine = Path(d, "test_issue.py")
            mine.write_text(NEW_TEST)
            out = self.tool("prove", "--old", "HEAD~1", "--cmd", UNIT, "--tests", str(mine), "--repeat", "1", "--no-suite", code=0)
            self.assertIn("as tests/test_issue.py", out)
            self.tool("prove", "--old", "HEAD~1", "--cmd", UNIT, "--tests", f"{mine}:checks/test_mine.py", "--repeat", "1", "--no-suite", code=0)
            shutil.copy(str(mine), d + "/test_shop.py")
            self.assertIn("already exists", self.prove(2, "--tests", d + "/test_shop.py"))
            self.assertIn("no such file", self.prove(2, "--tests", d + "/none.py:tests/none.py"))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_also_with_the_fixed_file(self):
        self.write({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST})
        self.assertIn("puts the fix itself", self.prove(2, "--also", "shop.py"))
        self.write({"other.py": "x = 1\n"})
        self.assertIn("WARNING: --also puts shop.py", self.prove(1, "--also", "shop.py"))

    def test_flaky_on_new(self):
        test = ("import os, unittest\nfrom shop import total\nclass T(unittest.TestCase):\n    def test_f(self):\n"
                "        self.assertEqual(total([5, 1]), 6)\n        self.assertEqual(os.environ['PYTHONHASHSEED'], '0')\n")
        self.write({"shop.py": FIXED, "tests/test_shop.py": test})
        self.assertIn("unstable on the new code", self.prove(1, "--repeat", "2"))

    def test_luck_on_old(self):
        test = ("import os, unittest\nfrom shop import total\nclass T(unittest.TestCase):\n    def test_f(self):\n"
                "        if os.environ['PYTHONHASHSEED'] == '1':\n            self.assertEqual(total([5, 1]), 6)\n")
        self.write({"shop.py": FIXED, "tests/test_shop.py": test})
        self.assertIn("only sometimes", self.prove(1, "--repeat", "2"))

    def test_suite_regression_and_old_failure(self):
        other = "import unittest, shop\nclass O(unittest.TestCase):\n    def test_known(self):\n        self.fail('known')\n"
        self.commit({"tests/test_other.py": other})
        self.write({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST})
        out = self.prove(0, "--suite", UNIT + " discover", suite=True)
        self.assertIn("was failing before the fix", out)
        self.commit({"shop.py": BUGGY, "tests/test_shop.py": OLD_TEST, "tests/test_other.py":
                     other.replace("self.fail('known')", "self.assertTrue(shop.LIMIT)"), "x.py": ""})
        self.commit({"shop.py": BUGGY + "LIMIT = 5\n"})
        self.write({"shop.py": FIXED + "LIMIT = 0\n", "tests/test_shop.py": NEW_TEST})
        out = self.prove(1, suite=True)
        self.assertIn("NEW FAILURE: tests.test_other.O.test_known", out)

    def test_hang_is_not_a_result(self):
        self.write({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST + "        import time; time.sleep(60)\n"})
        self.assertIn("took over 2s", self.prove(2, "--timeout", "2"))

    def test_bad_input(self):
        self.assertIn("no changed test files", self.prove(2))
        self.write({"tests/test_shop.py": NEW_TEST})
        self.assertIn("only tests", self.prove(2))
        self.assertIn("no such file", self.prove(2, "--tests", "nope.py"))
        self.tool("prove", "--old", "nope", "--cmd", UNIT, code=2)
        self.write({"shop.py": FIXED})
        self.prove(2, "--expect", "(")
        self.assertIn("no test results", self.prove(2, cmd="no-such-tool -m unittest"))
        self.tool(code=2)

    def test_outside_git(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("git repository", self.prove(2, cwd=d))

    def test_support_data_is_carried_over(self):
        test = ("import json, unittest\nfrom pathlib import Path\nfrom shop import total\nclass T(unittest.TestCase):\n    def test_d(self):\n"
                "        d = json.loads((Path(__file__).parent / 'data.json').read_text())\n        self.assertEqual(total(d), 6)\n")
        self.write({"shop.py": FIXED, "tests/test_shop.py": test, "tests/data.json": "[5, 1]"})
        self.assertIn("tests/data.json", self.prove(0))

    def test_exit_codes_need_a_reason(self):
        self.write({"shop.py": FIXED, ".nobluff/repro.py": "import shop\nn = shop.total([5, 1])\nprint('total', n)\nraise SystemExit(n != 6)\n"})
        args = ["--tests", ".nobluff/repro.py"]
        cmd = f"{PY} {{tests}}"
        out = self.prove(2, *args, cmd=cmd)
        self.assertIn("total 1", out)
        self.assertIn("NOT run", self.prove(0, *args, "--expect", "total 1$", cmd=cmd))
        self.write({"shop.py": FIXED + "y = 1\n", ".nobluff/repro.py": "from shop import y\n"})
        self.assertIn("could not run", self.prove(2, *args, "--expect", "y", cmd=cmd))


@unittest.skipUnless(HAS_PYTEST, "pytest not installed")
class Pytest(Base):
    CMD = f"{PY} -m pytest -q"

    def setUp(self):
        super().setUp()
        self.commit({"src/shop/__init__.py": BUGGY, "tests/test_a.py": "from shop import total\ndef test_empty():\n    assert total([]) == 0\n"})

    def test_real_fix_with_raises_and_params(self):
        self.write({"src/shop/__init__.py": FIXED.replace("    t = 0", "    if prices is None: raise ValueError('none')\n    t = 0"), "tests/test_b.py":
                    "import pytest\nfrom shop import total\n@pytest.mark.parametrize('p,w', [([5], 5), ([0], 0)])\ndef test_p(p, w):\n    assert total(p) == w\n"
                    "def test_none():\n    with pytest.raises(ValueError):\n        total(None)\n"})
        out = self.prove(0, cmd=self.CMD)
        self.assertIn("test_p[p0-5]", out)
        self.assertIn("test_none", out)
        self.assertIn("1 other test in these files passes on both versions", out)

    def test_missing_fixture_then_carried_conftest(self):
        test = "def test_f(cart):\n    from shop import total\n    assert total(cart) == 6\n"
        fixture = "import pytest\n@pytest.fixture\ndef cart():\n    return [5, 1]\n"
        self.write({"src/shop/__init__.py": FIXED, "tests/test_b.py": test, "tests/conftest.py": fixture})
        self.prove(0, cmd=self.CMD)
        (self.dir / "tests/conftest.py").unlink()
        self.write({"tests/test_b.py": test, "plug.py": fixture, "pytest.ini": "[pytest]\n"})
        out = self.prove(2, cmd=self.CMD + " $(test -f plug.py && echo -p plug)")
        self.assertIn("missing fixture", out)

    def test_failure_lines_are_short_and_whole(self):
        self.write({"src/shop/__init__.py": BUGGY + "\nclass Cart:\n    ok = False\n", "tests/test_b.py":
                    "from shop import total, Cart\ndef test_msg():\n    assert total([1600, 6400]) == 8000, 'body: ' + str([{'id': n, 'name': 'x' * 9} for n in range(60)])\n"
                    "def test_bool():\n    assert Cart().ok\ndef test_list():\n    assert list(range(90)) == list(range(80)) + [0] * 10\n"})
        out = self.prove(1, cmd=self.CMD)
        self.assertIn("new: assert 6400 == 8000  (body: [...])", out)
        self.assertIn("where False = <shop.Cart object>.ok", out)
        self.assertIn("...], At index 80 diff: 80 != 0", out)
        self.assertNotIn("0x", out)
        self.assertNotIn("/fixproof-", out)

    def test_stop_on_first_failure_config_is_overridden(self):
        self.commit({"pytest.ini": "[pytest]\naddopts = -x\n"})
        self.write({"src/shop/__init__.py": FIXED, "tests/test_b.py":
                    "from shop import total\ndef test_1():\n    assert total([1]) == 1\ndef test_2():\n    assert total([2]) == 2\n"})
        self.assertIn("SHOWN by 2 test(s)", self.prove(0, cmd=self.CMD))

    def test_from_subfolder(self):
        self.commit({"api/shop2.py": BUGGY})
        self.write({"api/shop2.py": FIXED, "api/test_c.py": "from shop2 import total\ndef test_c():\n    assert total([3]) == 3\n"})
        self.prove(0, cmd=self.CMD, cwd=self.dir / "api")

    def test_live_import_is_refused(self):
        self.commit({"packages/x/lib/shopx.py": BUGGY})
        self.write({"packages/x/lib/shopx.py": FIXED, "tests/test_c.py":
                    f"import sys\nsys.path.append({str(self.dir / 'packages/x/lib')!r})\nfrom shopx import total\ndef test_c():\n    assert total([3]) == 3\n"})
        self.assertIn("live code", self.prove(2, cmd=self.CMD))
        self.prove(0, "--path", "packages/x/lib", cmd=self.CMD)

    def test_new_data_file_read_by_project_is_not_proof(self):
        load = "def load(p):\n    return sum(map(int, open(p).read().split()))\n"
        self.commit({"src/shop/__init__.py": load})
        self.write({"src/shop/__init__.py": load + "\n", "samples/new.txt": "1 2", "tests/test_b.py":
                    "from shop import load\ndef test_l():\n    assert load('samples/new.txt') == 3\n"})
        self.assertIn("add it with --also", self.prove(2, cmd=self.CMD))
        self.assertIn("NOT PROVEN", self.prove(1, "--also", "samples/new.txt", cmd=self.CMD))


class JavaScriptFormat(Base):
    def test_edited_test_is_shown(self):
        old = "test('a', () => {\n  expect(f(1)).toBe(2)\n})\nit.each([1])('b', x => {\n  expect(x).toBe(1)\n})\n"
        self.commit({"f.js": "1", "f.test.js": old})
        self.write({"f.js": "2", "f.test.js": old.replace("toBe(1)", "toBe(3)").replace("toBe(2)", "toBe( 2 )")})
        out = self.tool("prove", "--old", "HEAD", "--cmd", f"{PY} -c pass", "--no-suite", "--repeat", "1", "--expect", "x")
        self.assertIn("f.test.js: 'b'\n      old: expect(x).toBe(1)\n      new: expect(x).toBe(3)", out)
        self.assertNotIn("f.test.js: 'a'", out)

    def test_jest_report(self):
        fake = '''import json, os, sys
out = [a.split("=", 1)[1] for a in sys.argv if a.startswith("--outputFile=")][0]
old = "slice" in open("shop.js").read()
here = os.path.realpath(".")
def case(name, msg):
    return {"fullName": name, "status": "failed" if old and msg else "passed", "failureMessages": [msg] if old and msg else []}
json.dump({"testResults": [{"name": here + "/shop.test.js", "status": "failed" if old else "passed", "message": "", "assertionResults": [
    case("adds", "Error: expect(received).toBe(expected)\\n    at Object.<anonymous> (" + here + "/shop.test.js:3:1)"),
    case("newer", "TypeError: shop.newer is not a function\\n    at Object.<anonymous> (" + here + "/shop.test.js:9:1)"),
    case("same", "")]}]}, open(out, "w"))
'''
        self.commit({"shop.js": "x.slice(1)", "jest.py": fake})
        self.write({"shop.js": "x", "shop.test.js": "test"})
        out = self.prove(0, cmd=f"{PY} jest.py")
        self.assertIn("SHOWN by 1 test(s)", out)
        self.assertIn("shop.newer is not a function", out)


@unittest.skipUnless(shutil.which("go"), "go not installed")
class Go(Base):
    ENV = {"GOFLAGS": "-mod=mod", "GOPROXY": "off", "GOTOOLCHAIN": "local"}

    def test_go(self):
        code = "package shop\n\nfunc Total(p []int) int {\n\tt := 0\n\tfor _, x := range p[1:] {\n\t\tt += x\n\t}\n\treturn t\n}\n"
        test = ('package shop\n\nimport "testing"\n\nfunc TestFirst(t *testing.T) {\n\tif g := Total([]int{5, 1}); g != 6 {\n\t\tt.Errorf("got %d", g)\n\t}\n}\n'
                'func TestNil(t *testing.T) {\n\tif Total(nil) != 0 {\n\t\tt.Fatal("x")\n\t}\n}\n')
        self.commit({"go.mod": "module example.com/shop\n\ngo 1.18\n", "shop.go": code})
        self.write({"shop.go": code.replace("p[1:]", "p"), "shop_test.go": test})
        out = self.prove(0, cmd="go test ./...", env=self.ENV)
        self.assertIn("got 1", out)
        self.assertIn("panic: runtime error", out)
        self.write({"shop.go": code.replace("p[1:]", "p") + "func New() {}\n", "shop_test.go": test + "func TestN(t *testing.T) { New() }\n"})
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(str(self.dir / "shop_test.go"), d + "/issue_test.go")
            self.assertIn("which package", self.prove(2, "--tests", d + "/issue_test.go", cmd="go test ./...", env=self.ENV))
        self.assertIn("undefined: New", self.prove(2, cmd="go test ./...", env=self.ENV))


class Bisect(Base):
    def history(self, broken=()):
        """Ten commits; the bug arrives in commit 6. Commits in `broken` can't be imported."""
        self.shas = []
        for i in range(10):
            text = f"V = {i}\n" + (BUGGY if i >= 6 else FIXED)
            self.shas.append(self.commit({"shop.py": ("import nope_missing\n" if i in broken else "") + text}, f"step {i}"))

    def find(self, code, *a, cmd):
        return self.tool("bisect", "--good", self.shas[0], "--cmd", cmd, *a, code=code)

    CHECK = "from shop import total\nassert total([5, 1]) == 6\n"

    def test_finds_commit_past_unrunnable_ones(self):
        self.history(broken=(3, 4, 8))
        self.write({"check.py": self.CHECK})
        refs = self.git("for-each-ref")
        out = self.find(0, "--also", "check.py", cmd=f"{PY} check.py")
        self.assertIn("FIRST BAD COMMIT\n" + self.shas[6], out)
        self.assertIn("skip", out)
        self.assertEqual(refs, self.git("for-each-ref"))
        self.assertFalse((self.dir / ".git/BISECT_LOG").exists())

    def test_git_that_quotes_bad(self):
        """Newer versions of git say: is the first 'bad' commit."""
        self.history()
        self.write({"check.py": self.CHECK})
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d, "git")
            real = shutil.which("git")
            fake.write_text(f"""#!/bin/sh
case "$*" in *bisect*) ;; *) exec '{real}' "$@";; esac
out=$('{real}' "$@"); code=$?
echo "$out" | sed "s/is the first bad commit/is the first 'bad' commit/"
exit $code
""")
            fake.chmod(0o755)
            r = subprocess.run([PY, str(SCRIPT), "bisect", "--good", self.shas[0], "--cmd", f"{PY} check.py", "--also", "check.py"], cwd=self.dir,
                               env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("FIRST BAD COMMIT\n" + self.shas[6], r.stdout)

    def test_unrunnable_neighbour_gives_a_range(self):
        self.history(broken=(5, 6))
        self.write({"check.py": self.CHECK})
        out = self.find(2, "--also", "check.py", cmd=f"{PY} check.py")
        self.assertIn("one of these", out)
        for i in (5, 6, 7):
            self.assertIn(f"step {i}", out.split("one of these")[1])
        self.assertNotIn("step 4", out.split("one of these")[1])

    def test_with_test_file(self):
        self.history(broken=(4,))
        self.write({"test_shop.py": NEW_TEST})
        with tempfile.TemporaryDirectory() as d:
            shutil.move(str(self.dir / "test_shop.py"), d)
            out = self.find(0, "--tests", d + "/test_shop.py", cmd=UNIT)
        self.assertIn("FIRST BAD COMMIT\n" + self.shas[6], out)

    def test_wrong_ends(self):
        self.history()
        self.write({"check.py": self.CHECK, "ok.py": ""})
        self.assertIn("--bad commit is not bad", self.find(2, "--also", "ok.py", cmd=f"{PY} ok.py"))
        out = self.tool("bisect", "--good", self.shas[7], "--also", "check.py", "--cmd", f"{PY} check.py", code=2)
        self.assertIn("--good commit is not good", out)


class FieldTrials(Base):
    """Things that misled people on real projects."""

    def test_partly_fixed_lists_both_kinds(self):
        test = NEW_TEST + "    def test_none(self):\n        self.assertEqual(total(None), 0)\n"
        self.commit({"shop.py": BUGGY.replace("t = 0", "t = 0\n    len(prices)"), "tests/__init__.py": ""})
        self.write({"shop.py": FIXED.replace("t = 0", "t = 0\n    len(prices)"), "tests/test_shop.py": test})
        out = self.prove(1)
        self.assertIn("PARTLY FIXED: 1 test(s) went from failing to passing, 1 still fail(s)", out)
        now, both = out.split("Now passing:")[1].split("Failing on both versions:")
        self.assertIn("test_first", now)
        self.assertIn("1 != 6", now)
        self.assertIn("test_none", both)
        self.assertNotIn("test_empty", now + both)
        self.assertNotIn("\nNOT FIXED", out)

    def test_left_out_file_is_not_blamed_on_the_project(self):
        key = "-----BEGIN " + "PRIVATE KEY-----\nx\n"
        use = ("import unittest\nclass C(unittest.TestCase):\n    def test_cert(self):\n        open('conf/server.key').close()\n"
               "    def test_other(self):\n        open('conf/other.txt').close()\n")
        self.commit({"shop.py": BUGGY, "tests/__init__.py": "", "tests/test_shop.py": OLD_TEST, "tests/test_cert.py": use, "conf/server.key": key})
        self.write({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST})
        out = self.prove(2, suite=True)
        self.assertRegex(out, r"NOT CHECKED: \S*test_cert\n +needs conf/server.key, which this script left out")
        self.assertRegex(out, r"was failing before the fix: \S*test_other")
        self.assertIn("Run again with --keep-file conf/server.key.", out)
        out = self.prove(0, "--keep-file", "conf/server.key", suite=True)
        self.assertNotIn("test_cert\n", out)

    @unittest.skipUnless(HAS_PYTEST, "pytest not installed")
    def test_old_parametrised_tests_are_not_new(self):
        old = "import pytest\nfrom shop import total\n@pytest.mark.parametrize('x', ['8.8.8.8.8', 'a/b', 'c d'])\ndef test_invalid(x):\n    assert x\n"
        self.commit({"shop.py": BUGGY, "test_shop.py": old})
        self.write({"shop.py": FIXED, "test_shop.py": old + "def test_added():\n    assert total([]) == 0\ndef test_bug():\n    assert total([5]) == 5\n"})
        out = self.prove(0, cmd=f"{PY} -m pytest")
        self.assertIn("New here: test_shop.py::test_added.", out)

    @unittest.skipUnless(HAS_PYTEST, "pytest not installed")
    def test_parameter_that_holds_the_folder_of_the_copy(self):
        self.commit({"shop.py": BUGGY})
        self.write({"shop.py": FIXED, "test_shop.py": "import pytest\nfrom shop import total\n@pytest.mark.parametrize('x', [__file__])\ndef test_p(x):\n    assert total([5]) == 5\n"})
        self.assertIn("SHOWN by 1", self.prove(0, cmd=f"{PY} -m pytest"))

    def test_added_lines_are_not_edits(self):
        block = "describe('%s', () => {\n  it('works', () => {\n    const app = make('%s')\n    expect(app.go()).toBe(1)\n  })\n"
        end = "})\n\n"
        js = block % ("one", "one") + end + block % ("two", "two") + end
        added = block % ("one", "one") + "\n  it('is new', () => {\n    const app = make('x')\n    expect(app.go()).toBe(2)\n  })\n" + end + block % ("zero", "zero") + end + block % ("two", "two") + end
        self.commit({"f.js": "1", "f.test.js": js + "// last\n", "shop.py": BUGGY, "test_shop.py": OLD_TEST})
        self.write({"f.js": "2", "f.test.js": added + "// changed\n"})  # one line outside the tests is edited
        out = self.tool("prove", "--old", "HEAD", "--cmd", f"{PY} -c pass", "--no-suite", "--repeat", "1", "--expect", "x")
        self.assertNotIn("were edited", out)

    def test_edits_are_only_shown_for_tests_that_run(self):
        self.commit({"shop.py": BUGGY, "test_shop.py": OLD_TEST})
        self.write({"shop.py": FIXED, "test_shop.py": OLD_TEST.replace("total([]), 0", "total([]), 0.0")})
        with tempfile.TemporaryDirectory() as d:
            mine = Path(d, "test_mine.py")
            mine.write_text(NEW_TEST)
            out = self.prove(0, "--tests", str(mine))
            self.assertNotIn("were edited", out)
            self.assertNotIn("edited; see the warning", out)
            self.assertIn("existing tests that this change edits", self.prove(0, "--tests", str(mine), suite=True))

    VP = f"""#!{PY}
import json, os, sys
args = sys.argv[1:]
if args[0] == "vp": args = args[1:]
if args.count("--run") > 1:
    print("file:///x/cac.js:592")
    print("Error: Expected a single value for option \\"--run\\", received [true, true]")
    print("\\n".join("    at parse (file:///x/cac.js:%d:9)" % i for i in range(9)) + "\\n\\nNode.js v22.0.0")
    sys.exit(1)
old = "slice" in open("shop.js").read()
print(" RUN  v5.0.1 /x\\n\\nstderr | Cannot find module 'x', as this test wants\\n Test Files  1 " + ("failed" if old else "passed") + " (1)")
print("      Tests  4 passed (4)")
for a in args:
    if a.startswith("--outputFile="):
        json.dump({{"testResults": [{{"name": os.path.realpath("shop.test.js"), "status": "x", "assertionResults": [{{"fullName": "shop adds", "title": "adds",
            "status": "failed" if old else "passed", "failureMessages": ["AssertionError: expected 1 to be 6"] if old else []}}]}}]}}, open(a[13:], "w"))
sys.exit(old)
"""

    def vite(self, script="vp test --run"):
        self.commit({"shop.js": "x.slice(1)", "package.json": json.dumps({"scripts": {"test": "tsc && npm run unit", "unit": script}})})
        self.write({"shop.js": "x", "shop.test.js": "it('adds', () => {})"})
        tools = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tools, True)
        for n in ("vp", "npx", "hidden"):
            (tools / n).write_text(self.VP)
            (tools / n).chmod(0o755)
        (tools / "npm").write_text("#!/bin/sh\nshift\n[ \"$1\" = -- ] && shift\nexec vp test --run \"$@\"\n")
        (tools / "npm").chmod(0o755)
        return {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}

    def test_vitest_behind_wrappers_and_scripts(self):
        env = self.vite()
        for cmd in ("npx vp test --run", "npm test"):
            out = self.prove(0, cmd=cmd, env=env)
            self.assertIn("reading results as: vitest", out, cmd)
            self.assertIn("expected 1 to be 6", out, cmd)
        out = self.prove(2, cmd="hidden go", env=env)
        self.assertIn("Run again with --kind vitest", out)
        self.assertNotIn("do not run on the new code either", out)
        self.assertIn("SHOWN", self.prove(0, "--kind", "vitest", cmd="hidden go --run", env=env))

    def test_message_of_the_tool_is_shown(self):
        out = self.prove(2, "--kind", "vitest", cmd="hidden go --run --run", env=self.vite())
        self.assertIn('The tool said: Error: Expected a single value for option "--run"', out)

    def test_progress_comes_out_while_it_works(self):
        self.commit({"shop.py": BUGGY, "test_shop.py": OLD_TEST})
        self.write({"shop.py": FIXED, "test_shop.py": NEW_TEST})
        out = self.prove(0, suite=True)
        for text in ("copying both versions", "new tests on the new code, run 1 of 1", "new tests on the old code, run 1 of 1", "whole suite on the new code"):
            self.assertRegex(out, r"(?m)^\[\d+m\d\ds\] " + text)
        self.assertLess(out.index("Fails on the old code"), out.index("whole suite on the new code"))


class SuiteThatNeverRan(Base):
    def setUp(self):
        super().setUp()
        self.commit({"shop.py": BUGGY, "tests/__init__.py": "", "tests/test_shop.py": OLD_TEST, "tests/test_more.py": "import no_such_module\n"})
        self.write({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST})

    @unittest.skipUnless(HAS_PYTEST, "pytest not installed")
    def test_pytest_stops_at_a_file_that_does_not_load(self):
        out = self.prove(2, cmd=f"{PY} -m pytest", suite=True)
        self.assertIn("BUT THE SUITE WAS NOT CHECKED", out)
        self.assertIn("no other test ran", out)
        self.assertNotIn("0 suite tests pass", out)

    def test_unittest_with_one_file_that_does_not_load(self):
        self.assertIn("1 part(s) of the suite do not load", self.prove(2, suite=True))

    def test_command_that_ran_no_tests(self):
        out = self.prove(2, "--suite", "echo Ran 0 tests in 0.000s", suite=True)
        self.assertIn("ran no tests", out)
        self.assertIn("ran no tests", self.prove(2, "--tests", "tests/test_shop.py", "--expect", "x", cmd="echo collected 0 items; true"))


class Safe(Base):
    def test_failure_that_names_a_left_out_variable_proves_nothing(self):
        self.commit({"shop.py": BUGGY, "test_shop.py": OLD_TEST})
        self.write({"shop.py": FIXED, "test_shop.py": NEW_TEST.replace("self.assertEqual(total([5, 1]), 6)", "import os; os.environ['AA_PAY_KEY']; self.assertEqual(total([5, 1]), 6)")})
        out = self.prove(2, env={"AA_PAY_KEY": "hush"})
        self.assertIn("--env AA_PAY_KEY=test", out)
        self.assertNotIn("NOT FIXED", out)
        self.assertIn("FIX SHOWN", self.prove(0, "--env", "AA_PAY_KEY=test", env={"AA_PAY_KEY": "hush"}))

    def test_copies_cannot_reach_out_and_secrets_stay_behind(self):
        far = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, far, True)
        os.symlink(far, self.dir / "data")
        self.write({"real/in.txt": "kept"})
        os.symlink(self.dir / "real", self.dir / "near")
        # A fixture folder that is put into both copies brings a link of its own.
        self.commit({"shop.py": BUGGY, "tests/__init__.py": "", "tests/test_shop.py": OLD_TEST, ".env": "SHOP_TOKEN=from-file\n"})
        self.write({"extra/x.txt": "x"})
        os.symlink(far, self.dir / "extra" / "out")
        probe = ("    def setUp(self):\n        import os, pathlib\n        for d in ('data', 'extra/out'):\n"
                 "            try: pathlib.Path(d, 'hit').write_text('x')\n            except OSError: pass\n"
                 "        pathlib.Path('near/made').write_text(pathlib.Path('near/in.txt').read_text())\n"
                 "        assert sorted(k for k in os.environ if k.startswith('AA_')) == ['AA_KEEP_TOKEN', 'AA_PLAIN', 'AA_SET_KEY']\n"
                 "        assert not os.path.exists('.env')\n")
        self.write({"shop.py": FIXED, "tests/test_shop.py": NEW_TEST + probe})
        given = {"AA_API_KEY": "hush-1", "AA_URL": "postgres://u:hush-2@db/x", "AA_KEEP_TOKEN": "a", "AA_PLAIN": "b"}
        out = self.prove(0, "--also", "extra", "--keep-env", "AA_KEEP_TOKEN", "--env", "AA_SET_KEY=c", env=given)
        self.assertEqual((os.listdir(far), os.listdir(self.dir / "real")), ([], ["in.txt"]))
        self.assertRegex(out, r"Left out 2 links that point outside the project: data, extra/out")
        self.assertIn("Left out files that may hold secrets: .env (", out)
        self.assertRegex(out, r"variables? that may be logins|Not passed to the code being run")
        self.assertNotIn("hush", out)

    def test_too_big_to_copy(self):
        self.commit({"shop.py": BUGGY, "test_shop.py": OLD_TEST})
        self.write({"shop.py": FIXED, "test_shop.py": NEW_TEST})
        with open(self.dir / "huge.bin", "wb") as f:
            f.truncate(3 * 10**9)  # takes no room on disk
        self.assertRegex(self.prove(2), r"GB.*huge\.bin.*--big")


if __name__ == "__main__":
    unittest.main()
