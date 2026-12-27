"""Real runs use sleeps with several-fold differences, so a busy machine doesn't break them.
The finer rules are tested with made-up timings."""
import contextlib
import importlib.util
import io
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent.parent
PACK = HERE / "skills" / "speed-proof" / "scripts"
SPEED = (PACK if PACK.exists() else HERE / "scripts") / "speed.py"
spec = importlib.util.spec_from_file_location("speed", SPEED)
speed = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
spec.loader.exec_module(speed)



def startup():
    t = time.monotonic()
    subprocess.run([sys.executable, "-c", "pass"])
    return time.monotonic() - t


# Slow enough to stand out from Python's own start-up, which is long and uneven on some machines.
NAP = "%.2f" % min(0.6, max(0.1, 4 * sorted(startup() for _ in range(5))[2]))
SLOW = f"import time\ndef work(n):\n    time.sleep({NAP})\n    return n * 2\n"
FAST = SLOW.replace(NAP, "0")
WORK = "import sys\nfrom app import work\nprint(work(int((sys.argv + [5])[1])))\n"


class Repo(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve() / "repo"
        self.d.mkdir()
        self.git("init", "-q")
        self.write(".nobluff/work.py", WORK)

    def write(self, name, text):
        p = self.d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def git(self, *a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.d, check=True, capture_output=True, text=True).stdout

    def versions(self, old, new, name="app.py"):
        self.write(name, old)
        self.git("add", "--", name)
        self.git("commit", "-qm", "old")
        self.write(name, new)

    def speed(self, *a, code, cwd=None, old="HEAD", work=".nobluff/work.py"):
        for wait in (1, 5, 15, 30, 0):  # on a busy machine the honest answer can be "not settled", so wait for a quieter moment
            p = subprocess.run([sys.executable, str(SPEED), work, "--old", old, "--runs", "7", "--warmup", "1", "--max-noise", "1000", *map(str, a)],
                               cwd=cwd or self.d, capture_output=True, text=True)
            if p.returncode == code or "NOT SETTLED" not in p.stdout:
                break
            time.sleep(wait)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout + p.stderr


class Catches(Repo):
    def test_faster(self):
        self.versions(SLOW, FAST)
        out = self.speed(code=0)
        self.assertIn("\nFASTER\n", out)
        self.assertIn("Output matched", out)

    def test_slower(self):
        self.versions(FAST, SLOW)
        self.assertIn("\nSLOWER\n", self.speed("--claim", "not-slower", code=1))

    def test_two_refs_ignore_working_files(self):
        self.versions(SLOW, FAST)
        self.git("commit", "-qam", "new")
        self.write("app.py", "broken(")
        self.speed("--new", "HEAD", code=0, old="HEAD~1")

    def test_faster_but_wrong(self):
        self.versions(SLOW, FAST.replace("n * 2", "n * 2 + (n > 50)"))
        out = self.speed("--sizes", 10, 100, code=1)
        self.assertIn("WRONG OUTPUT at size 100", out)
        self.assertIn("old: 200\n   new: 201", out)

    def test_new_version_crashes_or_hangs(self):
        self.versions(FAST, "def work(n):\n    raise KeyError('boom')\n")
        self.assertIn("boom", self.speed(code=1))
        self.write("app.py", SLOW.replace(NAP, "30"))
        self.assertIn("ran past", self.speed("--timeout", 2, code=1))

    def test_files_left_behind_are_flagged(self):
        cached = f"import os, time\ndef work(n):\n    if not os.path.exists('c.txt'):\n        time.sleep({NAP})\n        open('c.txt', 'w').close()\n    return n * 2\n"
        self.versions(SLOW, cached)
        self.assertIn("leaves files behind (c.txt)", self.speed(code=0))
        self.assertFalse((self.d / "c.txt").exists())

    def test_memory_growth_is_flagged(self):
        hungry = "import time\ndef work(n):\n    x = b'1' * 40_000_000\n    return n * 2\n"
        self.versions(SLOW.replace(NAP, str(2 * float(NAP))), hungry)
        self.assertIn("peak memory went up", self.speed(code=0))


class FalseAlarms(Repo):
    def test_ignored_text_is_reported(self):
        self.versions(SLOW, FAST)
        self.write(".nobluff/work.py", WORK + "import time\nprint('took', time.time())\n")
        self.assertIn("output changes between runs", self.speed(code=2))
        self.assertIn("left out of the output check", self.speed("--ignore", r"took [\d.]+", code=0))

    def test_src_layout_in_subfolder_printing_its_own_path(self):
        self.versions(SLOW, FAST, "pkg/src/app.py")
        self.write(".nobluff/work.py", WORK + "import os\nprint(os.getcwd())\n")
        self.speed(code=0, cwd=self.d / "pkg", work="../.nobluff/work.py")

    def test_setup_and_workload_know_the_version_and_user_files_stay_untouched(self):
        self.versions(SLOW, FAST)
        self.write(".nobluff/work.py", WORK + "import os\nref = os.environ['NOBLUFF_REF']\nassert open('ref.txt').read().strip() == ref, ref\n"
                   "assert (ref == 'working') == os.getcwd().endswith('new')\nassert os.environ['NOBLUFF_REPO'] != os.getcwd()\n")
        self.write(".gitignore", "node_modules\n")
        self.write("node_modules/a.txt", "x")
        self.write("staged.txt", "x")
        self.git("add", "staged.txt")
        look = lambda: (self.git("status", "--porcelain"), sorted(str(p) for p in self.d.rglob("*") if ".git" not in p.parts))
        before = look()
        self.speed("--setup", 'rm node_modules/a.txt; echo "$NOBLUFF_REF" > ref.txt', code=0)
        self.assertEqual(before, look())


class CannotCheck(Repo):
    def test_bad_input(self):
        self.versions(SLOW, FAST)
        self.speed(code=2, work="missing.py")
        self.speed(code=2, old="nope")
        self.speed("--runs", 2, code=2)
        self.speed("--sizes", 0, code=2)
        self.speed("--ignore", "(", code=2)

    def test_same_code(self):
        self.versions(SLOW, SLOW)
        self.assertIn("nothing to compare", self.speed(code=2))

    def test_silent_workload(self):
        self.versions(SLOW, FAST)
        self.write(".nobluff/work.py", WORK.replace("print", "str"))
        self.assertIn("printed nothing", self.speed(code=2))

    def test_old_version_fails(self):
        self.versions("def work(n):\n    raise KeyError('x')\n", FAST)
        self.assertIn("the old version failed", self.speed(code=2))

    def test_noisy_machine_refuses(self):
        self.versions("import random, time\ndef work(n):\n    time.sleep(random.random() / 5)\n    return n\n", "def work(n):\n    return n\n")
        out = self.speed("--max-noise", 0.01, code=2)
        self.assertIn("too noisy", out)
        self.assertNotIn("FASTER", out)

    def test_outside_git(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "w.py").write_text("print(1)")
            env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(Path(t).parent)}
            p = subprocess.run([sys.executable, str(SPEED), "w.py", "--old", "HEAD"], cwd=t, env=env, capture_output=True)
            self.assertEqual(p.returncode, 2)


