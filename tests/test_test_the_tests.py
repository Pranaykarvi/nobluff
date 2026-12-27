import contextlib, importlib.util, io, json, os, shutil, subprocess, sys, tempfile, time, unittest, unittest.mock
from pathlib import Path
SCRIPT = Path(__file__).resolve().parent.parent / "skills/test-the-tests/scripts/mutate.py"
spec = importlib.util.spec_from_file_location("mutate_under_test", SCRIPT)
mutate = importlib.util.module_from_spec(spec); spec.loader.exec_module(mutate)
NODE = shutil.which("node")
STRIPS = bool(NODE) and subprocess.run([NODE, "-e", mutate.STRIP], input=b"let a: number = 1", capture_output=True).returncode == 0
WEAK = "import unittest\nfrom app import grade\nclass T(unittest.TestCase):\n    def test_runs(self):\n        self.assertIsNotNone(grade(90))\n"
STRONG = "import unittest\nfrom app import grade\nclass T(unittest.TestCase):\n    def test_edges(self):\n        self.assertEqual([grade(x) for x in (49, 50, 51)], ['F', 'P', 'P'])\n"


def muts(src, ext=".ts"):
    b = src.encode()
    return {(b[s:e].decode(), new) for s, e, new in mutate.other_edits(b, ext)}


class Scan(unittest.TestCase):
    def quiet(self, src, ext=".ts"):
        self.assertEqual(muts(src, ext), set(), src)

    def test_text_is_left_alone(self):
        for src in ("// a - b", "/* a == b\n * c && d */", "const r = /a==b[/]*/g", "const s = 'a - b' as const", 'const s = "1 == 1"',
                    "const q = `SELECT * FROM t WHERE a == 1`", "x = /a - 1/", "#!/usr/bin/env node -a - b\n"):
            self.quiet(src)
        self.quiet("const e = <p title='1 - 2'>it's a - b && 1 {/* 1 */}<br/></p>", ".tsx")
        self.quiet('var s = `a - 1`', ".go"); self.quiet('String s = """\n a == "1"\n """;', ".java"); self.quiet("#define X (a == 1)\n", ".c")

    def test_types_and_imports_are_left_alone(self):
        for src in ("const a: Array<Array<string>> = b", "let a: number | 1 = b", "type A = { n: 1 | 2 } & Array<string>", "import a from 'b'",
                    "interface A<T> extends B<T> { n: 1; f(a: 2): void }", "export { a as b } from './c'", "export * from 'x'", "import * as x from 'y'",
                    "const m = new Map<string, number>()", "const v = o as Array<1>", "class A { a: 1 | 2; b?: 3 }", "declare const x: 1 | 2",
                    "type F = (a: 1) => 2", "type C<T> = T extends 1 ? 2 : 3"):
            self.quiet(src)
        self.quiet("import java.util.*;\nclass A { Map<String, List<Integer>> m; }", ".java"); self.quiet("func f(a *T, b []*T, c map[string]*T) {}", ".go")

    def test_code_inside_holes(self):
        self.assertEqual(muts("const s = `a - b ${n + 1} * ${`in ${a && b}`}`"), {("+", "-"), ("1", "2"), ("&&", "||")})
        self.assertEqual(muts("const e = <p a={n + 1}>a - b {ok && <b>1</b>}</p>", ".tsx"), {("+", "-"), ("1", "2"), ("&&", "||")})

    def test_division_is_not_a_regex(self):
        self.assertEqual(muts("const a = b / c / d; const e = (f) / g"), {("/", "*")})

    def test_new_changes(self):
        self.assertEqual(muts("const f = (n: number, hi: number) => n<hi"), {("<", "<=")})
        self.assertEqual(muts("const f = (a, b) => a>=b", ".js"), {(">=", ">")})
        self.assertEqual(muts("const a = b ?? c"), {("??", "||")})
        self.assertEqual(muts("const a = !b"), {("!", "")})
        self.quiet("const a = b!.c")
        self.assertIn(("return a.b", "return undefined"), muts("function f() {\n  return a.b\n}"))
        self.quiet("function f() { return; }"); self.quiet("function f() { return undefined }"); self.quiet("function f() { return null }")
        self.assertEqual(muts("function f() {\n  save(a)\n  if (b) stop(); else go()\n  await db.x?.(a);\n}", ".js"),
                         {("save(a)", ";"), ("stop()", ""), ("go()", ";"), ("await db.x?.(a)", "")})
        self.quiet("class A { constructor() { super(a) } run(a) { } }", ".js")

    def test_go_java_c(self):
        self.assertEqual(muts("func f(a int) (int, error) { return a*b, nil }", ".go"), {("return a*b, nil", "return 0, nil"), ("*", "/")})
        self.assertEqual(muts("func f() T { return g() }", ".go"), set())
        self.assertEqual(muts("class A { boolean f(int a) { return g(a); } }", ".java"), {("return g(a)", "return false")})
        self.assertEqual(muts("int f(char *s) { g(&s); return h(s); }", ".c"), {("g(&s)", ""), ("return h(s)", "return 0")})

    def test_byte_offsets(self):
        self.assertEqual(muts("const é = '日本😀'; const x = é<b"), {("<", "<=")})

    def test_compile_output(self):
        b = mutate.broken
        self.assertTrue(b("a.ts(3,1): error TS2322: no", "", "a.ts", None)); self.assertTrue(b("FAIL pkg [build failed]", "", "a.go", None))
        self.assertTrue(b("/x/a.ts:3\nlet = 1\nSyntaxError: Unexpected token\n    at node:internal/x", "", "a.ts", None))
        self.assertFalse(b("SyntaxError: Unexpected token in JSON\n    at JSON.parse\n    at load (/x/a.ts:3:1)", "", "a.ts", None))
        self.assertFalse(b("AssertionError: 1 != 2", "", "a.ts", None)); self.assertFalse(b("error TS2322", "error TS2322", "a.ts", None))


