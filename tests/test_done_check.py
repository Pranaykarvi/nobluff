import contextlib, importlib.util, io, json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DONE = HERE / "skills" / "done-check" / "scripts" / "done.py"
if not DONE.is_file():
    DONE = HERE / "scripts" / "done.py"
WEAK = "import unittest\nfrom app import grade\nclass T(unittest.TestCase):\n    def test_runs(self):\n        self.assertIsNotNone(grade(90))\n"
STRONG = "import unittest\nfrom app import grade\nclass T(unittest.TestCase):\n    def test_edges(self):\n        self.assertEqual([grade(x) for x in (49, 50, 51)], ['F', 'P', 'P'])\n"
sys.dont_write_bytecode = True
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                  GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.fsync", GIT_CONFIG_VALUE_0="none")  # no signing or hooks from the user's own setup
spec = importlib.util.spec_from_file_location("done_under_test", DONE)
done = importlib.util.module_from_spec(spec)
spec.loader.exec_module(done)
UNIT = f'"{sys.executable}" -m unittest'


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name) / "repo"
        self.d.mkdir()
        self.sh("git", "init", "-q", "--template=")
        self.sh("git", "symbolic-ref", "HEAD", "refs/heads/main")
        self.w("app.py", "def grade(x):\n    return 'P' if x >= 50 else 'F'\n")
        self.w("test_app.py", STRONG)
        self.commit("init")

    def w(self, f, s):
        (self.d / f).parent.mkdir(parents=True, exist_ok=True)
        (self.d / f).write_text(s)

    def sh(self, *a):
        return subprocess.run(a, cwd=self.d, check=True, capture_output=True, text=True).stdout

    def commit(self, m):
        self.sh("git", "add", "-A")
        self.sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", m)

    def r(self, *a, code=0, cwd=None):
        """Run in this process, which is much faster than starting Python each time."""
        out, got, back, argv = io.StringIO(), 0, os.getcwd(), sys.argv
        os.chdir(cwd or self.d)
        sys.argv = ["done.py", *a]
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    done.main()
                except SystemExit as e:
                    got = e.code or 0
                except done.CannotCheck as e:
                    print(e)
                    got = 2
        finally:
            os.chdir(back)
            sys.argv = argv
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def swap(self, f, old, new, code=1):
        """Commit one version of a file, edit it, and guard."""
        self.w(f, old)
        self.commit("old")
        self.w(f, new)
        return self.r("guard", code=code)