class Maths(unittest.TestCase):
    def test_drift_cancels(self):
        rng = random.Random(3)
        drift = [1 + i / 10 for i in range(15)]  # the machine gets 2.4x slower during the run
        old = [d * rng.uniform(0.99, 1.01) for d in drift]
        new = [d * rng.uniform(0.99, 1.01) for d in drift]
        lo, mid, hi = speed.interval(old, new, 0.05)
        self.assertEqual(speed.judge(lo, mid, hi, 0.02, 0.05), "SAME")
        lo, mid, hi = speed.interval(old, [x * 0.7 for x in new], 0.05)
        self.assertEqual(speed.judge(lo, mid, hi, 0.02, 0.05), "FASTER")

    @mock.patch.object(speed, "RESAMPLES", 1500)
    def test_rarely_calls_noise_a_win(self):
        wrong = 0
        for seed in range(60):
            rng = random.Random(seed)
            a, b, c, d = ([rng.lognormvariate(0, 0.08) for _ in range(15)] for _ in range(4))
            lo, _, hi = speed.interval(a, b, 0.05)
            wrong += speed.judge(*speed.interval(c, d, 0.05), max(hi, 1 / lo) - 1, 0.05) in ("FASTER", "SLOWER")
        self.assertLessEqual(wrong, 3)

    def test_judge(self):
        self.assertEqual(speed.judge(0.96, 0.97, 0.98, 0.01, 0.05), "SAME")
        self.assertEqual(speed.judge(0.80, 0.90, 0.95, 0.20, 0.05), "UNCLEAR")
        self.assertEqual(speed.judge(1.20, 1.30, 1.40, 0.10, 0.05), "SLOWER")
        self.assertEqual(speed.judge(0.90, 0.94, 0.98, 0.01, 0.05), "FASTER?")
        self.assertEqual(speed.judge(1.02, 1.06, 1.10, 0.01, 0.05), "SLOWER?")

    def test_overall(self):
        code = lambda kinds, claim="faster": speed.overall(kinds, [1, 10][:len(kinds)], claim)[1]
        self.assertEqual(code(["UNCLEAR", "FASTER"]), 0)
        self.assertEqual(code(["FASTER", "SAME"]), 1)
        self.assertEqual(code(["FASTER", "SLOWER"]), 1)
        self.assertEqual(code(["FASTER", "NOISY"]), 2)
        self.assertEqual(code(["SAME", "UNCLEAR"]), 2)
        self.assertEqual(code(["SAME", "FASTER?"]), 2)
        self.assertEqual(code(["SLOWER?", "FASTER"]), 2)
        self.assertEqual(code(["UNCLEAR"], "not-slower"), 2)
        self.assertEqual(code(["SAME", "FASTER"], "not-slower"), 0)

    def test_headline_accounts_for_every_size(self):
        for kinds in (["SLOWER", "NOISY", "FASTER"], ["FASTER", "NOISY", "SAME"], ["UNCLEAR", "SAME", "FASTER"]):
            line = speed.overall(kinds, [11, 22, 33], "faster")[0]
            for size, kind in zip((11, 22, 33), kinds):
                self.assertIn(f"{speed.WORDS[kind]} at size {size}", line)