class Repo(unittest.TestCase):
    CMD = f'"{sys.executable}" -m unittest -q test_app'

    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.d = Path(t.name) / "repo"; self.d.mkdir()
        self.w("app.py", "def grade(x):\n    return 'P' if x >= 50 else 'F'\n"); self.w("test_app.py", WEAK)

    def w(self, f, s): (self.d / f).write_text(s, encoding="utf-8")
    def git(self, *a): subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.d, check=True, capture_output=True)
    def state(self): return json.loads((self.d / ".nobluff/mutants.json").read_text())

    def r(self, *a, code=0):
        p = subprocess.run([sys.executable, str(SCRIPT), *map(str, a)], cwd=self.d, capture_output=True, text=True)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def go(self, f="app.py", *a, test=None, code=0): return self.r("run", f, "--test", test or self.CMD, *a, code=code)


class Run(Repo):
    def test_weak_then_strong(self):
        self.assertIn("survived", self.go(code=1))
        self.w("test_app.py", STRONG)
        self.assertIn("100%", self.go("app.py", "--survivors")); self.assertIn("no survivors", self.go("app.py", "--survivors"))
        self.assertIn(">= 50", (self.d / "app.py").read_text())

    def test_could_not_check(self):
        self.w("test_app.py", STRONG.replace("'F', 'P'", "'X', 'P'")); self.assertIn("must pass", self.go(code=2))
        self.assertIn("no such file", self.go("nope.py", code=2)); self.assertIn("outside", self.go(SCRIPT, code=2))
        self.w("a.css", "a{}"); self.assertIn("can't break", self.go("a.css", code=2))
        self.w("bad.py", "def (:\n"); self.assertIn("can't read", self.go("bad.py", code=2))
        self.w("empty.py", "x = 'a'\n"); self.assertIn("nothing was checked", self.go("empty.py", test="true", code=2))

    def test_since_and_ignore(self):
        self.git("init", "-q"); self.git("add", "-A"); self.git("commit", "-qm", "x")
        self.assertIn("nothing", self.go("app.py", "--since", "HEAD", code=2))
        self.go(code=1)
        for m in self.state()["results"]:
            if m["status"] == "survived": self.r("ignore", m["id"], "x")
        self.r("ignore", "zzz", "x", code=2)

    def test_survivors_after_a_code_edit(self):
        self.go(code=1); self.w("app.py", "# moved\n" + (self.d / "app.py").read_text())
        self.assertIn("code changed", self.go("app.py", "--survivors", code=2))

    def test_absolute_path_never_touches_the_original(self):
        before = (self.d / "app.py").stat().st_mtime_ns
        self.w("test_app.py", STRONG); self.assertIn("100%", self.go(self.d / "app.py"))
        self.assertEqual((self.d / "app.py").stat().st_mtime_ns, before)

    def test_unicode_python(self):
        self.w("app.py", "# é\ndef grade(x):\n    s = 'é'; return 'P' if x >= 50 else 'F'\n"); self.w("test_app.py", STRONG)
        self.assertIn("100%", self.go())

    def test_compile_errors_do_not_count(self):
        self.w("a.go", "package a\nfunc f(a, b int) bool { return a<b }\n")
        self.w("t.sh", "grep -q 'return a<b' a.go && exit 0\ngrep -q 'return false' a.go && echo 'FAIL a [build failed]'\nexit 1\n")
        out = self.go("a.go", test="sh t.sh"); self.assertIn("caught 1/1", out); self.assertIn("1 invalid", out)
        self.w("t.sh", "grep -q 'return a<b' a.go && exit 0\necho 'FAIL a [build failed]'\nexit 1\n")
        self.assertIn("nothing was checked", self.go("a.go", test="sh t.sh", code=2))

    @unittest.skipUnless(NODE, "needs node")
    def test_js(self):
        self.w("a.js", "// a - b\nexports.f = (a, b) => a + b;\n"); self.w("t.js", "if (require('./a.js').f(2, 3) !== 5) process.exit(1);\n")
        self.assertIn("caught 1/1", self.go("a.js", test="node t.js"))

    @unittest.skipUnless(NODE, "needs node")
    def test_invalid_js_module(self):
        self.w("a.mjs", "export const f = (a, b, c) => a ?? b ?? c;\n"); self.w("t.mjs", "import { f } from './a.mjs';\nif (f(0, 1, 2) !== 0) process.exit(1);\n")
        out = self.go("a.mjs", test="node t.mjs", code=2); self.assertIn("none of the 2", out)
        self.assertEqual({m["status"] for m in self.state()["results"]}, {"invalid"})

    @unittest.skipUnless(STRIPS, "needs a node that strips types")
    def test_ts(self):
        self.w("a.ts", "export function low(n: number, xs: Array<number>): boolean | null {\n  if (!xs.length) return null\n  return n<xs[0]\n}\n")
        self.w("t.mjs", "import { low } from './a.ts';\nif (low(1, [2]) !== true || low(1, []) !== null) process.exit(1);\n")
        cmd = "node --experimental-strip-types t.mjs"
        out = self.go("a.ts", test=cmd, code=1); self.assertIn("n<=xs[0]", out); self.assertIn("0 invalid", out)
        self.w("t.mjs", (self.d / "t.mjs").read_text() + "if (low(2, [2]) || low(1, [2, 0]) !== true) process.exit(1);\n")
        self.assertIn("100%", self.go("a.ts", test=cmd))


