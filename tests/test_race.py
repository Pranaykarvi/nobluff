import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
SK = Path(__file__).resolve().parent.parent / "skills"
RACE = SK / "race/scripts/race.py"
WEAK = "import unittest\nfrom app import grade\nclass T(unittest.TestCase):\n    def test_runs(self):\n        self.assertIsNotNone(grade(90))\n"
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

class Race(Base):
    def test_race(self):
        out = self.r(RACE, "start", "g", "good", "bad"); lanes = dict(l.split(": ") for l in out.strip().splitlines())
        (Path(lanes["good"]) / "app.py").write_text("def grade(x):\n    return 'P' if x >= 40 else 'F'\n"); (Path(lanes["good"]) / "new.py").write_text("x = 1\n")
        (Path(lanes["bad"]) / "app.py").write_text("def grade(x):\n    return 'P' if x > 40 else 'F'\n")
        self.r(RACE, "score", "g", code=2)
        self.w(".nobluff/h/forty_passes.py", "from app import grade\nassert grade(40) == 'P'\n"); self.w(".nobluff/h/low_fails.py", "from app import grade\nassert grade(39) == 'F'\n")
        self.r(RACE, "seal", "g", ".nobluff/h")
        out = self.r(RACE, "score", "g", "--existing", f"{sys.executable} -m unittest -q test_app"); self.assertIn("leader: good", out); self.assertIn("1/2", out)
        self.r(RACE, "patch", "g", "good"); self.sh("git", "apply", ".nobluff/g-good.patch"); self.assertIn("40", (self.d / "app.py").read_text()); self.assertTrue((self.d / "new.py").exists())
        next(self.home.rglob("hidden/low_fails.py")).write_text("pass"); self.assertIn("changed after sealing", self.r(RACE, "score", "g", code=1))
        self.r(RACE, "clean", "g"); self.assertEqual(self.sh("git", "worktree", "list").stdout.count(b"\n"), 1)
    def lanes(self, *a): return dict(l.split(": ", 1) for l in self.r(RACE, "start", *a).splitlines() if l.startswith("l"))
    def listed(self): return self.sh("git", "worktree", "list", "--porcelain").stdout.decode()
    def test_other_worktrees_are_left_alone(self):
        other, away = self.d.parent / "usb", self.d.parent / "away"
        self.sh("git", "worktree", "add", "-q", "--detach", str(other)); other.rename(away)
        self.lanes("g", "l1"); self.r(RACE, "clean", "g")
        self.assertIn("usb", self.listed()); self.assertNotIn("lanes/l1", self.listed()); away.rename(other); subprocess.run(["git", "status"], cwd=other, check=True, capture_output=True)
    def test_failed_start_can_be_cleaned(self):
        self.w(".gitattributes", "app.py filter=broken\n"); self.commit("filter")
        self.sh("git", "config", "filter.broken.clean", "cat"); self.sh("git", "config", "filter.broken.smudge", "false"); self.sh("git", "config", "filter.broken.required", "true")
        self.assertIn("clean g", self.r(RACE, "start", "g", "l1", "l2", code=2)); self.assertIn("lanes/l1", self.listed())
        self.r(RACE, "score", "g", code=2); next(self.home.rglob("race.json")).unlink()
        self.r(RACE, "clean", "g"); self.assertNotIn("lanes/l1", self.listed()); self.assertEqual(list(self.home.rglob("race*/*")), [])
        self.r(RACE, "clean", "g", code=2); self.r(RACE, "start", "g", "l1", "--base", "nope", code=2); self.r(RACE, "start", "g", "l1", "l1", code=2)
    def test_lanes_hold_no_links_out_and_no_secrets(self):
        out = self.d.parent / "outside"; out.mkdir(); (out / "real.txt").write_text("mine"); self.w("sub/v.txt", "keep"); self.w(".env", "K=1")
        (self.d / "data").symlink_to(out); (self.d / "inner").symlink_to(self.d / "sub"); self.commit("links")
        lane = Path(self.lanes("g", "l1")["l1"])
        self.assertFalse(os.path.lexists(lane / "data")); self.assertFalse((lane / ".env").exists()); self.assertEqual((lane / "inner").resolve(), (lane / "sub").resolve())
        (lane / "app.py").write_text("x = 1\n"); (lane / "later").symlink_to(out)
        self.w(".nobluff/h/a.py", "import os\nassert not os.path.lexists('later') and not os.path.exists('.env') and 'MY_PAT' not in os.environ\nopen('inner/v.txt', 'w').write('changed')\n")
        os.environ["MY_PAT"] = "x"; self.addCleanup(os.environ.pop, "MY_PAT")
        self.r(RACE, "seal", "g", ".nobluff/h"); said = self.r(RACE, "score", "g", "-v", "--show-env"); self.assertIn("later", said); self.assertIn("MY_PAT", said)
        self.assertEqual((lane / "sub/v.txt").read_text(), "keep")
        self.r(RACE, "patch", "g", "l1"); patch = (self.d / ".nobluff/g-l1.patch").read_text(); self.assertIn("app.py", patch)
        for n in ("data", ".env", "inner"): self.assertNotIn(f"a/{n}", patch)
        self.r(RACE, "score", "g", "--existing", "no-such-command-here", code=2)
        self.r(RACE, "clean", "g"); self.assertEqual((out / "real.txt").read_text(), "mine")
    def test_changed_dependencies_are_reported(self):
        self.w(".gitignore", "node_modules\n.nobluff\n"); self.commit("ignore"); self.w("node_modules/left-pad/index.js", "1"); self.w("node_modules/other/index.js", "1")
        lane = Path(self.lanes("g", "l1")["l1"]); self.w(".nobluff/h/a.py", "pass\n"); self.r(RACE, "seal", "g", ".nobluff/h")
        self.w("node_modules/.cache/x", "1"); self.assertNotIn("CHECK THIS", self.r(RACE, "score", "g"))
        (lane / "node_modules/left-pad/index.js").write_text("changed"); out = self.r(RACE, "score", "g")
        self.assertIn("your real node_modules changed since the race started: left-pad.", out)
    def test_size(self):
        self.lanes("g", "l1"); self.w(".nobluff/h/a.py", "pass\n"); self.r(RACE, "seal", "g", ".nobluff/h")
        lane = next(self.home.rglob("lanes/l1")); (lane / "big").mkdir(); (lane / "big/a").write_text(""); os.truncate(lane / "big/a", 3 * 1024 ** 3)
        (self.d / "big").mkdir(); self.assertIn("--leave-out big", self.r(RACE, "score", "g", code=2))
    def test_submodules_and_missing_keys(self):
        lib = self.d.parent / "lib"; lib.mkdir(); (lib / "lib.py").write_text("v = 5\n"); here, self.d = self.d, lib; self.commit("lib", True); self.d = here
        self.sh("git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "lib"); self.commit("sub")
        lane = Path(self.lanes("g", "l1")["l1"]); self.assertTrue((lane / "lib/lib.py").exists()); (lane / "app.py").write_text("x = 2\n")
        self.w(".nobluff/h/a.py", "from lib.lib import v\nassert v == 5\n"); self.r(RACE, "seal", "g", ".nobluff/h"); self.r(RACE, "score", "g")
        self.r(RACE, "patch", "g", "l1"); patch = (self.d / ".nobluff/g-l1.patch").read_text(); self.assertIn("app.py", patch); self.assertNotIn("lib", patch)
        self.w(".nobluff/h/a.py", "import os\nos.environ['PAY_KEY']\n"); self.r(RACE, "seal", "g", ".nobluff/h"); os.environ["PAY_KEY"] = "x"; self.addCleanup(os.environ.pop, "PAY_KEY")
        self.assertIn("--env PAY_KEY=test", self.r(RACE, "score", "g", code=2)); self.r(RACE, "score", "g", "--env", "PAY_KEY=test"); self.r(RACE, "clean", "g")
    def test_the_users_staging_area_survives(self):
        self.w("app.py", "staged = 1\n"); self.sh("git", "add", "app.py"); before = (self.d / ".git/index").read_bytes()
        env = {"GIT_DIR": str(self.d / ".git"), "GIT_INDEX_FILE": str(self.d / ".git/index"), "GIT_WORK_TREE": str(self.d)}
        os.environ.update(env); self.addCleanup(lambda: [os.environ.pop(k, None) for k in env])
        self.lanes("g", "l1"); self.r(RACE, "clean", "g"); self.assertEqual((self.d / ".git/index").read_bytes(), before)

if __name__ == "__main__": unittest.main()