class MadeUpTimings(Repo):
    """Real git copies and reporting, but the seconds come from a function."""

    def fake(self, times, *a, code, output=lambda who, n: str(n)):
        self.versions("x = 1\n", "x = 2\n")
        rng = random.Random(5)

        def run(bench, v, size, warm=False):
            wall, cpu = times(v.label, size, rng)
            return output(v.label, size), {"wall": wall, "cpu": cpu, "mem": 1}

        out, here = io.StringIO(), os.getcwd()
        argv = ["speed.py", ".nobluff/work.py", "--old", "HEAD", *map(str, a)]
        try:
            os.chdir(self.d)
            with mock.patch.object(speed.Bench, "run", run), mock.patch.object(speed, "RESAMPLES", 500), mock.patch.object(sys, "argv", argv), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                got = speed.main()
        finally:
            os.chdir(here)
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    @staticmethod
    def steady(seconds):
        def times(who, n, rng):
            t = seconds(who, n) * rng.uniform(0.995, 1.005)
            return t, t
        return times

    def test_harmless_change_is_not_a_win_or_a_loss(self):
        same = self.steady(lambda who, n: 1)
        self.assertIn("NOT FASTER: no real difference", self.fake(same, code=1))

    def test_harmless_change_passes_not_slower(self):
        self.assertIn("NOT SLOWER", self.fake(self.steady(lambda who, n: 1), "--claim", "not-slower", code=0))

    def test_wins_small_loses_large(self):
        out = self.fake(self.steady(lambda who, n: 1 if who == "old" else 0.02 * n), "--sizes", 10, 100, code=1)
        self.assertIn("MIXED: faster at size 10; slower at size 100", out)
        self.assertIn("size 10 -> 100 (10x more): old time 1x, new time 10x", out)

    def test_shrinking_lead_is_flagged(self):
        out = self.fake(self.steady(lambda who, n: 1 if who == "old" else 0.004 * n), "--sizes", 10, 100, code=0)
        self.assertIn("the lead shrinks", out)

    def test_wrong_output_can_still_be_timed(self):
        times = self.steady(lambda who, n: 1 if who == "old" else 0.5)
        wrong = lambda who, n: f"a\nrow {n}{who if n > 10 else ''}"
        out = self.fake(times, "--sizes", 10, 100, "--keep-timing", code=1, output=wrong)
        self.assertIn("line 2 is the first of 1 that differ\n   old: row 100old\n   new: row 100new", out)
        self.assertIn("WRONG OUTPUT at size 100. Timing only", out)
        self.assertIn("size 100: FASTER", out)
        self.assertNotIn("Output matched", out)

    def test_wrong_output_stops_by_default(self):
        out = self.fake(self.steady(lambda who, n: 1), code=1, output=lambda who, n: who)
        self.assertIn("--keep-timing", out)
        self.assertNotIn("medians", out)

    def test_checksums_get_a_hint(self):
        out = self.fake(self.steady(lambda who, n: 1), code=1, output=lambda who, n: ("a" if who == "old" else "b") * 64)
        self.assertIn("look like checksums", out)

    def test_cpu_stands_in_when_wall_is_noisy(self):
        def times(who, n, rng):
            cpu = (1 if who == "old" else 0.5) * rng.uniform(0.99, 1.01)
            return cpu * rng.uniform(1, 2.4), cpu
        out = self.fake(times, "--max-noise", 6, code=0)
        self.assertIn("FASTER by CPU time (wall time too noisy", out)
        self.assertIn("can't see waiting", out)

    def test_cpu_does_not_stand_in_for_waiting(self):
        def times(who, n, rng):
            return rng.uniform(1, 3), (0.1 if who == "old" else 0.05) * rng.uniform(0.99, 1.01)
        out = self.fake(times, "--max-noise", 6, code=2)
        self.assertNotIn("by CPU time", out)
        self.assertIn("CPU time can't stand in", out)
        self.assertIn("too noisy to tell", out)
        self.assertIn("medians: wall", out)

    def test_too_little_work_is_flagged(self):
        times = self.steady(lambda who, n: 0.1 + (0.0005 if who == "old" else 0.0001) * n)
        self.assertIn("too little work", self.fake(times, "--sizes", 10, 100, "--startup-size", 1, code=0))

    def test_enough_work_is_not_flagged(self):
        times = self.steady(lambda who, n: 0.1 + (0.005 if who == "old" else 0.002) * n)
        out = self.fake(times, "--sizes", 100, 1000, "--startup-size", 1, code=0)
        self.assertNotIn("too little work", out)
        self.assertNotIn("mostly start-up", out)


    def test_estimate_covers_every_size_and_warm_up(self):
        out, clock = io.StringIO(), [0.0]
        sizes, spent = (1, 10), lambda n: 0.1 * n

        def run(bench, v, size, warm=False):
            clock[0] += spent(size)
            return str(size), {"wall": spent(size), "cpu": spent(size), "mem": 1}
        self.versions("x = 1\n", "x = 2\n")
        here = os.getcwd()
        try:
            os.chdir(self.d)
            with mock.patch.object(speed.Bench, "run", run), mock.patch.object(speed, "RESAMPLES", 200), mock.patch.object(sys, "argv", ["speed.py", ".nobluff/work.py", "--old", "HEAD", "--sizes", "1", "10"]), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(out):
                speed.main()
        finally:
            os.chdir(here)
        said = int(re.search(r"whole run takes roughly (\d+)s", out.getvalue())[1])
        self.assertAlmostEqual(clock[0], 66 * sum(map(spent, sizes)), 3)
        self.assertLess(abs(said - clock[0]), 0.15 * clock[0] + 3, out.getvalue())

    def noisy(self, *a):
        runs = []

        def times(who, n, rng):
            runs.append(who)
            return rng.uniform(1, 4), 0.1
        return self.fake(times, *a, code=2), runs

    def test_noise_is_noticed_early_with_a_way_forward(self):
        out, runs = self.noisy("--max-noise", 10)
        self.assertLess(len(runs), 20)
        self.assertIn("TOO NOISY, stopped after 10 of 60 timed runs", out)
        self.assertIn("more work per run", out)
        self.assertIn("fewer other programs", out)
        self.assertRegex(out, r"more runs: --runs \d+ .* in about [\d.]+(s|m \d\ds|h)")

    def test_one_slow_run_does_not_stop_it(self):
        seen = []

        def times(who, n, rng):
            seen.append(who)
            t = (3 if len(seen) == 6 else 1 if who == "old" else 0.5) * rng.uniform(0.99, 1.01)
            return t, t
        self.assertIn("\nFASTER\n", self.fake(times, code=0))

    def test_noise_at_one_size_leaves_the_others(self):
        def times(who, n, rng):
            t = rng.uniform(1, 4) if n == 10 else 1 if who == "old" else 0.5
            return t, t
        out = self.fake(times, "--sizes", 10, 100, "--max-noise", 10, "--startup-size", 1, code=2)
        self.assertIn("size 100: FASTER", out)
        self.assertIn("NOT SETTLED", out)