class Output(Repo):
    def test_place_of_a_break(self):
        at = lambda src, n, spans=None: mutate.place_of(src.split("\n"), n, spans)
        ts = "class A {\n  run(\n    a: number,\n  ): number {\n    if (a) {\n      return 1\n    } else {\n      return 2\n    }\n  }\n}\nexport const f = async (a, b) => {\n  go(a)\n}\nconst top = 1 + 2\nit('x', () => {\n  go(1)\n})\n"
        self.assertEqual([at(ts, n) for n in (6, 8, 13, 15, 17)], ["A.run", "A.run", "f", "", ""])
        self.assertEqual(at("func (s *T) Add(a, b int) int {\n\tfor a > b {\n\t\ta--\n\t}\n\treturn a\n}", 3), "Add")
        self.assertEqual(at("class A {\n  public static int add(int a) {\n    return a + 1;\n  }\n}", 3), "A.add")
        py = "class A:\n    @x\n    def f(self):\n        def g():\n            return 1\n        return 2\nz = 1\n"
        self.assertEqual([at(py, n, mutate.python_places(py)) for n in (5, 6, 7)], ["A.f.g", "A.f", ""])

    def test_survivors_are_grouped_in_the_order_of_the_code(self):
        self.w("app.py", "def low(x):\n    return x + 1\n\ndef grade(x):\n    return 'P' if x >= 50 else 'F'\n")
        out = self.go("app.py", "--jobs", "2", code=1)
        self.assertRegex(out, r"app\.py  in low\n  line 2: return x \+ 1\n    \w{7}  .*\n    \w{7}  .*\n(    .*\n)*\napp\.py  in grade\n  line 5: ")
        self.assertEqual(out.count("line 5:"), 1)

    def test_estimate_and_progress(self):
        out = self.go("app.py", test="sleep 0.2", code=1); self.assertRegex(out, r"the tests pass in 0\.\d s; 3 breaks, \d at a time: about 1 s"); self.assertNotIn("shorter", out)
        code = f"import importlib.util, sys; s = importlib.util.spec_from_file_location('m', {str(SCRIPT)!r}); m = importlib.util.module_from_spec(s); s.loader.exec_module(m); m.TICK = 0.3; sys.argv = ['m', 'run', 'app.py', '--jobs', '1', '--test', 'sleep 0.5']; m.main()"
        p = subprocess.run([sys.executable, "-B", "-c", code], cwd=self.d, capture_output=True, text=True); self.assertRegex(p.stderr, r"\d of 3 done, \d survived, about \d s left")
        err = io.StringIO()
        with contextlib.redirect_stderr(err): p = mutate.Progress(152, 1, 3.4, unittest.mock.Mock(since=None, survivors=False)); p.over.set()
        self.assertIn("152 breaks, 1 at a time: about 9 min", err.getvalue()); self.assertIn("--since main", err.getvalue()); self.assertRegex(err.getvalue(), r"--max 7\d ")


