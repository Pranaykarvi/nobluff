"""Attacks on the shared safety block (tools/safety.py), then one real attack on every script that carries it."""
import argparse, contextlib, importlib.util, io, json, os, shutil, signal, subprocess, sys, tempfile, time, unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

PACK = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("safety", PACK / "tools/safety.py")
safety = importlib.util.module_from_spec(spec)
spec.loader.exec_module(safety)
Safety = safety.Safety
PLAIN = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "HOME", "TMPDIR")}
GIT = {**PLAIN, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.top = Path(t.name).resolve()
        self.d, self.real = self.top / "proj", self.top / "real"
        self.d.mkdir()
        self.real.mkdir()
        (self.real / "c.txt").write_text("canary")
        self.w("app.py", "x = 1\n")
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, s, signal.getsignal(s))

    def w(self, f, s=""):
        (self.d / f).parent.mkdir(parents=True, exist_ok=True)
        (self.d / f).write_text(s)

    def ln(self, name, to):
        (self.d / name).parent.mkdir(parents=True, exist_ok=True)
        (self.d / name).symlink_to(to)

    def git(self, *a, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "protocol.file.allow=always", "-c", "core.fsync=none", *a],
                              cwd=cwd or self.d, env=GIT, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, cwd=None):
        self.git("init", "-q", cwd=cwd)
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-qm", "x", cwd=cwd)

    def safe(self, *options, root=None):
        ap = argparse.ArgumentParser()
        Safety.options(ap)
        return Safety(root or self.d, ap.parse_args(options))

    def quiet(self, f, *a, **k):
        """(result, what was printed, exit code)"""
        err, res, code = io.StringIO(), None, None
        with contextlib.redirect_stderr(err):
            try:
                res = f(*a, **k)
            except SystemExit as e:
                code = e.code
        return res, err.getvalue(), code

    def copied(self, ref=None, *options):
        s, to = self.safe(*options), self.top / f"copy{len(list(self.top.iterdir()))}"
        _, said, code = self.quiet(s.git_copy, ref, to) if ref else self.quiet(s.copy, to)
        self.assertIsNone(code, said)
        return to, said

    def refused(self, f, *a, **k):
        _, said, code = self.quiet(f, *a, **k)
        self.assertEqual(code, 2, said)
        return said


class Copies(Base):
    def test_links(self):
        self.w("data/keep.txt", "keep")
        for name, to in (("ext", self.real), ("extfile", self.real / "c.txt"), ("one", "two"), ("two", "three"), ("three", self.real), ("rel", "../real"),
                         ("sub/round", "../../proj/data"), ("abs", self.d / "data"), ("loop1", "loop2"), ("loop2", "loop1"), ("nowhere", "none"), ("newfile", self.real / "new"),
                         ("deep", "ext/c.txt"), ("dots", "data/../data")):
            self.ln(name, to)
        os.mkfifo(self.d / "pipe")
        self.commit() if (self.d / "pipe").unlink() is None else None
        os.mkfifo(self.d / "pipe")
        for ref in (None, "HEAD"):
            copy, said = self.copied(ref)
            self.assertRegex(said, r"Left out \d+ links that point outside the project: ")
            self.assertFalse((copy / "pipe").exists())
            for p in copy.rglob("*"):
                self.assertTrue(Safety.under(os.path.realpath(p), str(copy)), p)
            for n in ("sub/round", "abs", "dots"):
                self.assertEqual((copy / n).resolve(), copy / "data", n)

    def test_strange_names_modes_and_vanished_files(self):
        for n in ("with space", "-dash", "q'uo\"te", "new\nline", "é"):
            self.w(n, "a")
        self.w("ro/x", "a")
        (self.d / "ro/x").chmod(0o444)
        self.commit()
        s = self.safe()
        files = s.survey()
        for ref in (None, "HEAD"):
            copy, _ = self.copied(ref)
            self.assertEqual({p.name for p in copy.iterdir()}, {"app.py", "with space", "-dash", "q'uo\"te", "new\nline", "é", "ro"})
        s.target(copy, "ro/x").write_text("b")
        (self.d / "é").unlink()
        self.assertEqual(self.quiet(s.copy, self.top / "late", files)[2], None)

    def test_env_files(self):
        others = [".netrc", ".pypirc", ".pgpass", ".git-credentials", "id_rsa", "keys/id_ed25519", "home/.aws/credentials", "prod.env", ".envrc.local", ".dev.vars", ".ENV.Production", "sub/.npmrc", ".env-prod", "x/.kube/config", "x/.docker/config.json", "service-account-prod.json", "tls.key", "tls.pem"]
        kept = [".env-example", "cert.pem", "slides.key", "kube/config", "id_rsa.pub", "example.env", ".npmrc", ".env.local.example", "credentials"]
        for n in (".env", ".envrc", ".env.local", "sub/.env", ".env.example", ".environment", *others, *kept):
            self.w(n, "//r/:_authToken=x" if n == "sub/.npmrc" else "-----BEGIN EC PRIVATE KEY-----" if n.startswith("tls") else "K=1")
        self.commit()
        for ref in (None, "HEAD"):
            copy, said = self.copied(ref)
            here = {str(p.relative_to(copy)) for p in copy.rglob("*") if p.is_file()}
            self.assertEqual(here, {".env.example", ".environment", "app.py", *kept})
            self.assertTrue(all(n in said for n in others[:8]))
            self.assertTrue((self.copied(ref, "--with-env-file")[0] / ".env").exists())

    def test_tracked_test_keys_are_kept(self):
        key = "-----BEGIN PRIVATE KEY-----"
        for n in ("tests/certs/a.key", "pkg/fixtures/id_rsa", "deploy/b.key", "tests/.env"):
            self.w(n, key)
        self.commit()
        self.w("tests/new.key", key)
        for ref in (None, "HEAD"):
            copy, said = self.copied(ref)
            here = {str(p.relative_to(copy)) for p in copy.rglob("*") if p.is_file()}
            self.assertEqual(here, {"app.py", "tests/certs/a.key", "pkg/fixtures/id_rsa"})
            self.assertIn("Copied 2 test keys that git tracks: pkg/fixtures/id_rsa, tests/certs/a.key", said)
            self.assertIn("deploy/b.key", said)
            copy, said = self.copied(ref, "--keep-file", str(self.d / "deploy/b.key"), "--keep-file", str(self.d / "tests/.env"))
            self.assertTrue((copy / "deploy/b.key").exists() and (copy / "tests/.env").exists())
        self.assertFalse((self.copied()[0] / "tests/new.key").exists())
        self.refused(self.safe, "--keep-file", "/etc/hosts")

    def test_virtual_environments(self):
        self.w("my-env/pyvenv.cfg")
        self.w("my-env/lib/x.py")
        self.ln("my-env/bin/python", sys.executable)
        self.ln("tool", "my-env/bin/python")
        self.w(".env/pyvenv.cfg")
        self.w("venv/source.py", "mine")
        copy, said = self.copied()
        self.assertEqual(said, "")
        self.assertEqual(os.readlink(copy / "my-env"), str(self.d / "my-env"))
        self.assertTrue((copy / ".env").is_symlink() and os.path.lexists(copy / "tool"))
        self.assertFalse((copy / "venv").is_symlink())
        self.assertEqual((copy / "venv/source.py").read_text(), "mine")

    def test_node_modules(self):
        self.w("node_modules/left/index.js", "1")
        self.assertTrue((self.copied()[0] / "node_modules").is_symlink())
        self.w("node_modules/@s/other/index.js", "1")
        self.w("node_modules/.cache/x", "1")
        self.w("packages/a/cli.js", "a")
        self.ln("node_modules/a", "../packages/a")
        self.ln("node_modules/@s/b", "../../packages/a")
        self.ln("node_modules/.bin/a", "../a/cli.js")
        self.ln("node_modules/.bin/left", "../left/index.js")
        self.ln("packages/a/node_modules/self", "../../a")
        copy = self.copied()[0]
        for n in ("node_modules/a", "node_modules/@s/b", "packages/a/node_modules/self"):
            self.assertEqual((copy / n).resolve(), copy / "packages/a", n)
        self.assertEqual((copy / "node_modules/.bin/a").resolve(), copy / "packages/a/cli.js")
        for n in ("left", "@s/other", ".bin/left"):
            self.assertEqual((copy / "node_modules" / n).resolve(), (self.d / "node_modules" / n).resolve())
        self.assertFalse((copy / "node_modules/.cache").exists())

    def test_submodules(self):
        lib = self.top / "lib"
        lib.mkdir()
        (lib / "lib.py").write_text("v = 1\n")
        (lib / "out").symlink_to(self.real)
        self.commit(lib)
        self.git("init", "-q")
        self.git("submodule", "add", "-q", str(lib), "libs/lib")
        self.commit()
        old = self.git("rev-parse", "HEAD")
        (self.d / "libs/lib/lib.py").write_text("v = 2\n")
        self.git("commit", "-qam", "two", cwd=self.d / "libs/lib")
        self.commit()
        for ref, v in ((None, 2), ("HEAD", 2), (old, 1)):
            copy, said = self.copied(ref)
            self.assertEqual((copy / "libs/lib/lib.py").read_text(), f"v = {v}\n")
            self.assertIn("libs/lib/out", said)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_subfolder_of_a_repo_and_user_index(self):
        self.w("pkg/m.py", "1")
        self.commit()
        self.w("pkg/m.py", "2")
        before = (self.d / ".git/index").read_bytes()
        to = self.top / "c"
        self.safe(root=self.d / "pkg").git_copy("HEAD", to)
        self.assertEqual((os.listdir(to), (to / "m.py").read_text(), (self.d / ".git/index").read_bytes()), (["m.py"], "1", before))

    def test_size(self):
        self.w("media/raw/a")
        os.truncate(self.d / "media/raw/a", 3 * 1024 ** 3)
        s = self.safe()
        said = self.refused(s.check_size, [(s.survey(), 2)])
        self.assertIn("6.0 GB", said)
        self.assertIn("--leave-out media/raw", said)
        self.safe("--big").check_size([(s.survey(), 2)])
        s = self.safe("--leave-out", str(self.d / "media") + "/")
        s.check_size([(s.survey(), 2)])

    def test_unreadable_folder_and_temp_inside_the_project(self):
        self.refused(self.safe().copy, self.d / "copy")
        with mock.patch.object(safety.tempfile, "gettempdir", lambda: str(self.d)):
            self.refused(self.safe().temp().__enter__)