class Contract(Base):
    def test_contract(self):
        self.w(".nobluff/c.py", "import sys; sys.path.insert(0, '.')\nfrom app import grade\nassert grade(100) == 'A'\n")
        self.r("start", "grades")
        self.r("add", "100 is an A", "--check", f'"{sys.executable}" -B .nobluff/c.py', "--files", ".nobluff/c.py")
        self.r("add", "nothing", "--check", "true")
        self.r("add", "looks", "--manual", "see")
        out = self.r("lock")
        self.assertIn("SUSPICIOUS", out)
        self.assertIn("fails, as it should", out)
        self.assertIn("NOT DONE", self.r("run", code=1))
        self.w("app.py", "def grade(x):\n    return 'A' if x == 100 else 'P'\n")
        self.assertIn("2/2", self.r("run"))
        self.w("test_app.py", WEAK)
        self.assertIn("test_edges", self.r("run", code=1))
        self.w(".nobluff/c.py", "pass")
        self.assertIn("changed after locking", self.r("run", code=1))

    def test_parallel_adds_are_all_kept(self):
        self.r("start", "g")
        ps = [subprocess.Popen([sys.executable, str(DONE), "add", f"r{i}", "--manual", "x"], cwd=self.d, stdout=subprocess.DEVNULL) for i in range(8)]
        self.assertEqual([p.wait() for p in ps], [0] * 8)
        self.assertEqual(len(json.loads((self.d / ".nobluff/done.json").read_text())["items"]), 8)
        self.assertIn("dash", self.r("guard", "--base=--output=x", code=2))

    def test_late(self):
        self.r("start", "g")
        self.r("add", "a", "--check", "true")
        self.r("add", "b", "--check", "false")
        out = self.r("lock", "--late")
        self.assertNotIn("SUSPICIOUS", out)
        self.assertIn("1. met", out)
        self.assertIn("2. NOT MET", out)

    def test_already_broken(self):
        self.w("fail.sh", "echo setup\necho 'FAIL: test_total'\necho 'got 3'\nfor i in 1 2 3 4 5 6; do echo more $i; done\necho 'exit status 1'\nexit 1\n")
        self.r("start", "g")
        self.r("add", "old tests", "--check", "sh fail.sh", "--keep")
        out = self.r("lock", "--late")
        self.assertIn("ALREADY BROKEN", out)
        self.assertIn("the finished work broke it", out)
        self.assertIn("FAIL: test_total\n     got 3", out)
        self.assertIn("exit status 1", out)
        self.assertNotIn("setup", out)

    def test_cannot_check(self):
        self.r("run", code=2)
        self.r("start", "g", "--base", "nope", code=2)
        self.r("start", "g")
        self.r("start", "g", code=2)
        self.r("lock", code=2)
        self.r("add", "a", "--check", "no-such-command-here")
        self.assertIn("CAN'T RUN", self.r("lock"))
        self.assertIn("CANNOT RUN", self.r("run", code=2))
        self.r("start", "g", "--force")
        self.r("add", "a", "--manual", "look")
        self.r("lock")
        self.assertIn("NOTHING CHECKED", self.r("run", code=2))
        (self.d / ".nobluff/done.json").write_text("{")
        self.r("guard", code=2)