class Safe(Repo):
    """Attacks: nothing outside the temporary copy may change, and secrets stay out of it."""
    SPY = "import unittest, os, json, stat\nfrom pathlib import Path\nfrom app import grade\nclass T(unittest.TestCase):\n    def test_x(self):\n        grade(1)\n        Path(os.environ['SPY']).write_text(json.dumps({'env': dict(os.environ), 'cwd': os.getcwd(), 'files': {p: os.path.realpath(p) for p in os.listdir('.')}}))\n"

    def setUp(self):
        super().setUp()
        self.out = self.d.parent / "outside"; self.out.mkdir()
        (self.out / "x.py").write_text("def f(a):\n    return a + 1\n")
        self.spy = self.d.parent / "spy.json"

    def snapshot(self): return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for r in (self.d, self.out) for p in r.rglob("*")
                                if p.is_file() and ".nobluff" not in p.parts}

    def look(self, *a, env=None, code=1):
        self.w("test_app.py", self.SPY)
        with unittest.mock.patch.dict(os.environ, env or {}):
            out = self.go("app.py", "--env", f"SPY={self.spy}", *a, code=code)
        return out, json.loads(self.spy.read_text())

    def test_paths_outside_are_refused(self):
        (self.d / "link.py").symlink_to(self.out / "x.py"); (self.d / "dir").symlink_to(self.out)
        before = self.snapshot()
        for f in (self.out / "x.py", "../outside/x.py", "link.py", "dir/x.py"):
            self.assertIn("outside this project", self.go(f, test="true", code=2))
        self.assertEqual(self.snapshot(), before)

    def test_paths_inside_never_change_the_original(self):
        (self.d / "sub").mkdir(); (self.d / "abs.py").symlink_to(self.d / "app.py")
        before = self.snapshot()
        for f in (self.d / "app.py", "sub/../app.py", f"../{self.d.name}/app.py", "abs.py"):
            self.go(f, code=1)
            self.assertEqual({m["file"] for m in self.state()["results"]}, {"app.py"})
        self.assertEqual(self.snapshot(), before)

    def test_kill_9_leaves_the_original_whole(self):
        before = self.snapshot()
        p = subprocess.Popen([sys.executable, str(SCRIPT), "run", str(self.d / "app.py"), "--test", "grep -q '>= 50' app.py || sleep 3", "--jobs", "1"],
                             cwd=self.d, stdout=subprocess.DEVNULL, env={**os.environ, "TMPDIR": str(self.out.parent)})
        time.sleep(1); p.kill(); p.wait()
        self.assertEqual(self.snapshot(), before)

    def test_links_in_the_copy(self):
        (self.d / "real.txt").write_text("x"); (self.d / "in.txt").symlink_to(self.d / "real.txt")
        (self.d / "bad").symlink_to(self.out); (self.d / "up.py").symlink_to("../outside/x.py")
        out, seen = self.look()
        self.assertIn("Left out 2 links that point outside the project: bad, up.py", out)
        self.assertNotIn("bad", seen["files"]); self.assertNotIn("up.py", seen["files"])
        self.assertEqual(seen["files"]["in.txt"], str(Path(seen["cwd"]) / "real.txt"))

    def test_dependency_files_are_not_broken(self):
        (self.d / "node_modules").mkdir(); self.w("node_modules/a.js", "exports.a = 1 + 2;\n")
        self.assertIn("not copied", self.go("node_modules/a.js", test="true", code=2))
        self.assertEqual((self.d / "node_modules/a.js").read_text(), "exports.a = 1 + 2;\n")

    def test_env_files(self):
        for f in (".env", ".env.local", ".env.example"): self.w(f, "A=1")
        out, seen = self.look(); self.assertIn("hold secrets: .env, .env.local ", out)
        self.assertEqual({f for f in seen["files"] if f.startswith(".env")}, {".env.example"})
        self.assertIn(".env", self.look("--with-env-file")[1]["files"])

    def test_credentials_in_the_environment(self):
        env = {"MY_API_KEY": "hunter2", "DB_HOST": "prod", "AWS_PROFILE": "x", "QUEUE": "amqp://u:hunter2@h", "PLAIN": "ok", "GH_TOKEN": "keepme"}
        out, seen = self.look("--show-env", "--keep-env", "GH_TOKEN", "--env", "DB_HOST=test", env=env)
        for k in ("MY_API_KEY", "AWS_PROFILE", "QUEUE"):
            self.assertNotIn(k, seen["env"]); self.assertIn(k, out)
        self.assertNotIn("hunter2", out)
        self.assertEqual([seen["env"][k] for k in ("PLAIN", "GH_TOKEN", "DB_HOST")], ["ok", "keepme", "test"])

    def test_pipe(self):
        os.mkfifo(self.d / "p.py"); self.go(code=1); self.assertIn("not a regular file", self.go("p.py", code=2))

    def test_size_limit(self):
        (self.d / "data").mkdir()
        with open(self.d / "data/big.bin", "wb") as f: f.truncate(3 * 10 ** 9)
        out = self.go(code=2); self.assertRegex(out, r"need \d+\.\d GB"); self.assertIn("--leave-out data", out)
        self.go("app.py", "--leave-out", "data", code=1)

    def test_a_version_that_is_an_option_writes_nothing(self):
        self.git("init", "-q"); self.git("add", "-A"); self.git("commit", "-qm", "x"); f = self.out / "x.py"; before = f.read_bytes()
        self.assertIn("dash", self.go("app.py", f"--since=--output={f}", code=2)); self.assertEqual(f.read_bytes(), before)

    def test_two_runs_at_once_keep_both_results(self):
        self.w("b.py", "def f(x):\n    return x + 1\n"); test = "sleep 0.3"
        ps = [subprocess.Popen([sys.executable, str(SCRIPT), "run", f, "--test", test], cwd=self.d, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for f in ("app.py", "b.py")]
        self.assertEqual([p.wait() for p in ps], [1, 1]); self.assertEqual({m["file"] for m in self.state()["results"]}, {"app.py", "b.py"})

    def test_hard_linked_state(self):
        (self.d / ".nobluff").mkdir(); (self.out / "s").write_text('{"results": [], "ignored": {}}'); os.link(self.out / "s", self.d / ".nobluff/mutants.json")
        self.go(code=1); self.assertEqual((self.out / "s").read_text(), '{"results": [], "ignored": {}}')

    def test_linked_state_folder(self):
        (self.d / ".nobluff").symlink_to(self.out); self.assertIn(".nobluff", self.go(code=2)); self.assertEqual(len(list(self.out.iterdir())), 1)

    def test_command_that_names_the_original(self):
        before = self.snapshot(); self.w("test_app.py", STRONG)
        self.assertIn("100%", self.go(test=f"cd {self.d.resolve()} && {self.CMD}")); self.assertEqual({k: v for k, v in self.snapshot().items() if "test_app" not in k}, {k: v for k, v in before.items() if "test_app" not in k})

    def test_a_missing_key_is_not_a_catch(self):
        test = "import os, unittest\nfrom app import grade\nclass T(unittest.TestCase):\n    def test_x(self): grade(1) == 'F' or os.environ['PAY_KEY']\n"
        self.w("test_app.py", test)
        with unittest.mock.patch.dict(os.environ, {"PAY_KEY": "x"}):
            out = self.go(code=1); self.assertIn("1 invalid", out); self.assertIn("PAY_KEY is used by this project", out)
            self.w("test_app.py", test.replace("grade(1) == 'F' or ", "")); self.assertIn("--env PAY_KEY=test", self.go(code=2))

    def test_timeout_kills_children(self):
        mark = self.out / "late"
        self.go("app.py", "--timeout", "1", test=f"grep -q '>= 50' app.py || {{ (sleep 2; touch '{mark}') & sleep 9; }}")
        time.sleep(2); self.assertFalse(mark.exists())


if __name__ == "__main__":
    unittest.main()