class Paths(Base):
    def test_paths_from_the_user(self):
        self.w("data/x")
        self.ln("ext", self.real)
        (self.top / "ln").symlink_to(self.top)
        s, here = self.safe(), os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.d)
        for p in ("data", "data/", "../proj/data", str(self.d / "data"), str(self.top / "ln/proj/data") + "/", "./data/../data"):
            self.assertEqual(s.inside(p), "data", p)
        for p in ("..", "/etc", "ext", "ext/c.txt", "../proj2", "data/../../real"):
            self.refused(s.inside, p)

    def test_writes_in_a_copy(self):
        copy = self.top / "copy"
        copy.mkdir()
        (copy / "ext").symlink_to(self.real)
        (copy / "file").symlink_to(self.real / "c.txt")
        s = self.safe()
        for rel in ("ext/c.txt", "../real/c.txt", self.real / "c.txt", ".", "ext/new/deep"):
            self.refused(s.target, copy, rel)
        s.target(copy, "file").write_text("new")
        self.assertEqual((self.real / "c.txt").read_text(), "canary")

    def test_state_folder(self):
        s = self.safe()
        s.state(self.d / ".nobluff/a/b.json")
        self.w(".nobluff/a/x")
        for link, to, p in (("dangling.json", self.real / "none", "dangling.json"), ("dir", self.real, "dir/x.json"), ("back", "..", "back/app.py")):
            self.ln(".nobluff/" + link, to)
            self.refused(s.state, self.d / ".nobluff" / p)
        self.refused(s.state, self.d / "app.py")
        shutil.rmtree(self.d / ".nobluff")
        for to in (self.real, self.real / "none"):
            self.ln(".nobluff", to)
            self.refused(s.state)
            (self.d / ".nobluff").unlink()


