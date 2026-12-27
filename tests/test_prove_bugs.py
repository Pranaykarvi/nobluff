import json, os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path
S = Path(__file__).resolve().parent.parent / "skills/prove-bugs/scripts/panel.py"

class T(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup); self.d = Path(t.name) / "proj"; self.d.mkdir(); self.env = {}
        (self.d / "app.py").write_text("def add(a, b):\n    return a - b\n")
        self.p("init"); self.p("start", "demo")
    def p(self, *a, code=0):
        r = subprocess.run([sys.executable, S, *a], cwd=self.d, capture_output=True, text=True, encoding="utf-8", env={**os.environ, "MY_API_KEY": "x", **self.env})
        self.assertEqual(r.returncode, code, r.stdout + r.stderr); return r.stdout + r.stderr
    def submit(self, n=1, **kw):
        f = dict(file="app.py", line=2, title="subtracts", trigger="add(1,2)", expected="3", actual="-1", severity="high"); f.update(kw)
        (self.d / "f.json").write_text(json.dumps([f] * n)); return "f.json"
    def proof(self, body, fid="F1"):
        (self.d / "proof.py").write_text(body); self.p("prove", fid, "proof.py")
    REAL = "import sys\nfrom app import add\nsys.exit(0 if add(1, 2) == 3 else 10)\n"
    def test_prove_fix_recheck(self):
        self.p("submit", "logic", self.submit(2)); self.p("dup", "F2", "F1"); self.proof(self.REAL)
        self.assertIn(": proven", self.p("verify", code=1)); self.assertIn("1 proven", self.p("report"))
        self.p("recheck", code=1)
        (self.d / "app.py").write_text("def add(a, b):\n    return a + b\n")
        self.assertIn("1/1 fixed", self.p("recheck"))
    def test_crash_is_not_a_proof(self):
        self.p("submit", "logic", self.submit()); self.proof("raise SystemError\n")
        self.assertIn("broken-proof", self.p("verify", code=2)); self.assertIn("0 proven", self.p("report"))
    def test_false_claim_not_reproduced(self):
        self.p("submit", "logic", self.submit()); self.proof("raise SystemExit(0)\n")
        self.assertIn("not-reproduced", self.p("verify"))
    def test_isolated_and_no_secrets(self):
        self.p("submit", "logic", self.submit())
        self.proof("import os,sys\nopen('app.py','w').write('')\nsys.exit(1 if 'MY_API_KEY' in os.environ else 10)\n")
        self.assertIn(": proven", self.p("verify", code=1)); self.assertIn("a - b", (self.d / "app.py").read_text())
    def test_src_layout_uses_the_copy(self):
        (self.d / "src/pkg").mkdir(parents=True); (self.d / "src/pkg/__init__.py").write_text("")
        self.p("submit", "logic", self.submit())
        self.proof("import os, sys, pkg\nsys.exit(10 if pkg.__file__.startswith(os.getcwd()) else 1)\n")
        self.assertIn(": proven", self.p("verify", code=1))
    def test_timeout(self):
        self.p("submit", "logic", self.submit()); self.proof("import time; time.sleep(9)\n")
        self.assertIn("broken-proof", self.p("verify", "--timeout", "1", code=2))
    def test_bad_input(self):
        self.p("submit", "logic", self.submit(file="nope.py"), code=2); self.p("submit", "logic", self.submit(severity="huge"), code=2)
        self.p("submit", "nobody", self.submit(), code=2); self.p("recheck", code=2); self.p("verify", code=2)
        self.p("submit", "logic", self.submit()); self.p("dup", "F1", "F1", code=2)
    def test_nothing_secret_reaches_a_proof(self):
        (self.d / ".env").write_text("K=1"); (self.d / "sub").mkdir(); (self.d / "sub/.env.local").write_text("K=1"); (self.d / ".env.example").write_text("K=")
        self.env = {"MONGO_URI": "mongodb://u:hunter2@h/db", "GITHUB_PAT": "ghp_zzz", "PLAIN": "ok"}
        self.p("submit", "logic", self.submit())
        self.proof("import os, sys\nbad = [f for f in ('.env', 'sub/.env.local') if os.path.exists(f)] + [k for k in ('MONGO_URI', 'GITHUB_PAT') if k in os.environ]\n"
                   "print(bad)\nsys.exit(10 if not bad and os.path.exists('.env.example') and 'PLAIN' in os.environ else 1)\n")
        out = self.p("verify", code=1); self.assertIn("GITHUB_PAT", out); self.assertIn("MONGO_URI", out); self.assertIn("sub/.env.local", out); self.assertNotIn("hunter2", out)
        self.p("verify", "--with-env-file", code=2); self.p("verify", "--keep-env", "GITHUB_PAT", code=2); self.p("verify", "--env", "GITHUB_PAT=x", code=2); self.p("verify", "--env", "bad", code=2)
    def test_links_never_lead_to_real_files(self):
        out = self.d.parent / "outside"; out.mkdir(); (out / "real.txt").write_text("mine"); (self.d / "sub").mkdir(); (self.d / "sub/v.txt").write_text("keep"); (self.d / "node_modules/x").mkdir(parents=True)
        for name, to in (("data", out), ("up", "../outside"), ("abs", self.d / "sub"), ("sneaky", "node_modules/../sub"), ("rel", "sub/v.txt"), ("dangling", "/nowhere/x")): (self.d / name).symlink_to(to)
        self.p("submit", "logic", self.submit())
        self.proof("import os, sys\nfor f in ('data/real.txt', 'up/real.txt', 'abs/v.txt', 'sneaky/v.txt', 'rel', 'dangling'):\n    os.makedirs(os.path.dirname(f) or '.', exist_ok=True)\n    open(f, 'w').write('changed')\n"
                   "sys.exit(10 if os.path.isdir('node_modules/x') and open('sub/v.txt').read() == 'changed' else 1)\n")
        self.assertIn("Left out 3 links that point outside the project: dangling, data, up", self.p("verify", code=1))
        self.assertEqual(((out / "real.txt").read_text(), (self.d / "sub/v.txt").read_text()), ("mine", "keep"))
    def test_timeout_leaves_nothing_running(self):
        mark = self.d.parent / "late"; self.p("submit", "logic", self.submit())
        self.proof(f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2.5); open({str(mark)!r}, \"w\")'])\ntime.sleep(9)\n")
        self.p("verify", "--timeout", "1", code=2); time.sleep(2.2); self.assertFalse(mark.exists())
    def test_exit_codes_with_broken_and_missing_proofs(self):
        self.p("submit", "logic", self.submit(2)); self.proof(self.REAL); self.proof("raise SystemError\n", "F2")
        self.assertIn("1 broken", self.p("verify", code=1))
        proofs = self.d / ".nobluff/panel/runs/1/proofs"; (proofs / "F1.py").unlink()
        self.p("report"); self.assertIn("missing", (proofs.parent / "report.md").read_text()); out = self.p("recheck", code=2); self.assertIn("missing", out); self.assertNotIn("Traceback", out)
        self.assertIn("missing", self.p("verify", code=2))
    def test_recheck_in_a_fresh_clone(self):
        self.p("submit", "logic", self.submit()); self.proof(self.REAL); self.p("verify", code=1); run = Path(".nobluff/panel/runs/1"); ci = self.d.parent / "ci"
        (ci / run).mkdir(parents=True); shutil.copy(self.d / "app.py", ci); shutil.copy(self.d / run / "findings.json", ci / run); shutil.copytree(self.d / run / "proofs", ci / run / "proofs")
        self.d = ci; self.assertIn("STILL BROKEN", self.p("recheck", code=1))
    def test_size_and_linked_state(self):
        self.p("submit", "logic", self.submit()); self.proof(self.REAL); (self.d / "media").mkdir(); (self.d / "media/a").write_text(""); os.truncate(self.d / "media/a", 3 * 1024 ** 3)
        self.assertIn("--leave-out media", self.p("verify", code=2)); self.p("verify", "--leave-out", "media", code=1)
        shutil.move(self.d / ".nobluff", self.d.parent / "state"); (self.d / ".nobluff").symlink_to(self.d.parent / "state"); self.assertIn("is a link", self.p("start", "x", code=2))
    def test_a_missing_key_proves_nothing(self):
        (self.d / "app.py").write_text("import os\ndef add(a, b):\n    return a + b if os.environ['PAY_KEY'] else 0\n"); self.env = {"PAY_KEY": "x"}
        self.p("submit", "logic", self.submit())
        self.proof("import sys\nfrom app import add\ntry: ok = add(1, 2) == 3\nexcept Exception as e: ok = print('failed:', e)\nsys.exit(0 if ok else 10)\n")
        out = self.p("verify", code=2); self.assertIn("broken-proof", out); self.assertIn("--env PAY_KEY=test", out)
        self.assertIn("not-reproduced", self.p("verify", "--env", "PAY_KEY=test"))
    def test_parallel_submits_are_all_kept(self):
        f = self.submit(); ps = [subprocess.Popen([sys.executable, S, "submit", "logic", f], cwd=self.d, stdout=subprocess.DEVNULL) for _ in range(6)]
        self.assertEqual([p.wait() for p in ps], [0] * 6); self.assertEqual(self.p("findings").count("subtracts"), 6)

if __name__ == "__main__": unittest.main()