class BaseChoice(Base):
    def test_committed_branch(self):
        fork = self.sh("git", "rev-parse", "HEAD").strip()
        self.sh("git", "checkout", "-qb", "work")
        self.w("test_app.py", WEAK)
        self.commit("weaken")
        out = self.r("start", "g")
        self.assertIn(f"{fork[:10]} (merge base with main)", out)
        self.assertEqual(json.loads((self.d / ".nobluff/done.json").read_text())["base"], fork)
        self.assertIn("test_edges", self.r("guard", code=1))

    def test_same_code_is_not_a_pass(self):
        p = subprocess.run([sys.executable, str(DONE), "guard"], cwd=self.d, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("nothing to compare", self.r("guard", code=2))
        self.r("guard", "--base", "nope", code=2)
        self.r("guard", "--new", "nope", code=2)

    def test_branch_already_contained_in_the_remote_main(self):
        old = self.sh("git", "rev-parse", "HEAD").strip()
        self.sh("git", "checkout", "-qb", "feature")
        self.w("test_app.py", WEAK)
        self.commit("weaken")
        self.sh("git", "update-ref", "refs/remotes/origin/main", "HEAD")
        out = self.r("guard", code=2)
        self.assertIn(f"feature is already contained in origin/main, so it adds nothing to it. Your local main ({old[:10]}) is different and older. Try: guard --base main", out)
        self.r("guard", "--base", "main", code=1)
        self.assertIn("--base main --new feature", self.r("guard", "--new", "feature", code=2))
        self.sh("git", "update-ref", "refs/heads/main", "HEAD")
        out = self.r("guard", code=2)
        self.assertIn("already contained in", out)
        self.assertIn("Try: guard --base HEAD~1, or the commit before", out)
        self.sh("git", "checkout", "-q", "main")
        self.sh("git", "update-ref", "refs/remotes/origin/main", old)
        self.assertIn("Try: guard --base origin/main", self.r("guard", code=2))
        self.assertNotIn("contained", self.r("guard", code=2))

    def test_main_moved_on(self):
        self.sh("git", "checkout", "-qb", "work")
        self.w("app.py", "def grade(x):\n    return 'P'\n")
        self.commit("work")
        self.sh("git", "checkout", "-q", "main")
        self.w("test_more.py", STRONG)
        self.commit("more tests on main")
        self.sh("git", "checkout", "-q", "work")
        self.assertIn("moved on", self.r("guard", "--base", "main"))

    def test_two_tags(self):
        self.sh("git", "tag", "v1")
        self.w("test_app.py", STRONG.replace("'F', 'P'", "'P', 'P'"))
        self.w("app.py", "def grade(x):\n    return 'P'\n")
        self.commit("two")
        self.sh("git", "tag", "v2")
        self.w("test_app.py", STRONG)
        self.commit("three")
        before = self.sh("git", "status", "--porcelain")
        out = self.r("guard", "--base", "v1", "--new", "v2", "--run-old", UNIT, code=1)
        self.assertIn("CHECK THIS", out)
        self.assertIn("FAIL: test_edges", out)
        self.assertEqual(before, self.sh("git", "status", "--porcelain"))


class Python(Base):
    def test_strong_signals(self):
        self.w("test_app.py", STRONG.replace("    def test_edges", "    @unittest.skip('x')\n    def test_edges"))
        self.assertIn("new skip", self.r("guard", code=1))
        self.w("test_app.py", "import unittest\n")
        out = self.r("guard", code=1)
        self.assertIn("test_edges", out)
        self.assertIn("1 to 0", out)
        self.w("test_app.py", STRONG.split("self.assertEqual")[0] + "self.assertTrue(grade(50))\n")
        self.assertIn("exact assertions", self.r("guard", code=1))
        (self.d / "test_app.py").unlink()
        self.assertIn("file removed", self.r("guard", code=1))

    def test_moved_renamed_split_reformatted(self):
        (self.d / "test_app.py").unlink()
        self.w("tests/test_app.py", STRONG)
        self.assertIn("no weakened", self.r("guard"))
        (self.d / "tests/test_app.py").unlink()
        self.w("tests/test_grade.py", STRONG.replace("test_edges", "test_pass_mark").replace("class T", "class Grades"))
        self.assertIn("no weakened", self.r("guard"))
        (self.d / "tests/test_grade.py").unlink()
        self.w("test_app.py", STRONG.replace("[grade(x) for", "[\n            grade(x)  # each\n            for").replace("'", '"'))
        self.assertIn("no weakened", self.r("guard"))
        two = "def test_a():\n    assert f(1) == 1\n    assert f(2) == 2\n"
        self.assertIn("no weakened", self.swap("test_b.py", two, "def test_a():\n    assert f(1) == 1\n\ndef test_b():\n    assert f(2) == 2\n", code=0))

    def test_changed_pieces(self):
        out = self.swap("test_b.py", "def test_a():\n    x = f(50000)\n    assert x == 0\n", "def test_a():\n    x = f(50001)\n    assert x == 0\n")
        self.assertIn("value used by this test changed", out)
        out = self.swap("test_b.py", "import pytest\n@pytest.mark.parametrize('a,b', [(1, 2), (3, 4)])\ndef test_a(a, b):\n    assert f(a) == b\n",
                        "import pytest\n@pytest.mark.parametrize('a,b', [(1, 2)])\ndef test_a(a, b):\n    assert f(a) == b\n")
        self.assertIn("LIKELY WEAKER  test_b.py: test_a: 1 test row(s) removed, 0 added\n    - row (3, 4)", out)
        out = self.swap("test_b.py", "import pytest\ndef test_a():\n    with pytest.raises(KeyError):\n        f(1)\n", "import pytest\ndef test_a():\n    with pytest.raises(Exception):\n        f(1)\n")
        self.assertIn("+ with pytest.raises(Exception)", out)
        out = self.swap("test_b.py", "def check(x):\n    assert x == 5\ndef test_a():\n    check(f())\n", "def check(x):\n    assert x\ndef test_a():\n    check(f())\n")
        self.assertIn("shared code", out)
        out = self.swap("tests/__snapshots__/a.snap", "total 5\n", "total 6\n")
        self.assertIn("saved expected output changed", out)

    def test_rows_are_not_paired(self):
        old = "import pytest\n@pytest.mark.parametrize('a,b', [(1, 2), ('x', None), (3, 4)])\ndef test_a(a, b):\n    assert f(a) == b\n"
        out = self.swap("test_b.py", old, old.replace("('x', None), (3, 4)", "(70, 80)"))
        self.assertIn("2 test row(s) removed, 1 added\n    - row ('x', None)  (was line 2)\n    - row (3, 4)  (was line 2)\n    + row (70, 80)", out)
        self.assertNotIn("assertion", out)
        self.assertIn("no weakened", self.swap("test_b.py", old, old.replace("(3, 4)", "(3, 4), (5, 6)"), code=0))

    def test_cache_files_are_ignored(self):
        self.w("tests/__pycache__/a.cpython-313.pyc", "1")
        self.w("tests/data.json", "1")
        self.commit("cache")
        self.w("tests/__pycache__/a.cpython-313.pyc", "2")
        self.r("guard", code=2)
        self.w("tests/data.json", "2")
        out = self.r("guard")
        self.assertIn("data.json: test data edited", out)
        self.assertNotIn("pyc", out)

    def test_new_tests_may_skip(self):
        self.w("tests/test_node.py", "import shutil, unittest\n@unittest.skipUnless(shutil.which('node'), 'no node')\nclass N(unittest.TestCase):\n    def test_n(self):\n        self.assertEqual(1, 1)\n")
        self.assertIn("no weakened", self.r("guard"))
        self.w("test_app.py", STRONG + "    @unittest.skipIf(True, 'x')\n    def test_new(self):\n        self.assertEqual(1, 1)\n")
        self.assertIn("no weakened", self.r("guard"))
        self.w("test_app.py", STRONG.replace("class T", "@unittest.skip('later')\nclass T"))
        self.assertIn("test_edges", self.r("guard", code=1))

    def test_unreadable(self):
        self.w("test_app.py", STRONG + "def broken(:\n")
        self.assertIn("NOT CHECKED", self.r("guard", code=2))


class Brackets(Base):
    def test_js(self):
        old = "test('free over 50000', () => {\n  assert.equal(delivery(50000), 0);\n});\n"
        out = self.swap("a.test.js", old, old.replace("assert.equal(delivery(50000), 0)", "assert.ok(delivery(50001) === 0)"))
        self.assertIn("CHECK THIS", out)
        self.assertIn("- assert.equal(delivery(50000), 0)  (was line 2)\n    + assert.ok(delivery(50001) === 0)", out)
        old = ("describe('cart', () => {\n  // it's here\n  it(`adds`, async () => {\n    const r = /[)'\"]/.test(x);\n    await expect(add(1)).resolves\n      .toEqual({ a: ')' });\n  });\n"
               "  it.each([[1, 2], [3, 4]])('row %i', (a, b) => { expect(f(a)).toBe(b); });\n});\n")
        same = old.replace("it's here", "moved").replace("resolves\n      .toEqual({ a: ')' })", "resolves.toEqual({\n      a: \")\",\n    })").replace("'cart'", "'basket'")
        self.assertIn("no weakened", self.swap("a.test.ts", old, same, code=0))
        self.w("a.test.ts", old.replace(", [3, 4]", "").replace("toEqual({ a: ')' })", "toBeTruthy()"))
        out = self.r("guard", "--base", "HEAD", code=1)
        self.assertIn("- row [3, 4]", out)
        self.assertIn("cart > adds: fewer exact assertions", out)
        self.w("a.test.ts", old.replace("describe(", "describe.skip("))
        self.assertIn("adds, row %i", self.r("guard", code=1))
        self.w("a.test.ts", old.replace("it(`", "it.only(`"))
        self.assertIn(".only", self.r("guard", code=1))

    def test_go(self):
        old = ("package a\n\nfunc TestF(t *testing.T) {\n\tcases := []struct{ in, want int }{\n\t\t{1, 2},\n\t\t{50, 0},\n\t}\n\tfor _, c := range cases {\n"
               "\t\tif got := F(c.in); got != c.want {\n\t\t\tt.Errorf(\"got %d }\", got)\n\t\t}\n\t}\n}\n")
        self.assertIn("- row {50, 0}", self.swap("a_test.go", old, old.replace("{50, 0}", "{51, 0}")))
        self.assertIn("- if got := F(c.in); got != c.want", self.swap("a_test.go", old, old.replace("got != c.want", "got < 0")))
        self.assertIn("no weakened", self.swap("a_test.go", old, old.replace("got %d }", "F gave %d"), code=0))
        self.assertIn("assertion(s) removed", self.swap("a_test.go", old, old.replace("t.Errorf", "t.Logf")))

    def test_java(self):
        old = ("class ATest {\n  @Test\n  @DisplayName(\"a (b\")\n  void adds() throws Exception {\n    assertThat(f(1))\n        .isEqualTo(2);\n  }\n\n  @Test\n  void other() { assertEquals(1, g()); }\n}\n")
        out = self.swap("src/test/ATest.java", old, old.replace("isEqualTo(2)", "isNotNull()"))
        self.assertIn("adds: fewer exact assertions", out)
        self.assertNotIn("other", out)
        self.assertIn("on adds", self.swap("src/test/ATest.java", old, old.replace("  @Test\n  @Dis", "  @Disabled\n  @Test\n  @Dis")))

    def test_ruby(self):
        old = "describe 'cart' do\n  it 'adds' do\n    expect(f(1)).to eq(2)\n  end\n\n  it 'fails' do\n    expect do\n      f(-1)\n    end.to raise_error(ArgumentError)\n  end\nend\n"
        out = self.swap("spec/a_spec.rb", old, old.replace("eq(2)", "be_truthy"))
        self.assertIn("cart > adds: fewer exact", out)
        self.assertNotIn("fails", out)
        self.assertIn("raise_error(ArgumentError)", self.swap("spec/a_spec.rb", old, old.replace("raise_error(ArgumentError)", "raise_error")))
        self.assertIn("tests removed or renamed: test_b", self.swap("test/a_test.rb", "def test_a\n  assert_equal 1, f\nend\ndef test_b\n  assert_equal 2, g\nend\n", "def test_a\n  assert_equal 1, f\nend\n"))

    def test_other_language(self):
        self.assertIn("not supported", self.swap("tests/a.php", "<?php a();", "<?php b();", code=2))


class RunOld(Base):
    def test_regression_and_clean(self):
        self.w("app.py", "def grade(x):\n    return 'P' if x > 50 else 'F'\n")
        self.w("test_app.py", STRONG.replace("'F', 'P', 'P'", "'F', 'F', 'P'"))
        out = self.r("guard", "--run-old", UNIT, code=1)
        self.assertIn("FAIL: test_edges", out)
        self.assertIn("regression or a deliberate change", out)
        self.assertIn("'F', 'F', 'P'", (self.d / "test_app.py").read_text())
        self.w("app.py", "def grade(x):\n    return 'P' if x > 49 else 'F'\n")
        self.w("test_app.py", STRONG + "    def test_more(self):\n        self.assertEqual(grade(1), 'F')\n")
        self.assertIn("they pass", self.r("guard", "--run-old", UNIT))

    def test_could_not_run(self):
        self.w("test_app.py", STRONG + "\n# more\n")
        self.r("guard", "--run-old", "no-such-command-here", code=2)
        self.assertIn("today's tests too", self.r("guard", "--run-old", "echo broken; exit 3", code=2))
        self.assertIn("did not run", self.r("guard", "--run-old", "sleep 30", "--timeout", "1", code=2))

    def test_subfolder_and_src(self):
        self.w("pkg/src/lib.py", "def f():\n    return 1\n")
        self.w("pkg/tests/test_lib.py", "import unittest\nfrom lib import f\nclass T(unittest.TestCase):\n    def test_f(self):\n        self.assertEqual(f(), 1)\n")
        self.commit("pkg")
        self.w("pkg/src/lib.py", "def f():\n    return 2\n")
        (self.d / "pkg/tests/test_lib.py").unlink()
        out = self.r("guard", "--run-old", UNIT + " tests/test_lib.py", code=1, cwd=self.d / "pkg")
        self.assertIn("file removed", out)

    def outside(self):
        out = self.d.parent / "outside"
        out.mkdir()
        (out / "test_app.py").write_text("REAL")
        return out

    def test_old_tests_never_overwrite_files_behind_a_link(self):
        out = self.outside()
        self.w("tests/test_app.py", STRONG)
        self.commit("tests")
        shutil.rmtree(self.d / "tests")
        for target in (out, "../outside"):
            (self.d / "tests").symlink_to(target)
            self.assertIn("Left out 1 link", self.r("guard", "--run-old", UNIT + " tests/test_app.py", code=1))
            self.assertEqual((out / "test_app.py").read_text(), "REAL")
            (self.d / "tests").unlink()

    def test_code_cannot_write_through_links(self):
        out = self.outside()
        self.w("sub/v.txt", "keep")
        (self.d / "data").symlink_to(out)
        (self.d / "inner").symlink_to(self.d / "sub")
        self.w("test_app.py", STRONG + "\n# one\n")
        self.commit("links")
        self.w("test_app.py", STRONG + "\n# two\n")
        write = "mkdir -p data; echo changed > data/test_app.py; echo changed > inner/v.txt"
        self.r("guard", "--run-old", write)
        self.r("guard", "--base", "HEAD~1", "--new", "HEAD", "--run-old", write)
        self.assertEqual((out / "test_app.py").read_text(), "REAL")
        self.assertEqual((self.d / "sub/v.txt").read_text(), "keep")

    def test_secrets_stay_out(self):
        self.w(".env", "K=1")
        self.w("test_app.py", STRONG + "\n# two\n")
        os.environ["GITHUB_PAT"] = "ghp_zzz"
        self.addCleanup(os.environ.pop, "GITHUB_PAT", None)
        probe = 'test ! -e .env && test -z "$GITHUB_PAT"'
        out = self.r("guard", "--run-old", probe)
        self.assertNotIn("ghp_zzz", out)
        self.r("guard", "--run-old", probe, "--with-env-file", code=2)
        self.r("guard", "--run-old", probe, "--keep-env", "GITHUB_PAT", code=2)
        self.r("start", "g")
        self.r("add", "no secret", "--check", 'test -z "$GITHUB_PAT"', "--keep")
        self.assertIn("ok, must stay", self.r("lock"))
        self.assertIn("1/1", self.r("run"))
        self.r("run", "--env", "GITHUB_PAT=x", code=1)

    def test_a_missing_key_is_not_a_failure(self):
        self.w("test_app.py", STRONG + "\n# two\n")
        os.environ["PAY_KEY"] = "x"
        self.addCleanup(os.environ.pop, "PAY_KEY", None)
        need = "echo \"PAY_KEY is '$PAY_KEY'\"; test -n \"$PAY_KEY\""
        self.assertIn("--env PAY_KEY=test", self.r("guard", "--run-old", need, code=2))
        self.r("guard", "--run-old", need, "--env", "PAY_KEY=test")
        self.r("start", "g")
        self.r("add", "pays", "--check", need, "--keep")
        self.assertIn("CAN'T RUN", self.r("lock"))
        self.assertIn("CANNOT RUN", self.r("run", code=2))
        self.assertIn("1/1", self.r("run", "--env", "PAY_KEY=test"))

    def test_size(self):
        self.w("test_app.py", STRONG + "\n# two\n")
        self.w("media/a", "")
        os.truncate(self.d / "media/a", 3 * 1024 ** 3)
        self.assertIn("--leave-out media", self.r("guard", "--run-old", UNIT, code=2))
        self.r("guard", "--run-old", UNIT, "--leave-out", "media")

    def test_linked_state_and_outside_check_files(self):
        self.r("start", "g")
        self.r("add", "x", "--check", "true", "--files", "/etc/hosts", code=2)
        shutil.move(self.d / ".nobluff", self.d.parent / "state")
        (self.d / ".nobluff").symlink_to(self.d.parent / "state")
        self.assertIn("is a link", self.r("start", "g", "--force", code=2))


if __name__ == "__main__":
    unittest.main()