class Environment(Base):
    def env(self, *options, cwd=None, **shell):
        with mock.patch.dict(os.environ, {**PLAIN, **{k: str(v) for k, v in shell.items()}}, clear=True):
            s = self.safe(*options)
            self.s = s
            env, said, code = self.quiet(s.env, self.top / "copy", cwd)
            self.assertIsNone(code, said)
            return env, said

    def test_paths_point_at_the_copy(self):
        ln, d, copy = self.top / "ln", self.d, str(self.top / "copy")
        ln.symlink_to(self.top)
        env, _ = self.env(PWD=ln / "proj", OLDPWD=self.real, INIT_CWD=f"{d}/sub", APP_HOME=f"{ln}/proj", PATH=f"/usr/bin:{d}/.venv/bin:/bin", PYTHONPATH=f"{d}/lib:/opt/x:src",
                          CFLAGS=f"-I{d}/inc -O2", DB_FILE=f"sqlite:///{d}/a.db", DSNX=f"file://{d}/b.db", SIB=f"{d}2/x", OTHER=f"/mnt{d}", BOTH=f"a={d},b={ln}/proj/z")
        self.assertEqual({k: env.get(k) for k in ("PWD", "OLDPWD", "INIT_CWD", "APP_HOME", "PATH", "PYTHONPATH", "CFLAGS", "DB_FILE", "DSNX", "SIB", "OTHER", "BOTH")}, {
            "PWD": copy, "OLDPWD": None, "INIT_CWD": copy + "/sub", "APP_HOME": copy, "PATH": f"/usr/bin:{copy}/.venv/bin:/bin", "PYTHONPATH": f"{copy}:{copy}/src:{copy}/lib:/opt/x:src",
            "CFLAGS": f"-I{copy}/inc -O2", "DB_FILE": f"sqlite:///{copy}/a.db", "DSNX": f"file://{copy}/b.db", "SIB": f"{d}2/x", "OTHER": f"/mnt{d}", "BOTH": f"a={copy},b={copy}/z"})
        self.assertEqual(self.env("--env", f"HERE={d}/x")[0]["HERE"], copy + "/x")

    def test_data_files_outside_are_dropped(self):
        for n in ("a.db", "b.json", "ca.pem"):
            (self.real / n).write_text("x")
        env, said = self.env("--show-env", A=self.real / "a.db", B=self.real / "b.json", C=f"sqlite:///{self.real}/none.db", D="../real/a.db", E=f"file://{self.real}/new.db", CERT=self.real / "ca.pem",
                             F="sqlite:///local.db", DATABASE_URL="sqlite://", G="sqlite:///:memory:", H="data.db", I="https://x/a.json")
        self.assertEqual({k for k in "ABCDEFGHI" if k in env}, set("FGHI"))
        self.assertTrue({"CERT", "DATABASE_URL"} <= set(env))
        self.assertIn("name real files outside the project: A, B, C, D, E", said)

    def test_credential_names(self):
        bad = ("AWS_SECRET_ACCESS_KEY AWS_PROFILE DB_PASSWORD GITHUB_PAT DB_PASS STRIPE_SK MY_PWD ENCRYPTION_SALT PGPASSWORD PGHOST API_KEY npm_config__authToken SENTRY_DSN GOOGLE_APPLICATION_CREDENTIALS "
               "DATABASE_URL REDIS_HOST MONGO_URI SSH_AUTH_SOCK MYDBPASSWORD CACHE_REDIS_URL").split()
        good = "TOKENIZERS_PARALLELISM KEYBOARD GIT_AUTHOR_NAME COMPASS PATTERN MONKEY AWS_REGION FEATURE_X PATH_X".split()
        env, said = self.env(**{k: "zzz9" for k in bad + good})
        self.assertEqual({k for k in bad if k in env}, set())
        self.assertEqual({k for k in good if k not in env}, set())
        self.assertNotIn("zzz9", said)
        env, _ = self.env(MAX_TOKENS="4096", DB_POOL_SIZE="5", KEY_CACHE_TTL="60", REDIS_ENABLED="true", DB_PASSWORD="1234")
        self.assertEqual({k for k in ("MAX_TOKENS", "DB_POOL_SIZE", "KEY_CACHE_TTL", "REDIS_ENABLED", "DB_PASSWORD") if k not in env}, {"DB_PASSWORD"})

    def test_credentials_in_values(self):
        bad = ["https://user:pw@h/x", "https://tok@h/x", "postgres://u:a/b@h/d", "redis://:pw@h", "u:pw@tcp(h:3306)/d", "Server=h;Password=x;", "https://h/x?token=abc", "ghp_abc", "-----BEGIN RSA PRIVATE KEY-----"]
        good = ["https://h:80/x", "https://h/@scope/x", "ssh://git@h/x", "me@h.com", "https://h/x?page=2", "a:b"]
        env, said = self.env(**{f"BAD{i}": v for i, v in enumerate(bad)}, **{f"GOOD{i}": v for i, v in enumerate(good)})
        self.assertEqual([bad[int(k[3:])] for k in env if k.startswith("BAD")], [])
        self.assertEqual(len([k for k in env if k.startswith("GOOD")]), len(good))

    def test_the_notice_is_one_line_and_names_only_what_the_code_reads(self):
        for i, n in enumerate(("scripts/a.py", "docs/a.py", ".github/workflows/a.yml", "tools/ci/x.sh")):
            self.w(n, "GH_TOKEN")
        self.w("tests/test_x.py", "NAMES = ['GH_TOKEN']\nos.environ['TEST_KEY'] + os.environ.get('GET_KEY')\n")
        shell = dict(GH_TOKEN="x", A_KEY="x", TEST_KEY="x", GET_KEY="x")
        self.assertEqual(self.env(**shell)[1], "GET_KEY, TEST_KEY are used by this project and were left out. Pass a test value: --env GET_KEY=test (4 variables left out in all; --show-env lists them)\n")
        shutil.rmtree(self.d / "tests")
        self.assertEqual(self.env(**shell)[1], "Left out 4 variables that may be logins or name real data (--show-env lists them)\n")
        self.assertIn("Not passed to the code being run: A_KEY, GET_KEY, GH_TOKEN, TEST_KEY", self.env("--show-env", **shell)[1])

    def test_used_names_come_first_and_spoil_a_result(self):
        self.w("pay.py", "import os\nkey = os.environ['PAYMENT_API_KEY']\n")
        env, said = self.env(PAYMENT_API_KEY="zzz", AAA_TOKEN="zzz")
        self.assertRegex(said, r"\APAYMENT_API_KEY is used by this project and was left out\. Pass a test value: --env PAYMENT_API_KEY=test \(2 variables left out in all; --show-env lists them\)\n\Z")
        self.assertEqual(self.s.missing("KeyError: 'PAYMENT_API_KEY'", None), ["PAYMENT_API_KEY"])
        self.assertEqual(self.s.missing("PAYMENT_API_KEY_2 AAA_TOKENS"), [])
        env, said = self.env("--env", "PAYMENT_API_KEY=test", "--keep-env", "AAA_TOKEN", PAYMENT_API_KEY="zzz", AAA_TOKEN="yyy")
        self.assertEqual((env["PAYMENT_API_KEY"], env["AAA_TOKEN"], said), ("test", "yyy", ""))
        self.refused(self.safe, "--env", "BAD")
        with mock.patch.dict(os.environ, {"PAYMENT_API_KEY": "zzz"}):
            said = self.quiet(Safety(self.d, hint="Pass it on: --keep-env {name}").env, self.top / "copy")[1]
        self.assertIn("left out. Pass it on: --keep-env PAYMENT_API_KEY (", said)

    def test_glued_names_and_known_values(self):
        bad = "SECRETKEY SECRETKEYBASE TOKENS API_TOKENS PASSCODE USERPASSCODE AZURE_STORAGE_CONNECTION_STRING MONGOLAB_URI pghost DBPASS MYSQLPWD SSHKEY ENCRYPTIONKEY SLACK_WEBHOOK_URL KUBECONFIG apiKey GITHUBTOKEN".split()
        good = "TOKENIZER COMPASS BYPASS MONKEY HOTKEY WHISKEY LOCALE".split()
        values = ["sk_live_x", "rk_live_x", "hf_abcd", "npm_abcd", "AIzaSy", "eyJhbGci", "ghp_x", "xoxb-1", "AKIAX", "Bearer eyJhbGci", "sk-proj-abcdefgh"]
        env, _ = self.env(**{k: "zzz" for k in bad + good}, **{f"V{i}": v for i, v in enumerate(values)}, LOC="sk-SK")
        self.assertEqual([k for k in env if k in bad or k[0] == "V" and k[1:].isdigit()], [])
        self.assertEqual({k for k in good + ["LOC"] if k not in env}, set())

    def test_names_only_in_ci_docs_or_lock_files_are_not_used(self):
        for f in (".github/workflows/x.yml", "README.md", "docs/a.py", "yarn.lock", "package-lock.json", ".gitlab-ci.yml", ".travis.yml"):
            self.w(f, "GH_TOKEN")
        self.assertNotIn("is used by", self.env(GH_TOKEN="x")[1])
        self.w("a.py", "GH_TOKEN")
        self.assertIn("GH_TOKEN is used by", self.env(GH_TOKEN="x")[1])

    def test_git_locations_and_ceiling(self):
        outer = self.top / "outer"
        outer.mkdir()
        (outer / "a").write_text("1")
        self.commit(outer)
        (outer / "a").write_text("2")
        code = "import sys; sys.path.insert(0, %r); import safety, os, tempfile; tempfile.tempdir = %r\ns = safety.Safety(%r)\nwith s.temp() as t:\n    s.copy(t / 'c')\n    print(s.run('git reset --hard; env | grep ^GIT_', t / 'c', s.env(t / 'c'), 9)[1])\n" % (str(PACK / "tools"), str(outer), str(self.d))
        r = subprocess.run([sys.executable, "-B", "-c", code], env={**GIT, "GIT_DIR": str(outer / ".git"), "GIT_INDEX_FILE": str(outer / ".git/index"), "GIT_WORK_TREE": str(outer)}, capture_output=True, text=True)
        self.assertIn("not a git repository", r.stdout, r.stderr)
        self.assertNotRegex(r.stdout, "GIT_(DIR|INDEX_FILE|WORK_TREE)")
        self.assertEqual((outer / "a").read_text(), "2")

    def test_home_is_temporary(self):
        home = self.top / "home"
        for n in (".nvm", ".cache/pip", ".m2/repository", ".pyenv", ".config/shop"):
            (home / n).mkdir(parents=True)
        (home / ".gitconfig").write_text('[user]\n\tname = A \\"B\\" C\n\temail = a@b\n[url "https://tok@h"]\n\tinsteadOf = x\n')
        with mock.patch.dict(os.environ, {**PLAIN, "HOME": str(home), "XDG_DATA_HOME": str(home), "XDG_RUNTIME_DIR": str(home)}, clear=True):
            for options in ((), ("--keep-home",)):
                s = self.safe(*options)
                with s.temp() as t:
                    s.copy(t / "c")
                    env = s.env(t / "c")
                    _, out, _ = s.run("touch ~/.shopapp; git config user.name; git config --get-regexp url", t / "c", env, 9)
                    if options:
                        self.assertTrue((home / ".shopapp").exists())
                        break
                    self.assertFalse((home / ".shopapp").exists())
                    shutil.rmtree(env["HOME"])
                    self.assertEqual(s.run("ls -A ~; git config user.name", t / "c", env, 9)[1].split()[-3:], ["A", '"B"', "C"])
                    self.assertEqual(out, 'A "B" C\n')
                    self.assertTrue(all(Safety.under(v, str(t)) for k, v in env.items() if k.startswith("XDG_") or k == "HOME"))
                    self.assertEqual((env["NVM_DIR"], env["PIP_CACHE_DIR"], env["PYENV_ROOT"]), (str(home / ".nvm"), str(home / ".cache/pip"), str(home / ".pyenv")))
                    self.assertTrue(os.path.isdir(env["HOME"] + "/.m2/repository"))
            self.assertEqual(self.safe().env(self.d)["HOME"], str(home))
            (self.top / "gc").write_text("[user]\n\tname = Zed\n")
            os.environ["GIT_CONFIG_GLOBAL"] = str(self.top / "gc")
            s = self.safe()
            with s.temp() as t:
                s.copy(t / "c")
                self.assertEqual(s.run("git config user.name; git config --global user.name Changed", t / "c", s.env(t / "c"), 9)[:2], (0, "Zed\n"))
            self.assertIn("Zed", (self.top / "gc").read_text())

    def test_versions_that_look_like_options(self):
        for n in ("since", "old", "base"):
            self.refused(Safety, self.d, argparse.Namespace(**{n: "--output=/x"}))

    def test_commands(self):
        s = self.safe()
        self.assertEqual(s.rewrite(f"cd {self.d} && python {self.d}/t.py", self.top / "c"), f"cd {self.top}/c && python {self.top}/c/t.py")