class Safe(Repo):
    def test_copies_cannot_reach_out_and_secrets_stay_behind(self):
        """A linked folder, a tracked .env and shell credentials, with code that tries to use all three."""
        far = self.d.parent / "far"
        far.mkdir()
        (self.d / "data").symlink_to(far)
        self.write("real/in.txt", "kept")
        (self.d / "near").symlink_to(self.d / "real")
        self.write(".env", "SHOP_TOKEN=from-file\n")
        self.write(".env.example", "x")
        self.git("add", "data", "near", "real", ".env", ".env.example")
        reach = ("import os, pathlib\ndef touch():\n"
                 "    pathlib.Path('near/made.txt').write_text('x')\n"
                 "    try: pathlib.Path('data/hit').write_text('x')\n    except OSError: pass\n"
                 "    return sorted(k for k in os.environ if k.startswith('AA_')), os.path.exists('.env'), os.path.exists('.env.example'), os.path.exists('near/in.txt')\n")
        self.versions(reach + SLOW, reach + FAST)
        self.write(".nobluff/work.py", "import app\napp.work(1)\nprint(app.touch())\n")
        given = {"AA_API_KEY": "hush-1", "AA_URL": "postgres://u:hush-2@db/x", "AA_KEEP_TOKEN": "a", "AA_PLAIN": "b"}
        with mock.patch.dict(os.environ, given):
            out = self.speed("--show-env", "--keep-env", "AA_KEEP_TOKEN", "--env", "AA_SET_KEY=c", code=0)
        self.assertEqual((list(far.iterdir()), [p.name for p in (self.d / "real").iterdir()]), ([], ["in.txt"]))
        self.assertIn("Left out 1 link that points outside the project: data", out)
        self.assertIn("Left out files that may hold secrets: .env (", out)
        self.assertRegex(out, r"Not passed to the code being run: .*AA_API_KEY.*AA_URL")
        self.assertNotIn("hush", out)

    def test_data_and_missing_variable(self):
        """Ignored data is copied on request. A run that names a left-out variable proves nothing."""
        self.write(".gitignore", "big/\n")
        self.write("big/rows.txt", "7")
        read = "\ndef rows():\n    return open('big/rows.txt').read()\n"
        self.versions(SLOW + read, FAST + read)
        self.write(".nobluff/work.py", "import app\nprint(app.work(1), app.rows())\n")
        self.speed("--data", "../repo/big/", code=0)
        self.write("app.py", "import os\ndef work(n):\n    return os.environ['AA_PAY_KEY']\ndef rows(): pass\n")
        with mock.patch.dict(os.environ, {"AA_PAY_KEY": "hush"}):
            out = self.speed("--data", "big", code=2)
        self.assertIn("--env AA_PAY_KEY=test", out)
        self.assertNotIn("NEW VERSION BROKE", out)

    def test_too_big_to_copy(self):
        self.versions(SLOW, FAST)
        with open(self.d / "huge.bin", "wb") as f:
            f.truncate(3 * 10**9)  # takes no room on disk
        out = self.speed(code=2)
        self.assertRegex(out, r"GB.*huge\.bin.*--big")


if __name__ == "__main__":
    unittest.main()