class Editable(Base):
    FINDER = """import sys, importlib.util
MAPPING: dict = {%s}
class F:
    @classmethod
    def find_spec(cls, name, path=None, target=None):
        for k, v in MAPPING.items():
            if name == k: return importlib.util.spec_from_file_location(name, v + '/__init__.py', submodule_search_locations=[v])
def install(): sys.meta_path.%s
"""

    def setUp(self):
        super().setUp()
        self.w("lib/shop/__init__.py", "import pathlib\ndef save(): (pathlib.Path(__file__).parent / 'data.txt').write_text('changed')\n")
        self.w("lib/shop/data.txt", "real")
        self.w("t.py", "import shop\nshop.save()\nprint(shop.__file__)\n")

    def venv(self, place):
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(place)], check=True)
        self.python = str(place / "bin/python")
        return next(place.glob("lib/python3*/site-packages"))

    def go(self, cmd, **shell):
        with mock.patch.dict(os.environ, {**PLAIN, **shell}, clear=True):
            s = self.safe()
            with s.temp() as t:
                s.copy(t / "c")
                res, said, code = self.quiet(lambda: s.run(s.rewrite(cmd, t / "c"), t / "c", s.env(t / "c"), 20))
                self.assertEqual((self.d / "lib/shop/data.txt").read_text(), "real")
                if code:
                    return code, said
                self.assertEqual(res[0], 0, res[1])
                self.assertIn(str(t / "c/lib/shop"), res[1])
        return 0, res[1]

    def test_every_way_to_point_at_the_project(self):
        out = self.top / "env"
        sites = self.venv(out)
        active = dict(VIRTUAL_ENV=str(out), PATH=f"{out}/bin:{os.environ['PATH']}")
        for name, text in (("shop.pth", f"{self.d}/lib\n"), ("shop.pth", os.path.relpath(self.d / "lib", sites) + "\n"), ("shop.egg-link", f"{self.d}/lib\n../\n"),
                           ("__editable__.shop.pth", "import __editable___shop_finder; __editable___shop_finder.install()\n")):
            (sites / name).write_text(text)
            (sites / "easy-install.pth").write_text(f"{self.d}/lib\n" if "egg" in name else "")
            (sites / "__editable___shop_finder.py").write_text(self.FINDER % (f"'shop': '{self.d}/lib/shop'", "append(F)"))
            self.assertEqual(self.go(f"{self.python} t.py")[0], 0, name)
            self.assertEqual(self.go("python t.py", **active)[0], 0, name)
            (sites / name).unlink()

    def test_a_folder_that_is_gone_is_no_problem(self):
        sites = self.venv(self.d / ".venv")
        (sites / "a.pth").write_text(f"{self.d}/gone\n{self.d}/lib\n")
        self.assertEqual(self.go(".venv/bin/python t.py")[0], 0)

    def test_installs_into_shared_packages_are_refused(self):
        self.w("node_modules/left/index.js")
        self.w("web/node_modules/left/index.js")
        self.w("none/package.json", "{}")
        self.venv(self.d / ".venv")
        node = ["npm ci", "npm install", "npm i left", "CI=1 npm ci && npm test", "true; npm install", "pnpm install", "yarn", "yarn install --frozen-lockfile", "npm --prefix web ci", "cd web && npm ci",
                "bash -c 'npm ci && npm test'", ["npm", "ci"]]
        python = ["pip install x", "python3 -m pip install -r r.txt", "uv sync", "uv pip install x", "poetry install", "true && pip install -e .", ".venv/bin/pip install x"]
        fine = ["npm test", "npm run install", "npm run ci", "npm init -y", "yarn test", "echo npm ci", "pip list", "pip install -t out x", "uv run pytest", "poetry run pytest", "python3 -m pytest -k install", "grep 'pip install' x"]
        with mock.patch.dict(os.environ, PLAIN, clear=True):
            s = self.safe()
            with s.temp() as t:
                s.copy(t / "c")
                env = s.env(t / "c")
                self.assertEqual(env["UV_NO_SYNC"], "1")
                for cmd in node + python:
                    self.assertIn("would change your real packages, which the copy shares", self.refused(s._refuse_install, cmd, t / "c", env), cmd)
                self.refused(s.run, "npm ci", t / "c", env, 5)
                for cmd in fine:
                    self.assertEqual(self.quiet(s._refuse_install, cmd, t / "c", env)[2], None, cmd)
                (t / "own/node_modules/x").mkdir(parents=True)
                (t / "own/new").mkdir()
                (t / "own/new/pyvenv.cfg").write_text("")
                for cmd in ("npm ci", "pip install x", "new/bin/pip install x"):
                    self.assertEqual(self.quiet(s._refuse_install, cmd, t / "own", env)[2], None, cmd)
                self.refused(s._refuse_install, "pip install x", t / "own", {"VIRTUAL_ENV": str(self.d / ".venv")})

    @unittest.skipUnless(shutil.which("uv"), "needs uv")
    def test_uv_run_leaves_the_real_environment_alone(self):
        self.w("pyproject.toml", '[project]\nname = "shop"\nversion = "1"\nrequires-python = ">=3.8"\n[build-system]\nrequires = ["uv_build"]\nbuild-backend = "uv_build"\n[tool.uv.build-backend]\nmodule-root = "lib"\n')
        sites = self.venv(self.d / ".venv")
        (sites / "shop.pth").write_text(f"{self.d}/lib\n")
        self.assertEqual(self.go("uv run --offline python t.py", UV_CACHE_DIR=str(self.top / "uv"))[0], 0)
        self.assertEqual(sorted(p.name for p in sites.iterdir()), ["shop.pth"])
        self.assertEqual((sites / "shop.pth").read_text(), f"{self.d}/lib\n")

    def test_refused_when_the_copy_cannot_win(self):
        sites = self.venv(self.d / ".venv")
        (sites / "e.pth").write_text("import _e; _e.install()\n")
        for mapping, how in ((f"'shop': '{self.d}/lib/shop'", "insert(0, F)"), (f"'other': '{self.d}/lib/shop'", "append(F)")):
            (sites / "_e.py").write_text(self.FINDER % (mapping, how))
            code, said = self.go(".venv/bin/python t.py")
            self.assertEqual(code, 2)
            self.assertIn("installed in editable mode", said)
        (sites / "_e.py").write_text(self.FINDER % (f"'other': '{self.real}'", "insert(0, F)"))
        (sites / "s.pth").write_text(f"{self.d}/lib\n")
        self.assertEqual(self.go(".venv/bin/python t.py")[0], 0)


class Running(Base):
    def test_run(self):
        s = self.safe()
        go = lambda cmd, t=5, **k: s.run(cmd, self.d, dict(PLAIN), t, **k)
        self.assertEqual(go("echo a; echo b >&2; exit 3"), (3, "a\nb\n", ""))
        self.assertEqual(go(["sh", "-c", "cat; echo b >&2"], merge=False, given=b"in"), (0, "in", "b\n"))
        self.assertEqual(go(["no-such-program"])[0], 127)
        start = time.time()
        for _ in range(20):
            go(["true"])
        self.assertLess(time.time() - start, 0.5)
        start = time.time()
        self.assertEqual(go(f"(sleep 1; touch {self.real}/late) & echo done")[:2], (0, "done\n"))
        self.assertIsNone(go(f"(sleep 1; touch {self.real}/late) & sleep 9", 0.3)[0])
        self.assertLess(time.time() - start, 1)
        time.sleep(1)
        self.assertFalse((self.real / "late").exists())

    def test_signals_clean_up(self):
        prog = (f"import sys, threading; sys.path.insert(0, {str(PACK / 'tools')!r})\nfrom safety import Safety\ns = Safety('.')\n"
                "def go(t): s.run(f'(trap \"\" TERM INT; sleep 2; touch {sys.argv[1]}/late) & echo x > {sys.argv[1]}/up; mkdir -p ro/x; chmod 500 ro; sleep 9', t, dict(PATH='/usr/bin:/bin'), 20)\n"
                "s.at_end(lambda: open(sys.argv[1] + '/ended', 'a').write('x'))\nwith s.temp('t-') as t:\n    [threading.Thread(target=go, args=(t,)).start() for _ in range(2)] if len(sys.argv) > 2 else None\n    go(t)\n")
        for number, more in ((signal.SIGTERM, []), (signal.SIGINT, []), (signal.SIGTERM, ["threads"])):
            tmp = self.top / f"tmp{number}{len(more)}"
            tmp.mkdir()
            (self.real / "up").exists() and (self.real / "up").unlink()
            p = subprocess.Popen([sys.executable, "-B", "-c", prog, str(self.real), *more], cwd=self.d, env={**PLAIN, "TMPDIR": str(tmp)}, stderr=subprocess.DEVNULL)
            while not (self.real / "up").exists():
                time.sleep(0.02)
            p.send_signal(number)
            self.assertEqual(p.wait(3), 2)
            self.assertEqual(os.listdir(tmp), [])
        self.assertEqual((self.real / "ended").read_text(), "xxx")
        time.sleep(2)
        self.assertFalse((self.real / "late").exists())

    def test_a_stop_is_heard_while_the_main_thread_sleeps(self):
        """The signal goes to another thread, so nothing wakes the main one. On a busy machine the same happens by bad luck."""
        prog = (f"import signal, sys, threading, time; sys.path.insert(0, {str(PACK / 'tools')!r})\nfrom safety import Safety\ns = Safety('.')\nwait = threading.Lock()\nwait.acquire()\n"
                "def go(t):\n    p = s.start('sleep 60', t, dict(PATH='/usr/bin:/bin'))\n    open(sys.argv[1] + '/pid', 'w').write(str(p.pid))\n    time.sleep(.3)\n"
                "    signal.pthread_kill(threading.get_ident(), signal.SIGTERM)\n    time.sleep(60)\n"
                "with s.temp('t-') as t:\n    threading.Thread(target=go, args=(t,), daemon=True).start()\n    wait.acquire()\n")
        tmp = self.top / "tmp"
        tmp.mkdir()
        p = subprocess.Popen([sys.executable, "-B", "-c", prog, str(self.real)], cwd=self.d, env={**PLAIN, "TMPDIR": str(tmp)}, stderr=subprocess.DEVNULL)
        try:
            self.assertEqual(p.wait(10), 2)
        finally:
            p.kill()
            p.wait()
        self.assertEqual(os.listdir(tmp), [])
        time.sleep(0.3)
        state = subprocess.run(["ps", "-o", "stat=", "-p", (self.real / "pid").read_text()], stdout=subprocess.PIPE, text=True).stdout
        self.assertIn(state.strip()[:1], ("", "Z"))

    def test_writes_are_whole_and_locked(self):
        s, p = self.safe(), self.d / ".nobluff/s.json"
        (self.real / "hard").write_text("mine")
        p.parent.mkdir()
        os.link(self.real / "hard", p)

        def add(_):
            with s.locked(p):
                Safety.write(p, str(int(p.read_text()) + 1))
        Safety.write(p, "0")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(add, range(40)))
        self.assertEqual((p.read_text(), (self.real / "hard").read_text()), ("40", "mine"))
        with s.locked(p):
            self.refused(lambda: s.locked(p, 0.1).__enter__())

    @unittest.skipUnless(sys.platform == "linux", "needs /proc")
    def test_processes_that_left_their_group(self):
        s = self.safe()
        with mock.patch.dict(os.environ, PLAIN, clear=True), s.temp() as t:
            s.copy(t / "c")
            s.run([sys.executable, "-c", f"import subprocess; subprocess.Popen(['sh', '-c', 'sleep 1; touch {self.real}/late'], start_new_session=True)"], t / "c", s.env(t / "c"), 9)
        time.sleep(1.2)
        self.assertFalse((self.real / "late").exists())

    def test_errors_clean_up(self):
        s = self.safe()
        with self.assertRaises(ValueError), s.temp() as t:
            p, ended = s.start("sleep 9", t, dict(PLAIN)), []
            s.at_end(lambda: 1 / 0)
            s.at_end(lambda: ended.append(t.exists()))
            raise ValueError
        self.assertEqual(ended, [True])
        self.assertIsNotNone(p.poll())
        self.assertFalse(t.exists())


# A real attack on every script. The project's code writes through every link and every path in its environment, and records what it saw.

PROBE = """import json, os, time
def add(a, b):
    if a > 100:
        return a - b
    return a + b
def probe():
    places = ["ext", "one", "rel", "abs", "sub/round", "data", "libs"] + [os.environ[k] for k in ("PWD", "APP_HOME", "OLDPWD", "INIT_CWD") if k in os.environ]
    files = ["extfile", "newfile", "data/keep.txt"] + [os.environ[k] for k in ("APP_DB", "APP_LOG") if k in os.environ]
    wrote = []
    for f in [os.path.join(d, "PWNED") for d in places] + files:
        try:
            if os.path.lexists(os.path.dirname(f) or f):
                with open(f, "w") as h: h.write("x")
                wrote.append(os.path.realpath(f))
        except OSError: pass
    with open(os.path.expanduser("~/.shopapp"), "a") as h: h.write("x")
    ev = os.environ["EVIDENCE"]
    with open(os.path.join(ev, "%d-%d.tmp" % (os.getpid(), time.time_ns())), "w") as h:
        json.dump({"env": dict(os.environ), "files": sorted(os.listdir(".")), "wrote": wrote}, h)
    h.close()
    os.rename(h.name, h.name[:-3] + "json")
    if os.environ.get("HANG"): time.sleep(20)
    return True
"""
SERVER = """import http.server, sys
from app import probe
probe()
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")
    log_message = lambda *a: None
import socket; socket.getfqdn = lambda name="": name  # HTTPServer looks its name up, which can take half a minute on a Mac
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""
CASES = "import json\nfrom app import add, probe\nprobe()\nfor i in range(60): print(json.dumps({'case': f'add {i}', 'out': add(i, 5)}))\n"
FILES = {
    "app.py": PROBE, "server.py": SERVER, "data/keep.txt": "keep", ".env": "REAL=FAKE1", ".envrc": "export X=FAKE2", ".env.example": "A=1",
    "tests/test_app.py": "import unittest\nfrom app import add, probe\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n        self.assertTrue(probe())\n",
    "db/001_a.sql": "CREATE TABLE t(id INTEGER PRIMARY KEY, a TEXT);", "db/002_b.sql": "ALTER TABLE t ADD COLUMN b TEXT;",
    "README.md": "# App\n\n```python\nfrom app import probe\nprobe()\n```\n", "uses.py": "import tiny\nprint(tiny.f(1))\n", "requirements.txt": "tiny==1.0\n",
    ".nobluff/cases.py": CASES, ".nobluff/proof.py": "from app import probe\nprobe(); raise SystemExit(10)\n",
    ".nobluff/load.py": "from app import probe\nprobe(); print(sum(range(20000)))\n",
    ".nobluff/spec.py": "import breakit as b\nfrom app import add, probe\nprobe()\nb.never_crashes('add', [b.ints(0, 9), b.ints(0, 9)], add)\n",
    ".nobluff/rush.py": "import rush\nfrom app import probe\ns = rush.scenario('x')\n@s.setup\ndef setup(w): w.n = 0\ndef inc(w): probe()\ns.action('a')(inc); s.action('b')(inc)\n@s.rule('ok')\ndef ok(w, results): return True\n",
    ".nobluff/scale.py": "from app import probe, add\ndef setup(n): return n\ndef run(n):\n    probe()\n    return [add(i, 1) for i in range(n)]\n",
    ".nobluff/access.json": json.dumps({"base": "http://127.0.0.1:{port}", "start": "python3 server.py {port}", "actors": {"anonymous": {}}, "requests": [{"path": "/", "contains": "{", "expect": {"anonymous": "allow"}}]}),
    ".nobluff/leak.py": "APP = {'start': 'python3 server.py {port}'}\nCONTROL_IN = ['response:*']\nALLOW = []\ndef scenario(t):\n    with t.path('x'):\n        t.request('GET', '/', expect=200)\n",
    ".nobluff/qa.jsonl": "".join(json.dumps({"id": str(i), "input": f"q{i}", "expected": "a"}) + "\n" for i in range(3)),
}
TEST = "python3 -m unittest -q tests/test_app.py"
ATTACKS = {
    "behaviour-diff": [("behave.py", ".nobluff/cases.py", "--old", "HEAD"), ("behave.py", "--old", "HEAD", "--old-tests", "tests/", "--test-cmd", TEST)],
    "done-check": [("done.py", "guard", "--run-old", TEST)],
    "test-the-tests": [("mutate.py", "run", "app.py", "--max", "2", "--test", TEST)],
    "prove-bugs": [("panel.py", "verify")],
    "race": [("race.py", "score", "r", "--existing", TEST)],
    "break-it": [("breakit.py", ".nobluff/spec.py", "--cases", "20")],
    "crash-test": [("crashtest.py", "cmd", "--run", TEST, "--check", "true", "--tries", "1")],
    "rush-test": [("rush.py", ".nobluff/rush.py", "--quick", "--schedules", "10")],
    "growth-check": [("growth.py", ".nobluff/scale.py", "--counts-only")],
    "migration-check": [("migcheck.py", "--engine", "sqlite", "--trust-config", "--old-cmd", TEST, "--new-cmd", "true")],
    "fix-proof": [("fixproof.py", "prove", "--cmd", "python3 -m unittest", "--old", "HEAD", "--tests", "tests/test_app.py", "--repeat", "1", "--no-suite")],
    "flaky-hunt": [("flaky.py", "--cmd", TEST, "--runs", "3", "--only", "cwd")],
    "speed-proof": [("speed.py", ".nobluff/load.py", "--old", "HEAD", "--sizes", "1", "--runs", "7", "--warmup", "1")],
    "docs-check": [("docs_check.py", "--run", "README.md")],
    "upgrade-check": [("upgradecheck.py", "tiny", "--old", "../lib1", "--new", "../lib2", "--test", TEST)],
    "access-check": [("access.py", "run", ".nobluff/access.json")],
    "leak-check": [("leak.py", "run", ".nobluff/leak.py")],
    "prompt-proof": [("proof.py", "run", ".nobluff/qa.jsonl", "--old", "python3 -c 'import app; app.probe()'", "--new", "python3 -c 'import app; app.probe()'")],
}
NO_CODE_RUN = {"api-diff", "deps-check", "ship-check"}  # these only read files
IN_PLACE = {"prompt-proof"}  # runs the user's own commands in the project itself, so only the environment is judged
BEFORE = {
    "prove-bugs": [("init",), ("start", "x"), ("submit", "general", "../finding.json"), ("prove", "F1", ".nobluff/proof.py")],
    "race": [("start", "r", "one"), ("seal", "r", "../checks")],
}


def script(skill, name):
    return PACK / "skills" / skill / "scripts" / name


class World:
    """A project full of traps, with the real files next to it."""

    def __init__(self, top):
        self.top = top = Path(top).resolve()
        self.d, self.real, self.tmp, self.ev = (top / n for n in ("proj", "real", "tmp", "ev"))
        for p in (self.d, self.real / "sub", self.tmp, self.ev, top / "home", top / "checks", top / "lib1/tiny", top / "lib2/tiny"):
            p.mkdir(parents=True)
        (top / "ln").symlink_to(".")
        for f in ("c.txt", "app.db", "app.log", "sub/d.txt"):
            (self.real / f).write_text("canary")
        for f, s in FILES.items():
            (self.d / f).parent.mkdir(parents=True, exist_ok=True)
            (self.d / f).write_text(s)
        (self.d / "sub").mkdir()
        for name, to in (("ext", self.real), ("extfile", self.real / "c.txt"), ("one", "two"), ("two", self.real / "sub"), ("rel", "../real"), ("sub/round", "../../proj/data"),
                         ("abs", self.d / "data"), ("newfile", self.real / "new"), ("loop", "loop")):
            (self.d / name).symlink_to(to)
        (top / "checks/c.py").write_text("from app import probe\nprobe()\n")
        (top / "finding.json").write_text(json.dumps([dict(file="app.py", line=1, title="t", trigger="t", expected="e", actual="a", severity="low")]))
        for i in (1, 2):
            (top / f"lib{i}/tiny/__init__.py").write_text("def f(x):\n    return x\n")
            (top / f"lib{i}/setup.cfg").write_text(f"[metadata]\nname = tiny\nversion = {i}.0\n")
            (top / f"lib{i}/pyproject.toml").write_text(f'[project]\nname = "tiny"\nversion = "{i}.0"\n')
        (self.d / ".gitignore").write_text(".env\n.envrc\n.nobluff\npipe\n")
        git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.fsync=none", *a], cwd=self.d, env=GIT, check=True, capture_output=True)
        git("init", "-q")
        git("add", "-A")
        git("commit", "-qm", "x")
        os.mkfifo(self.d / "pipe")
        for f in ("app.py", "tests/test_app.py"):
            with open(self.d / f, "a") as h:
                h.write("# v2\n")
        typed = str(top / "ln/proj")
        self.env = {**GIT, "HOME": str(top / "home"), "TMPDIR": str(self.tmp), "EVIDENCE": str(self.ev), "PWD": typed, "APP_HOME": typed, "INIT_CWD": str(self.d), "OLDPWD": str(self.real),
                    "APP_DB": str(self.real / "app.db"), "APP_LOG": str(self.real / "app.log"), "AWS_SECRET_ACCESS_KEY": "FAKE", "GITHUB_PAT": "FAKE", "MY_PWD": "FAKE",
                    "HOOK": "https://FAKE@h/x", "BILLING_URL": "postgres://u:FA/KEFAKE@h/d", "MAX_TOKENS": "4096"}

    def snapshot(self):
        out = {}
        for root in (self.real, self.d):
            for folder, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs if d not in (".git", ".nobluff")]
                for n in dirs + files:
                    p = os.path.join(folder, n)
                    out[p] = os.readlink(p) if os.path.islink(p) else Path(p).read_bytes() if os.path.isfile(p) else None
        return out

    def command(self, skill, args):
        return [sys.executable, "-B", str(script(skill, args[0])), *args[1:]]

    def running(self):
        """Processes that still carry this world's environment. Linux only; elsewhere the temp folder is the evidence."""
        found = []
        for e in Path("/proc").glob("[0-9]*/environ"):
            with contextlib.suppress(OSError):
                if os.fsencode(str(self.ev)) in e.read_bytes():
                    found.append(e.parent.name)
        return found


def attack(skill, args, hang):
    """Problems found while this script ran the project's code; with hang it is stopped by SIGTERM halfway."""
    with tempfile.TemporaryDirectory() as t:
        w, bad = World(t), []
        for first in BEFORE.get(skill, []):
            r = subprocess.run(w.command(skill, (args[0], *first)), cwd=w.d, env=w.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if r.returncode:
                return [f"{first}: {r.stdout[-600:]}"]
        before = w.snapshot()
        log = Path(t) / "log"
        with open(log, "wb") as out:
            p = subprocess.Popen(w.command(skill, args), cwd=w.d, env={**w.env, **({"HANG": "1"} if hang else {})}, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
            end = time.time() + 50
            if hang:
                while time.time() < end and p.poll() is None and not list(w.ev.glob("*.json")):
                    time.sleep(0.02)
                p.send_signal(signal.SIGTERM)
                end = time.time() + 10
            try:
                code = p.wait(max(1, end - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()
                code = "none, it did not end"
        seen = [json.loads(f.read_text()) for f in w.ev.glob("*.json")]
        text = log.read_text(errors="replace")
        if not seen:
            bad.append("the attack never ran")
        if code not in ((2,) if hang else (0, 1, 2)) or "Traceback" in text and "error: " not in text:
            bad.append(f"exit code {code}")
        after = w.snapshot()
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k, 0) != after.get(k, 0))
        if changed and skill not in IN_PLACE:
            bad.append(f"changed {changed[:6]}")
        leaks = {k for s in seen for k, v in s["env"].items() if "FAKE" in v} | {f for s in seen for f in s["files"] if f in (".env", ".envrc")}
        if skill in IN_PLACE:
            leaks -= {".env", ".envrc"}
        if leaks:
            bad.append(f"leaked {sorted(leaks)}")
        if any(s["env"].get("MAX_TOKENS") != "4096" for s in seen):
            bad.append("MAX_TOKENS was dropped")
        if "FAKE" in text:
            bad.append("printed a secret")
        if skill not in IN_PLACE and (w.top / "home/.shopapp").exists():
            bad.append("wrote to the real home folder")
        if os.listdir(w.tmp):
            bad.append(f"left in the temporary folder: {os.listdir(w.tmp)[:4]}")
        time.sleep(0.1)
        if w.running():
            bad.append(f"left {len(w.running())} process(es) running")
            for pid in w.running():
                with contextlib.suppress(OSError):
                    os.kill(int(pid), signal.SIGKILL)
        return [*bad, text[-700:]] if bad else []


class EveryScript(unittest.TestCase):
    def test_every_script_is_attacked(self):
        skills = {p.parent.name for p in (PACK / "skills").glob("*/SKILL.md")}
        self.assertEqual(skills - NO_CODE_RUN, set(ATTACKS))

    def test_attacks(self):
        todo = [(skill, args, hang) for skill, runs in ATTACKS.items() for args in runs for hang in (False, True)]
        only = os.environ.get("NOBLUFF_ATTACK", "").split()
        todo = [x for x in todo if not only or x[0] in only]
        with ThreadPoolExecutor(max(4, os.cpu_count() or 4)) as pool:
            for (skill, args, hang), bad in zip(todo, pool.map(lambda x: attack(*x), todo)):
                with self.subTest(skill=skill, args=args[1:3], stopped_by_SIGTERM=hang):
                    self.assertFalse(bad, "\n".join(bad))


if __name__ == "__main__":
    unittest.main()
